"""FinanceAI - main FastAPI app."""
from pathlib import Path

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / ".env")
load_dotenv(ROOT_DIR / ".env.local", override=True)

import asyncio
import json
import logging
import logging.config
import os
import sys
import time
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, Field
from sqlalchemy import select, text
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import Request as StarletteRequest
from starlette.responses import JSONResponse, Response

import admin as admin_module
import ai_insights
import ai_service
import analytics
import app_config
import app_settings
import auth
import bank_accounts
import billing
import budget_system
import classification_jobs
import empty_states
import finance_engine
import gdpr
import hebcal
import integrations
import investments
import jewish
import jewish_reports
import manual_accounts
import mcp_server
import notifications
import onboarding
import prices
import reports
import sms
import statements
import support
import trading212
import trading212_history
import truelayer
import tyl
import uk_tools
from db import (
    create_tables,
    dispose_engine,
    get_session_maker,
    init_engine,
)
from exceptions import FinanceAIError
from middleware import RequestContextMiddleware
from rate_limit import CsrfProtectionMiddleware, RateLimiter, RateLimitMiddleware
from security import _require_jwt_secret, generate_csrf_token


# Optional Sentry integration
class JsonFormatter(logging.Formatter):
    def format(self, record):
        log = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info and record.exc_info[0]:
            log["exc"] = self.formatException(record.exc_info)
        return json.dumps(log)


_handler = logging.StreamHandler(sys.stdout)
_handler.setFormatter(JsonFormatter() if os.environ.get("JSON_LOG") else logging.Formatter(
    "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
))
logging.basicConfig(level=logging.INFO, handlers=[_handler])
logger = logging.getLogger("financeai")


class RedactedAccessLogFilter(logging.Filter):
    """Keep routes/statuses useful without logging OAuth codes or query data."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) == 5 and isinstance(args[2], str):
            record.args = (*args[:2], args[2].partition("?")[0], *args[3:])
        return True


logging.getLogger("uvicorn.access").addFilter(RedactedAccessLogFilter())

SENTRY_DSN = os.environ.get("SENTRY_DSN")
if SENTRY_DSN:
    try:
        import importlib

        sentry_sdk = importlib.import_module("sentry_sdk")
        sentry_sdk.init(dsn=SENTRY_DSN, traces_sample_rate=0.1)
        logger.info("Sentry error monitoring enabled")
    except ImportError:
        logger.warning("SENTRY_DSN set but sentry-sdk not installed — skipping")

# ── Startup validation ──────────────────────────────────────────────────

database_url = os.environ.get("DATABASE_URL")
if not database_url:
    database_url = "sqlite+aiosqlite:///financeai.db"
    logger.info("No DATABASE_URL set — using local SQLite: %s", database_url)

# Validate JWT_SECRET early — will raise if missing/weak
_require_jwt_secret()
logger.info("JWT_SECRET validated")

init_engine(database_url, echo=False)

from auth import get_current_user

app = FastAPI(title="FinanceAI API", version="1.1.1")

GIT_COMMIT = os.environ.get("GIT_COMMIT", "17a2c91")
app.state.db = get_session_maker()

# Middleware stack (added innermost first: the last added is outermost).
# RequestContext replaces four separate BaseHTTPMiddleware wrappers and adds
# request id, timing and security headers in a single ASGI pass.
app.add_middleware(GZipMiddleware, minimum_size=500)
app.add_middleware(CsrfProtectionMiddleware)
app.add_middleware(RateLimitMiddleware, limiter=RateLimiter(limit=120, window=60))
app.add_middleware(RequestContextMiddleware)

api = APIRouter(prefix="/api")


class HmrcEstimateIn(BaseModel):
    annual_income: float = Field(ge=0, le=10_000_000)


@api.get("/")
async def root():
    return {"app": "FinanceAI", "status": "online"}


@api.api_route("/health", methods=["GET", "HEAD"])
async def health():
    """Database-free liveness probe for uptime monitors and backend warm-up."""
    stripe_vars = [
        "STRIPE_API_KEY",
        "STRIPE_WEBHOOK_SECRET",
        "STRIPE_MONTHLY_PRICE_ID",
        "STRIPE_YEARLY_PRICE_ID",
    ]
    if not hasattr(app.state, "started_at"):
        app.state.started_at = time.time()
    db_ready = getattr(app.state, "database_ready", False)
    return {
        "status": "ok" if db_ready else "degraded",
        "version": app.version,
        "commit": GIT_COMMIT,
        "checks": {
            "database": "not_checked_by_liveness_probe" if db_ready else "awaiting_database_recovery",
            "uptime": round(time.time() - app.state.started_at, 1),
        },
        "auth_configured": bool(os.environ.get("JWT_SECRET")),
        "frontend_url_set": bool(os.environ.get("FRONTEND_URL")),
        "stripe_configured": all(os.environ.get(v) for v in stripe_vars),
        "sentry_configured": bool(os.environ.get("SENTRY_DSN")),
        "routers": len(api.routes),
    }


@api.get("/ready")
async def ready():
    """Readiness probe with a short DB warm-up allowance."""
    deadline = time.time() + 10
    last_error = None
    while time.time() < deadline:
        try:
            sm = get_session_maker()
            async with sm() as session:
                await asyncio.wait_for(session.execute(text("SELECT 1")), timeout=3.0)
            return {"status": "ready"}
        except Exception as e:  # noqa: BLE001 — retried until the deadline
            last_error = str(e)[:80]
            await asyncio.sleep(0.5)
    return JSONResponse(
        status_code=503,
        content={"status": "not_ready", "detail": last_error or "database unavailable"},
    )


@api.get("/csrf-token")
async def csrf_token(response: Response):
    token = generate_csrf_token()
    secure = auth._cookie_secure()
    response.set_cookie("csrf_token", token, httponly=True, secure=secure,
                        samesite="none" if secure else "lax", path="/")
    return {"csrf_token": token}


# Mount sub-routers
api.include_router(auth.build_router())
api.include_router(truelayer.build_router())
api.include_router(ai_service.build_router())
api.include_router(ai_insights.build_router())
api.include_router(finance_engine.build_router())
api.include_router(classification_jobs.build_router())
api.include_router(billing.build_router())
api.include_router(tyl.build_router())
api.include_router(app_config.build_router())
api.include_router(sms.build_router())
api.include_router(prices.build_router())
api.include_router(prices.build_stock_router())
api.include_router(reports.build_router())
api.include_router(statements.build_router())
api.include_router(integrations.build_router())
api.include_router(hebcal.build_router())
api.include_router(jewish.build_router())
api.include_router(jewish_reports.router)
api.include_router(investments.build_router())
api.include_router(trading212.build_router())
api.include_router(trading212_history.build_router())
api.include_router(uk_tools.build_router())
api.include_router(gdpr.build_router())
api.include_router(onboarding.build_router())
api.include_router(admin_module.build_router())
api.include_router(support.build_router())
api.include_router(app_settings.build_router())
api.include_router(analytics.build_router())
api.include_router(empty_states.build_router())
api.include_router(budget_system.build_router())
api.include_router(notifications.router)
api.include_router(manual_accounts.build_router())
api.include_router(bank_accounts.build_router())

# ── Frontend‑compatibility aliases ───────────────────────────────────────────

@api.post("/uk/hmrc-estimate")
async def hmrc_estimate(payload: HmrcEstimateIn, user: dict = Depends(get_current_user)):
    income = payload.annual_income
    from uk_tools import PA_TAPER_THRESHOLD, PERSONAL_ALLOWANCE, _calc_income_tax
    pa = PERSONAL_ALLOWANCE
    if income > PA_TAPER_THRESHOLD:
        pa = max(0, pa - (income - PA_TAPER_THRESHOLD) / 2)
    from uk_tools import (
        NI_BASIC_RATE,
        NI_HIGHER_RATE,
        NI_THRESHOLD_PRIMARY,
        NI_UPPER_LIMIT,
    )
    income_tax, _ = _calc_income_tax(income, pa)
    ni = 0
    if income > NI_THRESHOLD_PRIMARY:
        ni_basic = max(0, min(income, NI_UPPER_LIMIT) - NI_THRESHOLD_PRIMARY) * NI_BASIC_RATE
        ni_higher = max(0, income - NI_UPPER_LIMIT) * NI_HIGHER_RATE
        ni = ni_basic + ni_higher
    total = income_tax + ni
    take_home = income - total
    return {
        "take_home": round(take_home, 2),
        "monthly_take_home": round(take_home / 12, 2),
        "effective_rate_pct": round((total / income * 100), 1) if income else 0,
        "income_tax": round(income_tax, 2),
        "national_insurance": round(ni, 2),
        "personal_allowance": round(pa, 2),
    }

@api.get("/jewish/reports/download/year-end-{year}.pdf")
async def download_jewish_report(year: int, request: Request, user: dict = Depends(get_current_user)):
    import io

    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    from jewish_reports import jewish_finance_year_end_report
    sm = request.app.state.db
    async with sm() as session:
        result = await session.execute(select(text("1")))
        result.fetchone()

    report = await jewish_finance_year_end_report(request, user, year)
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    c.setFont("Helvetica", 16)
    c.drawString(50, 800, f"Jewish Finance Year-End Report {year}")
    c.setFont("Helvetica", 10)
    y = 770
    c.drawString(50, y, f"Generated: {report['generated_at']}")
    y -= 20
    c.drawString(50, y, f"Total income: {report['sections']['maaser']['total_income']}")
    y -= 15
    c.drawString(50, y, f"Obligation ({report['sections']['maaser']['percent']}%): {report['sections']['maaser']['obligation']}")
    y -= 15
    c.drawString(50, y, f"Total given: {report['sections']['maaser']['total_given']}")
    y -= 15
    c.drawString(50, y, f"Balance: {report['sections']['maaser']['balance_owed']}")
    y -= 30
    c.drawString(50, y, "Holiday Budgets:")
    for h in report['sections']['holidays']['holidays']:
        y -= 15
        c.drawString(70, y, f"{h['name']}: budgeted {h['budgeted']}, spent {h['spent']}, balance {h['balance']}")
    c.showPage()
    c.save()
    buf.seek(0)
    from starlette.responses import Response as StarResponse
    return StarResponse(content=buf.getvalue(), media_type="application/pdf",
                        headers={"Content-Disposition": f"attachment; filename=jewish-finance-{year}.pdf"})

app.include_router(api)

# CORS config (defined before exception handlers that reference it)
frontend_url = os.environ.get("FRONTEND_URL", "").rstrip("/")
extra_origins = {
    origin.strip().rstrip("/")
    for origin in os.environ.get("CORS_EXTRA_ORIGINS", "").split(",")
    if origin.strip()
}
origins = sorted({
    origin
    for origin in [frontend_url, "https://penni.leafaccounts.co.uk", "http://localhost:3000", "http://127.0.0.1:3000", *extra_origins]
    if origin and "*" not in origin
})

def _cors_headers(request: StarletteRequest):
    """Build CORS headers for the given origin."""
    origin = request.headers.get("origin", "").rstrip("/")
    if not origin:
        return {}
    if origin in origins:
        return {
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Allow-Credentials": "true",
            "Vary": "Origin",
        }
    return {}


def _error_payload(request: StarletteRequest, detail, code: str | None = None, **extra):
    payload = {"detail": detail}
    if code:
        payload["code"] = code
    request_id = getattr(request.state, "request_id", None) or request.headers.get("x-request-id")
    if request_id:
        payload["request_id"] = request_id
    payload.update({k: v for k, v in extra.items() if v is not None})
    return payload


# HTTPException handler adds CORS headers (preserves status code)
@app.exception_handler(HTTPException)
async def http_exception_handler(request: StarletteRequest, exc: HTTPException):
    return JSONResponse(
        status_code=exc.status_code,
        content=_error_payload(request, exc.detail, f"http_{exc.status_code}"),
        headers=_cors_headers(request),
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: StarletteRequest, exc: RequestValidationError):
    return JSONResponse(
        status_code=422,
        content=_error_payload(
            request,
            "Please check the highlighted fields and try again.",
            "validation_error",
            errors=exc.errors(),
        ),
        headers=_cors_headers(request),
    )


# FinanceAIError handler
@app.exception_handler(FinanceAIError)
async def financeai_exception_handler(request: StarletteRequest, exc: FinanceAIError):
    return JSONResponse(
        status_code=exc.status_code,
        content=_error_payload(request, exc.message, "financeai_error"),
        headers=_cors_headers(request),
    )

# Global exception handler — catches every unhandled error and logs it
@app.exception_handler(Exception)
async def global_exception_handler(request: StarletteRequest, exc: Exception):
    if _is_neon_quota_error(exc):
        logger.warning("Database quota unavailable on %s %s", request.method, request.url.path)
        return JSONResponse(
            status_code=503,
            content=_error_payload(
                request,
                "Penni's database is temporarily unavailable. Please try again later.",
                "database_unavailable",
            ),
            headers=_cors_headers(request),
        )
    logger.exception("Unhandled exception on %s %s: %s", request.method, request.url.path, exc)
    return JSONResponse(
        status_code=500,
        content=_error_payload(
            request,
            "An internal server error occurred. Please try again later.",
            "internal_error",
        ),
        headers=_cors_headers(request),
    )

# CORS: allow frontend origin with credentials
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _is_neon_quota_error(error: BaseException) -> bool:
    """Only treat an exhausted Neon quota as a temporary bootstrap failure."""
    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        message = str(current).lower()
        if "exceeded the quota" in message or "insufficientresourceserror" in message:
            return True
        current = current.__cause__ or current.__context__
    return False


async def _retry_database_startup() -> None:
    """Retry quota-blocked startup infrequently, without keeping Neon awake."""
    while True:
        await asyncio.sleep(1800)
        try:
            await startup()
            if getattr(app.state, "database_ready", False):
                logger.info("Database recovered; application services resumed.")
                return
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Database recovery startup failed; will retry.")


mcp_server.install(app)


@app.on_event("startup")
async def startup():
    logger.info("Running DB migrations (v1.1.0) ...")
    try:
        await create_tables()
        logger.info("DB tables created / verified.")
        sm = get_session_maker()
        async with sm() as session:
            await auth.seed_admin(session)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        if not _is_neon_quota_error(exc):
            raise
        app.state.database_ready = False
        logger.warning("Neon compute quota is exhausted; starting API in degraded mode.")
        task = getattr(app.state, "database_recovery_task", None)
        if task is None or task.done():
            app.state.database_recovery_task = asyncio.create_task(_retry_database_startup())
        return

    app.state.database_ready = True
    if not os.environ.get("FRONTEND_URL"):
        logger.warning("FRONTEND_URL not set — Google OAuth redirects will fail")
    if not os.environ.get("OPENROUTER_API_KEY"):
        logger.warning("OPENROUTER_API_KEY not set — AI chat, insights, and auto-categorization disabled")
    if not os.environ.get("GOOGLE_CLIENT_ID") or not os.environ.get("GOOGLE_CLIENT_SECRET"):
        logger.warning("GOOGLE_CLIENT_ID/SECRET not set — Google OAuth login disabled")
    if not os.environ.get("TRUELAYER_CLIENT_ID") or not os.environ.get("TRUELAYER_CLIENT_SECRET"):
        logger.warning("TRUELAYER_CLIENT_ID/SECRET not set — Open Banking sync disabled")

    # Classification runs on the server independently of any browser tab, even
    # when TrueLayer's dedicated background-sync process is disabled here.
    app.state.classification_wakeup = asyncio.Event()
    app.state.classification_worker = asyncio.create_task(
        classification_jobs.classification_worker(
            sm,
            app.state.classification_wakeup,
        )
    )

    # Start background sync loop for TrueLayer. Only one process should own it:
    # the web service sets RUN_BACKGROUND_SYNC=0 and the dedicated worker runs it.
    run_sync = os.environ.get("RUN_BACKGROUND_SYNC", "1").strip().lower() not in {
        "0", "false", "no", "off",
    }
    if not run_sync:
        logger.info("Background TrueLayer sync disabled on this instance")
        return
    try:
        from truelayer import SYNC_INTERVAL_SECONDS, run_background_sync

        async def _background_sync_loop():
            logger.info("Background TrueLayer sync loop started (interval=%ss)", SYNC_INTERVAL_SECONDS)
            while True:
                await asyncio.sleep(SYNC_INTERVAL_SECONDS)
                try:
                    db_maker = get_session_maker()
                    await run_background_sync(db_maker)
                except Exception as e:
                    logger.error("Background sync loop error: %s", e)

        asyncio.create_task(_background_sync_loop())
        logger.info("Background sync task created")
    except Exception as e:
        logger.warning("Could not start background sync: %s", e)

    logger.info("FinanceAI startup complete.")


@app.on_event("shutdown")
async def shutdown():
    recovery = getattr(app.state, "database_recovery_task", None)
    if recovery and not recovery.done():
        recovery.cancel()
        try:
            await recovery
        except asyncio.CancelledError:
            pass
    worker = getattr(app.state, "classification_worker", None)
    if worker:
        worker.cancel()
        try:
            await worker
        except asyncio.CancelledError:
            pass
    from llm import close_llm_client
    await close_llm_client()
    await dispose_engine()
