"""TrueLayer Open Banking — OAuth, auto-refresh, transaction sync, dedup, retry, encrypted tokens."""
import asyncio
import hashlib
import hmac
import logging
import os
import secrets
import uuid
from base64 import b64decode, b64encode
from datetime import date, datetime, timedelta, timezone
from typing import Optional
from urllib.parse import urlencode, urlparse

import httpx
from cryptography.exceptions import InvalidTag
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import delete, func, select

from auth import get_current_user
from bank_sync_utils import (
    connection_error_message,
    is_reauth_error,
    parse_import_from_date,
    transaction_sync_id,
)
from db import (
    BankAccount,
    BankConnection,
    SyncLog,
    Transaction,
    TrueLayerLog,
    TrueLayerState,
)

# Lock to prevent concurrent syncs for the same connection
_sync_lock = asyncio.Lock()
# OAuth refresh tokens rotate. A concurrent background sync and user request
# must never refresh the same old token twice.
_token_refresh_locks: dict[str, asyncio.Lock] = {}
from statements import _ai_categorise

logger = logging.getLogger("truelayer")

SCOPES = "info accounts balance cards transactions direct_debits standing_orders offline_access"
SYNC_PAGE_SIZE = 500
MAX_RETRIES = 3
MAX_ERROR_TEXT = 500
try:
    # Leave enough idle time for Neon's five-minute scale-to-zero window.
    # Two hours of idle time between automatic refreshes lets Neon sleep.
    # Users can still request a manual refresh when they need fresh data.
    SYNC_INTERVAL_SECONDS = max(
        7200,
        int(os.environ.get("TRUELAYER_SYNC_INTERVAL_SECONDS", "7200")),
    )
except (TypeError, ValueError):
    SYNC_INTERVAL_SECONDS = 7200


# ── Encrypted token storage (AES-GCM authenticated encryption) ────────────

_ENC_PREFIX = "aesgcm1:"


def _derive_key() -> bytes:
    secret = os.environ.get("JWT_SECRET")
    if not secret:
        raise RuntimeError("JWT_SECRET is required for token encryption")
    return hashlib.sha256(secret.encode()).digest()


def _encrypt(plaintext: str) -> str:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    key = _derive_key()
    aesgcm = AESGCM(key)
    nonce = secrets.token_bytes(12)
    ciphertext = aesgcm.encrypt(nonce, plaintext.encode(), None)
    return _ENC_PREFIX + b64encode(nonce + ciphertext).decode()


def _decrypt(payload: str) -> str:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    if not payload.startswith(_ENC_PREFIX):
        raise ValueError("Not an encrypted token")
    key = _derive_key()
    aesgcm = AESGCM(key)
    raw = b64decode(payload[len(_ENC_PREFIX):])
    nonce, ciphertext = raw[:12], raw[12:]
    return aesgcm.decrypt(nonce, ciphertext, None).decode()


# ── Config ────────────────────────────────────────────────────────────────

async def _tl_config_from_db(session=None) -> dict:
    """Read TrueLayer config from env vars, falling back to DB AppConfig."""
    async def _get(key: str, env_var: str) -> str:
        val = os.environ.get(env_var)
        if not val and session:
            from db import AppConfig
            r = await session.execute(select(AppConfig).where(AppConfig.key == f"truelayer_{key}"))
            c = r.scalar_one_or_none()
            if c and c.value:
                val = c.value
        return val or ""

    env = os.environ.get("TRUELAYER_ENVIRONMENT") or await _get("environment", "") or "sandbox"
    client_id = await _get("client_id", "TRUELAYER_CLIENT_ID")
    client_secret = await _get("client_secret", "TRUELAYER_CLIENT_SECRET")
    redirect_uri = await _get("redirect_uri", "TRUELAYER_REDIRECT_URI")
    if not redirect_uri and os.environ.get("RENDER_EXTERNAL_URL"):
        redirect_uri = os.environ["RENDER_EXTERNAL_URL"].rstrip("/") + "/api/truelayer/callback"

    if env == "live":
        return {
            "client_id": client_id, "client_secret": client_secret,
            "redirect_uri": redirect_uri,
            "auth_url": "https://auth.truelayer.com",
            "token_url": "https://auth.truelayer.com/connect/token",
            "api_url": "https://api.truelayer.com",
            "environment": "live",
        }
    return {
        "client_id": client_id, "client_secret": client_secret,
        "redirect_uri": redirect_uri,
        "auth_url": os.environ.get("TRUELAYER_AUTH_URL", "https://auth.truelayer-sandbox.com"),
        "token_url": os.environ.get("TRUELAYER_TOKEN_URL", "https://auth.truelayer-sandbox.com/connect/token"),
        "api_url": os.environ.get("TRUELAYER_API_URL", "https://api.truelayer-sandbox.com"),
        "environment": "sandbox",
    }


def _build_auth_link_params(
    cfg: dict,
    *,
    env: str,
    redirect_uri: str,
    state: str,
    nonce: str,
    user_email: str,
) -> dict:
    """Build a TrueLayer auth-link parameter set.

    Sandbox uses a UK country hint to keep users on the normal UK provider
    selection path. Production stays untouched.
    """
    params = {
        "response_type": "code",
        "client_id": cfg["client_id"],
        "scope": SCOPES,
        "redirect_uri": redirect_uri,
        "state": state,
        "nonce": nonce,
    }
    if env == "sandbox":
        params["providers"] = "uk-cs-mock"
        if user_email:
            params["user_email"] = user_email
    return params


def _token_value(value: Optional[str]) -> str:
    return value or ""


def _parse_date_str(value: Optional[str]) -> Optional[date]:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except (ValueError, TypeError):
        return None


def _normalize_accounts_payload(payload) -> list[dict]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        results = payload.get("results")
        if isinstance(results, list):
            return [item for item in results if isinstance(item, dict)]
        if isinstance(results, dict):
            return [results]
    return []


def _frontend_base_url() -> str:
    frontend = os.environ.get("FRONTEND_URL", "").strip().rstrip("/")
    if frontend:
        return frontend
    return "https://smart-budget-pro-ewtm.vercel.app"


def _connections_url(frontend: str, status: str, reason: Optional[str] = None, accounts: Optional[int] = None) -> str:
    params = {"status": status}
    if reason:
        params["reason"] = reason
    if accounts is not None:
        params["accounts"] = str(accounts)
    return f"{frontend.rstrip('/')}/accounts?{urlencode(params)}"


async def _is_configured(session=None) -> bool:
    cfg = await _tl_config_from_db(session)
    return bool(cfg["client_id"] and cfg["client_secret"])


# ── TrueLayer API calls with auto-refresh ────────────────────────────────

async def _get_valid_token(session, conn: BankConnection, rejected_token: str | None = None) -> str:
    def _usable() -> bool:
        expiry = conn.expires_at
        if expiry and expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
        return bool(
            expiry and expiry > datetime.now(timezone.utc) + timedelta(minutes=5)
            and conn.access_token
            and (rejected_token is None or _decrypt(conn.access_token) != rejected_token)
        )

    if conn.access_token and _usable():
        return _decrypt(conn.access_token)

    # Multiple accounts from one consent share rotating refresh tokens.
    # Serialize per user, including across processes via ordered database locks.
    lock = _token_refresh_locks.setdefault(conn.user_id, asyncio.Lock())
    async with lock:
        result = await session.execute(
            select(BankConnection).where(
                BankConnection.user_id == conn.user_id,
                BankConnection.provider == "truelayer",
            ).order_by(BankConnection.connection_id).with_for_update()
            .execution_options(populate_existing=True)
        )
        siblings = result.scalars().all()
        if conn.access_token and _usable():
            token = _decrypt(conn.access_token)
            await session.commit()
            return token
        if not conn.refresh_token:
            raise HTTPException(401, "Token expired and no refresh token available — reconnect your bank")
        previous_refresh = _decrypt(conn.refresh_token)
        if not previous_refresh:
            raise HTTPException(401, "Token expired and no refresh token available — reconnect your bank")
        same_consent = [conn]
        for sibling in siblings:
            if sibling.connection_id == conn.connection_id or not sibling.refresh_token:
                continue
            try:
                if hmac.compare_digest(_decrypt(sibling.refresh_token), previous_refresh):
                    same_consent.append(sibling)
            except (ValueError, TypeError, InvalidTag):
                continue
        token_data = await _refresh_access_token(previous_refresh, session)
        encrypted_access = _encrypt(token_data["access_token"])
        refreshed = _token_value(token_data.get("refresh_token"))
        encrypted_refresh = _encrypt(refreshed) if refreshed else None
        expiry = datetime.now(timezone.utc) + timedelta(seconds=token_data.get("expires_in", 3600))
        for sibling in same_consent:
            sibling.access_token = encrypted_access
            if encrypted_refresh:
                sibling.refresh_token = encrypted_refresh
            sibling.expires_at = expiry
        await session.commit()
        return _decrypt(encrypted_access)


async def _tl_get(session, conn: BankConnection, path: str, params: dict | None = None) -> dict:
    token = await _get_valid_token(session, conn)
    cfg = await _tl_config_from_db(session)
    url = f"{cfg['api_url']}{path}"
    for attempt in range(MAX_RETRIES):
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                r = await client.get(url, headers={"Authorization": f"Bearer {token}"}, params=params)
            if r.status_code == 401 and attempt < MAX_RETRIES - 1:
                token = await _get_valid_token(session, conn, rejected_token=token)
                continue
            if r.status_code == 429:
                wait = 2 ** attempt
                logger.warning(f"rate limited, retrying in {wait}s")
                await asyncio.sleep(wait)
                continue
            r.raise_for_status()
            return r.json()
        except httpx.HTTPStatusError as e:
            if attempt < MAX_RETRIES - 1:
                await asyncio.sleep(2 ** attempt)
                continue
            raise RuntimeError(f"TrueLayer API error {path}: {e.response.status_code} {e.response.text[:500]}")
        except httpx.RequestError as e:
            if attempt < MAX_RETRIES - 1:
                await asyncio.sleep(2 ** attempt)
                continue
            raise RuntimeError(f"TrueLayer network error {path}: {e}")
    raise RuntimeError(f"TrueLayer API exhausted retries for {path}")


# ── Auth helpers ──────────────────────────────────────────────────────────

async def _exchange_code(code: str, redirect_uri: str, session) -> dict:
    cfg = await _tl_config_from_db(session)
    data = {
        "grant_type": "authorization_code",
        "client_id": cfg["client_id"],
        "client_secret": cfg["client_secret"],
        "redirect_uri": redirect_uri,
        "code": code,
    }
    async with httpx.AsyncClient(timeout=30.0) as client:
        r = await client.post(cfg["token_url"], data=data, headers={"Content-Type": "application/x-www-form-urlencoded"})
    if r.status_code != 200:
        raise RuntimeError(f"Token exchange failed: {r.status_code} {r.text[:300]}")
    return r.json()


async def _refresh_access_token(refresh_token: str, session) -> dict:
    cfg = await _tl_config_from_db(session)
    data = {
        "grant_type": "refresh_token",
        "client_id": cfg["client_id"],
        "client_secret": cfg["client_secret"],
        "refresh_token": refresh_token,
    }
    async with httpx.AsyncClient(timeout=30.0) as client:
        r = await client.post(cfg["token_url"], data=data, headers={"Content-Type": "application/x-www-form-urlencoded"})
    if r.status_code != 200:
        try:
            code = r.json().get("error", "")
        except (ValueError, AttributeError):
            code = ""
        safe_code = code if code in ("invalid_grant", "invalid_client", "invalid_refresh_token", "unauthorized_client", "temporarily_unavailable", "invalid_request") else "unknown_error"
        raise RuntimeError(f"Refresh failed: {r.status_code} {safe_code}")
    return r.json()


async def _fetch_accounts(access_token: str, session) -> list:
    cfg = await _tl_config_from_db(session)
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            r = await client.get(f"{cfg['api_url']}/data/v1/accounts", headers={"Authorization": f"Bearer {access_token}"})
        if r.status_code == 200:
            return _normalize_accounts_payload(r.json())
    except Exception as e:
        logger.warning(f"/data/v1/accounts failed: {e}")
    # Fallback to /me for backwards compatibility
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            r = await client.get(f"{cfg['api_url']}/data/v1/me", headers={"Authorization": f"Bearer {access_token}"})
        if r.status_code == 200:
            return _normalize_accounts_payload(r.json())
    except Exception as e:
        logger.warning(f"/data/v1/me fallback also failed: {e}")
    return []

async def _fetch_and_store_balances(session, conn: BankConnection):
    """Fetch balance for a single account and store it, with card fallback."""
    account_id = conn.account_id
    if not account_id:
        return
    endpoints = [
        f"/data/v1/accounts/{account_id}/balance",
        f"/data/v1/cards/{account_id}/balance",
    ]
    last_error = None
    for path in endpoints:
        try:
            data = await _tl_get(session, conn, path)
            results = data.get("results", [])
            if results:
                bal = results[0]
                conn.balance = float(bal.get("current", bal.get("available", 0)))
                conn.balance_currency = bal.get("currency", "GBP")
                conn.balance_updated_at = datetime.now(timezone.utc)

                # Also update BankAccount balance
                ba_result = await session.execute(
                    select(BankAccount).where(
                        BankAccount.connection_id == conn.connection_id,
                    )
                )
                ba = ba_result.scalar_one_or_none()
                if ba:
                    ba.balance = conn.balance
                    ba.balance_currency = conn.balance_currency
                    ba.balance_updated_at = conn.balance_updated_at

                await session.commit()
                return
        except Exception as e:
            last_error = e
            continue
    if last_error:
        logger.warning(f"balance fetch failed for {account_id} (tried accounts & cards): {last_error}")


# ── Logging ───────────────────────────────────────────────────────────────

async def _mark_connection_state(session, conn: BankConnection, *, status: str, error: str | None = None, synced_at: datetime | None = None):
    conn.status = status
    conn.last_sync_status = status
    if synced_at:
        conn.last_sync_at = synced_at
    if error:
        conn.last_error = error[:MAX_ERROR_TEXT]
        conn.last_error_at = datetime.now(timezone.utc)
    else:
        conn.last_error = None
        conn.last_error_at = None
    await session.commit()

async def _log_sync(session, user_id: str, connection_id: str, event: str, status: str = "info", message: str | None = None, details: dict | None = None):
    try:
        session.add(SyncLog(user_id=user_id, connection_id=connection_id, provider="truelayer", event=event, status=status, message=message, details=details))
        await session.commit()
    except Exception as e:
        logger.error(f"sync log fail: {e}")


async def _log_oauth(session, user_id, event, payload):
    try:
        session.add(TrueLayerLog(user_id=user_id, endpoint=event, request_body=payload))
        await session.commit()
    except Exception as e:
        logger.error(f"oauth log fail: {e}")


# ── Router ────────────────────────────────────────────────────────────────

async def _recover_connection(session, conn: BankConnection) -> bool:
    """Try to restore an erroneously inactive connection without OAuth.

    Probe the exact account linked to this TrueLayer record. An HTTP 200 with
    its balance proves the saved tokens still work. Do not reattach unrelated
    bank accounts by name or conceal a genuinely revoked consent.
    """
    if conn.status == "active":
        return True
    if not conn.account_id or not (conn.refresh_token or conn.access_token):
        return False

    last_error = None
    for path in (
        f"/data/v1/accounts/{conn.account_id}/balance",
        f"/data/v1/cards/{conn.account_id}/balance",
    ):
        try:
            data = await _tl_get(session, conn, path)
            if isinstance(data, dict) and data.get("results"):
                await _mark_connection_state(session, conn, status="active")
                logger.info("Recovered previously inactive TrueLayer connection %s", conn.connection_id)
                return True
        except Exception as exc:
            last_error = exc
            if is_reauth_error(exc):
                break

    if last_error:
        conn.status = "reconnect_required" if is_reauth_error(last_error) else "error"
        conn.last_sync_status = conn.status
        conn.last_error = connection_error_message(last_error)
    conn.last_error_at = datetime.now(timezone.utc)
    await session.commit()
    return False


def _eligible_for_background_recovery(conn: BankConnection) -> bool:
    if conn.status == "active":
        return True
    if not (conn.refresh_token or conn.access_token):
        return False
    # Retry temporary failures after 15 min, but avoid repeatedly probing
    # genuinely revoked bank authorisations every five minutes.
    interval = timedelta(hours=24) if conn.status == "reconnect_required" else timedelta(minutes=15)
    last = conn.last_error_at
    if last is not None:
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) - last < interval:
            return False
    return True


def build_router() -> APIRouter:
    router = APIRouter(prefix="/truelayer", tags=["truelayer"])

    def _backend_callback_url(request: Request, cfg: dict) -> str:
        """Resolve the exact TrueLayer callback URL.

        Prefer the admin/env configured redirect URI because TrueLayer requires
        an exact string match with the URL registered in the console.
        Fall back to the live request only when no configured redirect exists.
        """
        configured = (cfg.get("redirect_uri") or "").strip()
        if configured:
            return configured

        scheme = request.headers.get("x-forwarded-proto") or request.url.scheme or "https"
        if scheme not in ("http", "https"):
            scheme = "https"
        host = (
            request.headers.get("x-forwarded-host")
            or request.headers.get("host")
            or request.url.hostname
            or urlparse(os.environ.get("RENDER_EXTERNAL_URL", "")).hostname
            or "budget-pro-4jlg.onrender.com"
        )
        derived = f"{scheme}://{host}/api/truelayer/callback"
        logger.warning("TrueLayer redirect_uri not configured; derived %s. Register this exact URL in TrueLayer Console.", derived)
        return derived

    @router.get("/auth-url")
    async def get_auth_url(request: Request, from_date: Optional[str] = Query(None), user: dict = Depends(get_current_user)):
        sm = request.app.state.db
        async with sm() as session:
            if not await _is_configured(session):
                raise HTTPException(400, "TrueLayer not configured by the administrator.")
            cfg = await _tl_config_from_db(session)
            env = cfg.get("environment", "sandbox")
            state = secrets.token_urlsafe(24)
            nonce = secrets.token_urlsafe(16)
            import_from_date = parse_import_from_date(from_date)
            redirect_uri = _backend_callback_url(request, cfg)
            logger.info("truelayer auth-url: env=%s redirect_uri=%r scheme=%s host=%s xfp=%s",
                        env, redirect_uri, request.url.scheme, request.url.hostname,
                        request.headers.get("x-forwarded-proto", ""))
            session.add(
                TrueLayerState(
                    state=state, user_id=user["user_id"],
                    redirect_uri=redirect_uri,
                    meta={"from_date": import_from_date} if import_from_date else {},
                    expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
                )
            )
            # Clean up expired states
            await session.execute(
                delete(TrueLayerState).where(TrueLayerState.expires_at < datetime.now(timezone.utc))
            )
            params = _build_auth_link_params(
                cfg,
                env=env,
                redirect_uri=redirect_uri,
                state=state,
                nonce=nonce,
                user_email=user.get("email", ""),
            )
            auth_url = f"{cfg['auth_url']}/?{urlencode(params)}"
            await _log_oauth(session, user["user_id"], "auth_url_generated", {"state": state, "redirect_uri": redirect_uri})
            await session.commit()
            return {"auth_url": auth_url, "state": state, "redirect_uri": redirect_uri}

    @router.get("/callback")
    async def callback(request: Request, code: str = Query(None), state: str = Query(None), error: str = Query(None), error_description: str = Query(None)):
        sm = request.app.state.db
        frontend = _frontend_base_url()
        try:
            async with sm() as session:
                if error:
                    await _log_oauth(session, None, "callback_error", {"error": error, "desc": error_description})
                    return RedirectResponse(_connections_url(frontend, "failed", reason=error))
                if not code or not state:
                    return RedirectResponse(_connections_url(frontend, "failed", reason="missing_params"))
                result = await session.execute(select(TrueLayerState).where(TrueLayerState.state == state))
                state_doc = result.scalar_one_or_none()
                if not state_doc:
                    return RedirectResponse(_connections_url(frontend, "failed", reason="invalid_state"))
                state_expires = state_doc.expires_at
                if state_expires and state_expires.tzinfo is None:
                    state_expires = state_expires.replace(tzinfo=timezone.utc)
                if state_expires and state_expires < datetime.now(timezone.utc):
                    await session.delete(state_doc)
                    await session.commit()
                    return RedirectResponse(_connections_url(frontend, "failed", reason="expired_state"))
                user_id = state_doc.user_id
                state_meta = state_doc.meta or {}
                raw_from_date = state_meta.get("from_date") if isinstance(state_meta, dict) else None
                import_from_date = _parse_date_str(raw_from_date)
                connection_id_to_update = state_meta.get("connection_id") if isinstance(state_meta, dict) else None
                try:
                    token_data = await _exchange_code(code, state_doc.redirect_uri, session)
                except Exception as e:
                    await _log_oauth(session, user_id, "token_exchange_failed", {"error": str(e)})
                    return RedirectResponse(_connections_url(frontend, "failed", reason="token_exchange"))

                # Reconnect flow — update existing connection tokens
                if connection_id_to_update:
                    result = await session.execute(
                        select(BankConnection).where(
                            BankConnection.connection_id == connection_id_to_update,
                            BankConnection.user_id == user_id,
                        )
                    )
                    existing = result.scalar_one_or_none()
                    if existing:
                        existing.access_token = _encrypt(token_data["access_token"])
                        existing.refresh_token = _encrypt(_token_value(token_data.get("refresh_token")))
                        existing.expires_at = datetime.now(timezone.utc) + timedelta(seconds=token_data.get("expires_in", 3600))
                        existing.status = "active"
                        existing.last_error = None
                        existing.last_error_at = None
                        existing.last_sync_status = "connected"
                        existing.update_count = (existing.update_count or 0) + 1
                        # Update associated BankAccount so it's no longer flagged offline
                        try:
                            ba_q = await session.execute(
                                select(BankAccount).where(
                                    BankAccount.user_id == user_id,
                                    BankAccount.connection_id == existing.connection_id,
                                )
                            )
                            ba_row = ba_q.scalar_one_or_none()
                            if ba_row:
                                ba_row.is_offline = False
                                ba_row.provider = "truelayer"
                        except Exception as e:
                            logger.error(f"reconnect BankAccount update failed: {e}")
                        await session.delete(state_doc)
                        await session.commit()
                        # Trigger initial sync for reconnected connection
                        try:
                            _, _ = await _sync_connection(session, existing, user_id)
                        except Exception as e:
                            logger.error(f"reconnect sync failed for {existing.connection_id}: {e}")
                        account_id = existing.account_id
                        return RedirectResponse(f"{frontend.rstrip('/')}/accounts/{account_id}?reconnected=1")

                # New connection flow
                accounts = await _fetch_accounts(token_data["access_token"], session)
                if not accounts:
                    await _log_oauth(session, user_id, "no_accounts_selected", {"state": state, "meta": state_meta})
                    await session.delete(state_doc)
                    await session.commit()
                    return RedirectResponse(_connections_url(frontend, "failed", reason="no_accounts"))
                created_connections = []
                for acc in accounts:
                    provider_info = acc.get("provider") or {}
                    connection_id = f"conn_{uuid.uuid4().hex[:12]}"
                    provider_name = provider_info.get("display_name")
                    config = {"account_ids": [acc.get("account_id", "")]} if acc.get("account_id") else {}
                    if provider_name:
                        config["institution"] = provider_name
                    conn = BankConnection(
                        connection_id=connection_id, user_id=user_id, provider="truelayer",
                        account_id=acc.get("account_id") or provider_info.get("provider_id", "unknown"),
                        account_name=acc.get("display_name") or provider_info.get("display_name", "UK Bank"),
                        account_type=acc.get("account_type", ""),
                        access_token=_encrypt(token_data["access_token"]),
                        refresh_token=_encrypt(_token_value(token_data.get("refresh_token"))),
                        expires_at=datetime.now(timezone.utc) + timedelta(seconds=token_data.get("expires_in", 3600)),
                        import_start_date=import_from_date,
                        config=config,
                        status="active",
                        last_sync_status="connected",
                    )
                    session.add(conn)
                    created_connections.append(conn)

                    # Also create a BankAccount entry for the new account system
                    acct_type = acc.get("account_type", "").lower()
                    if acct_type not in ("current", "savings", "cash", "credit"):
                        acct_type = "current"
                    ba_acct_id = conn.account_id or f"acct_{uuid.uuid4().hex[:12]}"
                    ba = BankAccount(
                        account_id=ba_acct_id,
                        user_id=user_id,
                        name=acc.get("display_name") or provider_info.get("display_name", "UK Bank"),
                        type=acct_type,
                        balance=0,
                        currency="GBP",
                        provider="truelayer",
                        connection_id=connection_id,
                        is_offline=False,
                    )
                    session.add(ba)
                await session.delete(state_doc)
                await _log_oauth(session, user_id, "connection_success", {"accounts_count": len(accounts)})
                await session.commit()
                # Trigger initial sync for all new connections
                for conn in created_connections:
                    try:
                        _, _ = await _sync_connection(session, conn, user_id)
                    except Exception as e:
                        logger.error(f"initial sync failed for {conn.connection_id}: {e}")
                return RedirectResponse(f"{frontend.rstrip('/')}/accounts?status=success&accounts={len(accounts)}")
        except Exception as e:
            rid = getattr(request.state, "request_id", "?")
            logger.exception("RID=%s TrueLayer callback failed: %s", rid, e)
            return RedirectResponse(_connections_url(frontend, "failed", reason="callback_error"))

    @router.get("/connections")
    async def list_connections(request: Request, user: dict = Depends(get_current_user)):
        sm = request.app.state.db
        async with sm() as session:
            result = await session.execute(select(BankConnection).where(BankConnection.user_id == user["user_id"]).order_by(BankConnection.created_at.desc()))
            rows = result.scalars().all()
            result2 = await session.execute(
                select(Transaction.user_id, func.count().label("cnt")).where(Transaction.user_id == user["user_id"]).group_by(Transaction.user_id)
            )
            tx_counts = {}
            for row in result2:
                tx_counts[row.user_id] = row.cnt
            result3 = await session.execute(
                select(SyncLog).where(SyncLog.user_id == user["user_id"]).order_by(SyncLog.created_at.desc()).limit(20)
            )
            recent_syncs = result3.scalars().all()
            return {
                "connections": [
                    {"connection_id": c.connection_id, "account_id": c.account_id,
                     "account_name": c.nickname or c.account_name, "account_type": c.account_type,
                     "provider": c.provider, "status": c.status,
                     "created_at": c.created_at.isoformat() if c.created_at else None,
                     "expires_at": c.expires_at.isoformat() if c.expires_at else None,
                     "last_sync_at": c.last_sync_at.isoformat() if c.last_sync_at else None,
                     "last_sync_status": c.last_sync_status or c.status,
                     "last_error": c.last_error,
                     "last_error_at": c.last_error_at.isoformat() if c.last_error_at else None,
                     "config": c.config or {},
                     "import_from_date": c.import_start_date.isoformat() if c.import_start_date else None,
                     "nickname": c.nickname or c.account_name,
                     "balance": float(c.balance) if c.balance is not None else None,
                     "balance_currency": c.balance_currency,
                     "balance_updated_at": c.balance_updated_at.isoformat() if c.balance_updated_at else None}
                    for c in rows
                ],
                "total_transactions": tx_counts.get(user["user_id"], 0),
                "recent_syncs": [
                    {"event": s.event, "status": s.status, "message": s.message,
                     "created_at": s.created_at.isoformat() if s.created_at else None}
                    for s in recent_syncs
                ],
            }

    @router.post("/connections/{connection_id}/verify")
    async def verify_connection(connection_id: str, request: Request, user: dict = Depends(get_current_user)):
        """Validate a saved TrueLayer connection before requesting bank reauthorisation.

        A stale sync failure or expired access token alone is not proof that the
        bank consent has expired. Only clear a reconnect warning after a real
        successful authenticated balance request.
        """
        sm = request.app.state.db
        async with sm() as session:
            result = await session.execute(select(BankConnection).where(
                BankConnection.connection_id == connection_id,
                BankConnection.user_id == user["user_id"],
                BankConnection.provider == "truelayer",
            ))
            conn = result.scalar_one_or_none()
            if not conn:
                raise HTTPException(404, "Bank connection not found")
            if not conn.account_id:
                raise HTTPException(400, "Bank account reference unavailable")
            # The existing API function refreshes short-lived access tokens.
            connected = await _recover_connection(session, conn) if conn.status != "active" else True
            if connected:
                return {"status": "active", "connected": True, "connection_id": conn.connection_id}
            return {"status": conn.status, "connected": False, "connection_id": conn.connection_id}

    @router.get("/connections/{connection_id}")
    async def get_connection(connection_id: str, request: Request, user: dict = Depends(get_current_user)):
        sm = request.app.state.db
        async with sm() as session:
            result = await session.execute(
                select(BankConnection).where(
                    BankConnection.connection_id == connection_id,
                    BankConnection.user_id == user["user_id"],
                )
            )
            conn = result.scalar_one_or_none()
            if not conn:
                raise HTTPException(status_code=404, detail="Connection not found")
            tx_count_result = await session.execute(
                select(func.count()).where(
                    Transaction.connection_id == connection_id,
                    Transaction.user_id == user["user_id"],
                )
            )
            tx_count = tx_count_result.scalar() or 0
            last_tx_result = await session.execute(
                select(Transaction).where(
                    Transaction.connection_id == connection_id,
                    Transaction.user_id == user["user_id"],
                )
                .order_by(Transaction.date.desc()).limit(1)
            )
            last_tx = last_tx_result.scalar_one_or_none()
            return {
                "connection_id": conn.connection_id,
                "account_id": conn.account_id,
                "account_name": conn.nickname or conn.account_name,
                "account_type": conn.account_type,
                "provider": conn.provider,
                "status": conn.status,
                "created_at": conn.created_at.isoformat() if conn.created_at else None,
                "expires_at": conn.expires_at.isoformat() if conn.expires_at else None,
                "last_sync_at": conn.last_sync_at.isoformat() if conn.last_sync_at else None,
                "last_sync_status": conn.last_sync_status or conn.status,
                "last_error": conn.last_error,
                "last_error_at": conn.last_error_at.isoformat() if conn.last_error_at else None,
                "config": conn.config or {},
                "import_from_date": conn.import_start_date.isoformat() if conn.import_start_date else None,
                "nickname": conn.nickname or conn.account_name,
                "balance": float(conn.balance) if conn.balance is not None else None,
                "balance_currency": conn.balance_currency,
                "balance_updated_at": conn.balance_updated_at.isoformat() if conn.balance_updated_at else None,
                "transaction_count": tx_count,
                "last_transaction_date": last_tx.date.isoformat() if last_tx and last_tx.date else None,
            }

    @router.post("/reconnect/{connection_id}")
    async def reconnect_connection(connection_id: str, request: Request, user: dict = Depends(get_current_user)):
        sm = request.app.state.db
        async with sm() as session:
            result = await session.execute(
                select(BankConnection).where(
                    BankConnection.connection_id == connection_id,
                    BankConnection.user_id == user["user_id"],
                )
            )
            conn = result.scalar_one_or_none()
            if not conn:
                raise HTTPException(404, "Connection not found")
            if not await _is_configured(session):
                raise HTTPException(400, "TrueLayer not configured by the administrator.")
            cfg = await _tl_config_from_db(session)
            env = cfg.get("environment", "sandbox")
            state = secrets.token_urlsafe(24)
            nonce = secrets.token_urlsafe(16)
            redirect_uri = _backend_callback_url(request, cfg)
            session.add(
                TrueLayerState(
                    state=state, user_id=user["user_id"],
                    redirect_uri=redirect_uri,
                    meta={"connection_id": connection_id,
                          "from_date": conn.import_start_date.isoformat() if conn.import_start_date else None},
                    expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
                )
            )
            await session.execute(
                delete(TrueLayerState).where(TrueLayerState.expires_at < datetime.now(timezone.utc))
            )
            params = _build_auth_link_params(
                cfg,
                env=env,
                redirect_uri=redirect_uri,
                state=state,
                nonce=nonce,
                user_email=user.get("email", ""),
            )
            auth_url = f"{cfg['auth_url']}/?{urlencode(params)}"
            await session.commit()
            return {"auth_url": auth_url, "state": state, "redirect_uri": redirect_uri}

    @router.post("/sync")
    async def sync_transactions(request: Request, user: dict = Depends(get_current_user)):
        async with _sync_lock:
            sm = request.app.state.db
            async with sm() as session:
                result = await session.execute(
                    select(BankConnection).where(
                        BankConnection.user_id == user["user_id"],
                        BankConnection.status.in_(("active", "error", "reconnect_required")),
                        BankConnection.provider == "truelayer",
                    )
                )
                conns = result.scalars().all()
                if not conns:
                    raise HTTPException(400, "No active bank connections")
                total_new = 0
                total_dup = 0
                errors = []
                successful = 0
                for conn in conns:
                    try:
                        if not await _recover_connection(session, conn):
                            errors.append({"connection_id": conn.connection_id, "error": "Connection could not be verified"})
                            continue
                        new, dup = await _sync_connection(session, conn, user["user_id"])
                        total_new += new
                        total_dup += dup
                        successful += 1
                    except Exception as e:
                        logger.error(f"sync failed for {conn.connection_id}: {e}")
                        errors.append({"connection_id": conn.connection_id, "error": str(e)[:200]})
                        await _log_sync(session, user["user_id"], conn.connection_id, "sync_failed", "error", str(e)[:500])
                if not successful:
                    raise HTTPException(409, "No bank connections could be verified. Reconnect only if your bank authorisation has genuinely expired.")
                await _log_sync(session, user["user_id"], "all", "sync_complete", "success",
                               f"Imported {total_new} new, skipped {total_dup} duplicates across {successful} connections")
                return {"ok": True, "connections_synced": successful, "new_transactions": total_new, "duplicates_skipped": total_dup, "errors": errors}

    @router.post("/sync/all")
    async def sync_all_users(request: Request):
        """Background sync - called by cron or scheduler. Requires a configured secret token."""
        token = request.headers.get("X-Sync-Secret", "")
        expected = os.environ.get("SYNC_SECRET", "")
        if not expected:
            raise HTTPException(503, "SYNC_SECRET is not configured")
        if not token or not hmac.compare_digest(token, expected):
            raise HTTPException(403, "Invalid sync secret")
        result = await run_background_sync(request.app.state.db)
        return result

    @router.put("/connections/{connection_id}")
    async def update_connection(connection_id: str, request: Request, user: dict = Depends(get_current_user)):
        sm = request.app.state.db
        async with sm() as session:
            result = await session.execute(
                select(BankConnection).where(BankConnection.connection_id == connection_id, BankConnection.user_id == user["user_id"])
            )
            conn = result.scalar_one_or_none()
            if not conn:
                raise HTTPException(404, "Connection not found")
            body = await request.json()
            if "nickname" in body:
                conn.nickname = body["nickname"]
            if "import_start_date" in body:
                try:
                    conn.import_start_date = date.fromisoformat(body["import_start_date"])
                except (ValueError, TypeError):
                    raise HTTPException(400, "Invalid date format. Use YYYY-MM-DD")
            await session.commit()
            await _log_sync(session, user["user_id"], connection_id, "connection_updated", "info", "Nickname or settings updated")
            return {"ok": True}

    @router.delete("/connections/{connection_id}")
    async def remove_connection(connection_id: str, request: Request, user: dict = Depends(get_current_user)):
        sm = request.app.state.db
        async with sm() as session:
            result = await session.execute(select(BankConnection).where(BankConnection.connection_id == connection_id, BankConnection.user_id == user["user_id"]))
            conn = result.scalar_one_or_none()
            if not conn:
                raise HTTPException(404, "Connection not found")
            await session.delete(conn)
            await session.commit()
            await _log_sync(session, user["user_id"], connection_id, "connection_removed", "info")
            return {"ok": True}

    @router.get("/logs")
    async def get_logs(request: Request, user: dict = Depends(get_current_user)):
        sm = request.app.state.db
        async with sm() as session:
            result = await session.execute(select(SyncLog).where(SyncLog.user_id == user["user_id"]).order_by(SyncLog.created_at.desc()).limit(50))
            logs = result.scalars().all()
            return {"logs": [{"id": str(log_entry.id), "event": log_entry.event, "status": log_entry.status, "message": log_entry.message, "created_at": log_entry.created_at.isoformat() if log_entry.created_at else None} for log_entry in logs]}

    return router


# Exported for background scheduler (module-level, not inside build_router)
async def run_background_sync(db_maker) -> dict:
    """Sync active connections and safely recover previously failed ones."""
    async with _sync_lock:
        sm = db_maker
        async with sm() as session:
            result = await session.execute(
                select(BankConnection).where(
                    BankConnection.status.in_(("active", "error", "reconnect_required")),
                    BankConnection.provider == "truelayer",
                )
            )
            conns = result.scalars().all()
            total_new = 0
            total_dup = 0
            synced = 0
            for conn in conns:
                if not _eligible_for_background_recovery(conn):
                    continue
                try:
                    if not await _recover_connection(session, conn):
                        continue
                    new, dup = await _sync_connection(session, conn, conn.user_id)
                    total_new += new
                    total_dup += dup
                    synced += 1
                except Exception as e:
                    logger.error(f"background sync failed for {conn.connection_id}: {e}")
                    await _log_sync(session, conn.user_id, conn.connection_id, "background_sync_failed", "error", str(e)[:500])
            logger.info(f"Background sync: {total_new} new, {total_dup} duplicates, {synced} connections")
            return {"ok": True, "connections_synced": synced, "new_transactions": total_new, "duplicates_skipped": total_dup}


# ── Sync engine ───────────────────────────────────────────────────────────

def _sync_from_date(conn: BankConnection, overlap_days: int = 7) -> str | None:
    """Use a bounded overlap to catch delayed bank postings without full-history downloads."""
    start_date = conn.import_start_date
    last_sync_at = conn.last_sync_at
    if last_sync_at is not None:
        if last_sync_at.tzinfo is None:
            last_sync_at = last_sync_at.replace(tzinfo=timezone.utc)
        overlap_start = (last_sync_at - timedelta(days=overlap_days)).date()
        if start_date is None or overlap_start > start_date:
            start_date = overlap_start
    if start_date is None:
        return None
    return f"{start_date.isoformat()}T00:00:00Z"


async def _sync_connection(session, conn: BankConnection, user_id: str) -> tuple:
    new_count = 0
    dup_count = 0
    page = 1
    has_more = True
    from_date = _sync_from_date(conn)
    started_at = datetime.now(timezone.utc)
    existing_hashes = set()

    await _log_sync(session, user_id, conn.connection_id, "sync_started", "info", f"Starting sync for {conn.account_name}")
    result = await session.execute(
        select(Transaction.transaction_id).where(
            Transaction.user_id == user_id,
            Transaction.account_id == conn.account_id,
            Transaction.source == "truelayer",
        )
    )
    for row in result.scalars().all():
        existing_hashes.add(row)

    try:
        while has_more:
            params: dict[str, int | str] = {
                "page": page,
                "page_size": SYNC_PAGE_SIZE,
            }
            if from_date:
                params["from"] = from_date
            try:
                data = await _tl_get(session, conn, f"/data/v1/accounts/{conn.account_id}/transactions", params=params)
            except Exception as e:
                try:
                    data = await _tl_get(session, conn, f"/data/v1/cards/{conn.account_id}/transactions", params=params)
                except Exception:
                    await _log_sync(session, user_id, conn.connection_id, "sync_page_failed", "error", str(e)[:500])
                    raise

            results = data.get("results", [])
            if not results:
                break

            for tx in results:
                amount = float(tx.get("amount", 0))
                ts = tx.get("timestamp", tx.get("date", ""))
                desc = (tx.get("description") or tx.get("transaction_category", "") or "")[:200]
                merchant = (tx.get("merchant_name") or tx.get("meta", {}).get("provider_merchant_name") or "")[:255]
                cat = (tx.get("transaction_classification") or [""])[0] or "uncategorized"

                sync_id = transaction_sync_id(conn.connection_id, conn.account_id, tx, ts, desc, amount)
                if sync_id in existing_hashes:
                    dup_count += 1
                    continue

                try:
                    tx_date = datetime.fromisoformat(ts.replace("Z", "+00:00")) if ts else datetime.now(timezone.utc)
                except (ValueError, TypeError):
                    tx_date = datetime.now(timezone.utc)

                tx_obj = Transaction(
                    transaction_id=sync_id,
                    user_id=user_id,
                    account_id=conn.account_id,
                    connection_id=conn.connection_id,
                    amount=amount,
                    currency=tx.get("currency", "GBP"),
                    description=desc,
                    category=cat,
                    merchant_name=merchant or None,
                    date=tx_date,
                    source="truelayer",
                    approval_status="unapproved",
                    category_approval_status="unapproved",
                )
                session.add(tx_obj)
                existing_hashes.add(sync_id)
                new_count += 1

            total_pages = data.get("total_pages", data.get("totalPages", 1))
            has_more = page < total_pages
            page += 1

        # Also fetch and store current balance
        try:
            await _fetch_and_store_balances(session, conn)
        except Exception as e:
            logger.warning(f"balance sync failed for {conn.connection_id}: {e}")

        conn.update_count = (conn.update_count or 0) + 1
        await session.commit()

        # Categorise only imported rows that do not already have a suggestion.
        # This avoids re-running AI for the same unapproved transactions on every sync.
        try:
            result = await session.execute(
                select(Transaction)
                .where(
                    Transaction.connection_id == conn.connection_id,
                    Transaction.user_id == user_id,
                    Transaction.approval_status == "unapproved",
                    Transaction.ai_suggested_categories.is_(None),
                )
                .order_by(Transaction.date.desc())
                .limit(50)
            )
            unclassified = result.scalars().all()
            if unclassified:
                cat_count = 0
                for tx in unclassified:
                    new_cat = await _ai_categorise(
                        tx.description,
                        tx.merchant_name,
                        tx.amount,
                        session,
                        user_id,
                    )
                    if not new_cat or new_cat == "uncategorized":
                        tx.ai_suggested_categories = {"suggestions": []}
                        tx.ai_reason = "No reliable category suggestion available."
                        continue
                    tx.category = new_cat
                    tx.ai_selected_category = new_cat
                    tx.ai_confidence = 0.75
                    tx.ai_reason = "Suggested during bank import review."
                    tx.ai_suggested_categories = {
                        "suggestions": [
                            {
                                "category": new_cat,
                                "confidence": 0.75,
                                "reason": "Suggested during bank import review.",
                                "source": "ai",
                            },
                            {
                                "category": "miscellaneous",
                                "confidence": 0.2,
                                "reason": "Fallback option.",
                                "source": "fallback",
                            },
                            {
                                "category": "uncategorized",
                                "confidence": 0,
                                "reason": "Review manually.",
                                "source": "fallback",
                            },
                        ]
                    }
                    tx.category_approval_status = "unapproved"
                    cat_count += 1
                await session.commit()
                if cat_count:
                    logger.info(
                        "AI suggested categories for %s transactions for %s",
                        cat_count,
                        conn.connection_id,
                    )
        except Exception as e:
            logger.warning("AI categorisation failed for %s: %s", conn.connection_id, e)

        await _mark_connection_state(
            session,
            conn,
            status="active",
            synced_at=started_at,
        )
        await _log_sync(
            session,
            user_id,
            conn.connection_id,
            "sync_completed",
            "success",
            f"Imported {new_count} new, skipped {dup_count} duplicates from {conn.account_name}",
            {"new": new_count, "duplicates": dup_count},
        )
        return new_count, dup_count
    except Exception as e:
        status = "reconnect_required" if is_reauth_error(e) else "error"
        error = connection_error_message(e)
        conn.last_sync_status = status
        conn.last_error = error
        conn.last_error_at = datetime.now(timezone.utc)
        conn.status = status
        await session.commit()
        await _log_sync(
            session,
            user_id,
            conn.connection_id,
            "sync_failed",
            "error",
            error,
            {"status": status, "reconnect_required": status == "reconnect_required"},
        )
        raise
