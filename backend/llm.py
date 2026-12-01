"""Shared LLM helper — direct Google Gemini API (preferred) + OpenRouter fallback."""
import asyncio
import json
import logging
import os
from datetime import datetime, timezone

import httpx

logger = logging.getLogger(__name__)

OPENROUTER_API = "https://openrouter.ai/api/v1/chat/completions"
GEMINI_API = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


class LLMProviderError(RuntimeError):
    """Sanitized failure, suitable for diagnostic logs without response bodies."""

    def __init__(self, provider: str, reason: str, status: int | None = None):
        self.provider = provider
        self.reason = reason
        self.status = status
        super().__init__(f"{provider}: {reason}" + (f" ({status})" if status else ""))


_llm_client: httpx.AsyncClient | None = None


async def get_llm_client() -> httpx.AsyncClient:
    global _llm_client
    if _llm_client is None:
        _llm_client = httpx.AsyncClient(timeout=90.0)
    return _llm_client


async def close_llm_client():
    global _llm_client
    if _llm_client:
        await _llm_client.aclose()
        _llm_client = None


MODEL_COSTS = {
    "gemini-2.5-flash-lite": {"input": 0.1e-6, "output": 0.4e-6},
    "gemini-2.5-flash": {"input": 0.3e-6, "output": 2.5e-6},
    "gemini-2.0-flash": {"input": 0.1e-6, "output": 0.4e-6},
    "openai/gpt-4o-mini": {"input": 0.15e-6, "output": 0.6e-6},
    "openai/gpt-4o": {"input": 2.5e-6, "output": 10e-6},
    "anthropic/claude-3-haiku": {"input": 0.25e-6, "output": 1.25e-6},
    "anthropic/claude-sonnet-4": {"input": 3e-6, "output": 15e-6},
    "anthropic/claude-opus-4": {"input": 15e-6, "output": 75e-6},
}

def _model_key(model: str) -> str:
    for k in sorted(MODEL_COSTS, key=len, reverse=True):
        if model.startswith(k):
            return k
    return "openai/gpt-4o-mini"

def estimate_cost(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    k = _model_key(model)
    costs = MODEL_COSTS.get(k, {"input": 0.15e-6, "output": 0.6e-6})
    return round(prompt_tokens * costs["input"] + completion_tokens * costs["output"], 6)


async def _call_gemini(system: str, prompt: str, model: str, api_key: str,
                       max_tokens: int, temperature: float, json_mode: bool,
                       ) -> tuple[str, str, str, int, int, float]:
    """Call Google Gemini REST API directly. Returns (text, provider, model, pt, ct, cost)."""
    model_id = model.split("/", 1)[1] if model.startswith("google/") else model
    url = GEMINI_API.format(model=model_id)
    generation_config = {
        "temperature": temperature,
        "maxOutputTokens": max_tokens,
    }
    if json_mode:
        generation_config["responseMimeType"] = "application/json"
    payload = {
        "contents": [
            {
                "role": "user",
                "parts": [{"text": f"{system}\n\n{prompt}"}],
            }
        ],
        "generationConfig": generation_config,
    }
    client = await get_llm_client()
    resp: httpx.Response | None = None
    for attempt in range(4):
        resp = await client.post(url, headers={"x-goog-api-key": api_key}, json=payload)
        if resp.status_code == 429 and attempt < 3:
            wait = 2 ** attempt
            logger.warning(f"Gemini rate-limited (429), retrying in {wait}s (attempt {attempt + 1}/3)")
            await asyncio.sleep(wait)
            continue
        if resp.status_code != 200:
            logger.warning("Gemini request failed: status=%s model=%s", resp.status_code, model_id)
            raise LLMProviderError("google", "rate_limited" if resp.status_code == 429 else "http_error", resp.status_code)
        break
    if resp is None:
        raise RuntimeError("LLM returned no HTTP response")
    data = resp.json()
    try:
        text = (data.get("candidates", [{}])[0]
                    .get("content", {})
                    .get("parts", [{}])[0]
                    .get("text", ""))
    except (IndexError, AttributeError):
        text = ""
    if not text and data.get("candidates"):
        text = data["candidates"][0].get("output", "")
    candidate = (data.get("candidates") or [{}])[0]
    finish = candidate.get("finishReason")
    if finish not in (None, "STOP"):
        raise LLMProviderError("google", "incomplete_completion")
    if not isinstance(text, str) or not text.strip():
        raise LLMProviderError("google", "empty_content")
    usage = data.get("usageMetadata", {})
    prompt_tokens = usage.get("promptTokenCount", 0)
    completion_tokens = usage.get("candidatesTokenCount", 0)
    cost = estimate_cost(model_id, prompt_tokens, completion_tokens)
    return text, "google", model_id, prompt_tokens, completion_tokens, cost


async def call_llm(
    system: str,
    prompt: str,
    model: str = "openrouter/free",
    api_key: str | None = None,
    max_tokens: int = 4096,
    temperature: float = 0.1,
    json_mode: bool = True,
    provider_hint: str | None = None,
    strict_parameters: bool = False,
    retry_rate_limit: bool = True,
) -> tuple[str, str, str, int, int, float]:
    """Call LLM. Uses Gemini REST API when GEMINI_API_KEY is set, else OpenRouter.
    Returns (response_text, provider, model, prompt_toks, completion_toks, cost)."""
    gemini_key = (api_key if provider_hint in (None, "google", "gemini") else None) or os.environ.get("GEMINI_API_KEY", "")
    # The generic free-router alias is not a valid Gemini REST model ID.
    # Only Gemini/default requests go to Google; explicit other-provider
    # models stay on OpenRouter. Keep the existing free router as fallback.
    generic = model == "openrouter/free"
    is_gemini = model.startswith(("gemini-", "google/gemini-"))
    if provider_hint != "openrouter" and gemini_key and (generic or is_gemini):
        gemini_model = (os.environ.get("GEMINI_MODEL", "").strip() or "gemini-2.5-flash-lite") if generic else model
        try:
            result = await _call_gemini(system, prompt, gemini_model, gemini_key,
                                        max_tokens, temperature, json_mode)
            if not result[0] or not result[0].strip():
                raise RuntimeError("Gemini returned an empty response")
            return result
        except (RuntimeError, httpx.HTTPError, ValueError) as exc:
            if not generic or not os.environ.get("OPENROUTER_API_KEY"):
                raise
            logger.warning("Gemini unavailable; falling back to configured free router (%s)", type(exc).__name__)

    # OpenRouter fallback
    key = (api_key if provider_hint == "openrouter" else None) or os.environ.get("OPENROUTER_API_KEY", "")
    if not key:
        raise RuntimeError("No API key configured for LLM calls")

    # Map bare gemini model names to OpenRouter slugs when falling back
    or_model = model
    if model.startswith("gemini") and not model.startswith("openrouter"):
        or_model = f"google/{model}"

    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "HTTP-Referer": os.environ.get("FRONTEND_URL", ""),
    }

    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})

    body = {
        "model": or_model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    if json_mode:
        body["response_format"] = {"type": "json_object"}
        if strict_parameters:
            body["provider"] = {"require_parameters": True}
    if strict_parameters and (or_model.endswith(":free") or or_model == "openrouter/free"):
        body.setdefault("provider", {}).update({"max_price": {"prompt": 0, "completion": 0}})

    client = await get_llm_client()
    # Retry up to 3 times with exponential backoff on 429
    resp: httpx.Response | None = None
    for attempt in range(4):
        resp = await client.post(OPENROUTER_API, headers=headers, json=body)
        if resp.status_code == 429 and attempt < 3 and retry_rate_limit:
            wait = 2 ** attempt
            logger.warning(f"LLM rate-limited (429), retrying in {wait}s (attempt {attempt + 1}/3)")
            await asyncio.sleep(wait)
            continue
        if resp.status_code != 200:
            logger.warning("OpenRouter request failed: status=%s model=%s", resp.status_code, or_model)
            raise LLMProviderError("openrouter", "rate_limited" if resp.status_code == 429 else "http_error", resp.status_code)
        break
    if resp is None:
        raise RuntimeError("LLM returned no HTTP response")
    data = resp.json()

    if not isinstance(data, dict) or data.get("error"):
        raise LLMProviderError("openrouter", "response_error")
    choices = data.get("choices", [])
    if not choices:
        raise LLMProviderError("openrouter", "no_choices")
    choice = choices[0]
    finish = choice.get("finish_reason")
    if choice.get("error") or finish in ("error", "length", "content_filter", "tool_calls"):
        raise LLMProviderError("openrouter", str(finish) if finish in ("error", "length", "content_filter", "tool_calls") else "choice_error")
    content = (choice.get("message", {}).get("content") or "")
    if not isinstance(content, str) or not content.strip():
        raise LLMProviderError("openrouter", "empty_content")
    usage = data.get("usage", {})
    prompt_tokens = usage.get("prompt_tokens", 0)
    completion_tokens = usage.get("completion_tokens", 0)
    cost = estimate_cost(or_model, prompt_tokens, completion_tokens)
    used_model = data.get("model") or or_model
    if or_model == "openrouter/free" or or_model.endswith(":free"):
        cost = 0.0
    logger.info("AI completion: provider=openrouter requested=%s used=%s finish=%s output_tokens=%s", or_model, used_model, finish, completion_tokens)
    provider = "openrouter"
    if "claude" in used_model:
        provider = "anthropic"
    elif "gpt" in used_model:
        provider = "openai"
    elif "gemini" in used_model:
        provider = "google"

    return content, provider, used_model, prompt_tokens, completion_tokens, cost

async def track_ai_usage(session, user_id: str, provider: str, model: str,
                         prompt_tokens: int, completion_tokens: int, cost: float,
                         endpoint: str = "general") -> None:
    from db import AiUsage
    try:
        usage = AiUsage(
            user_id=user_id, date=datetime.now(timezone.utc),
            prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
            cost=cost, provider=provider, endpoint=endpoint,
        )
        session.add(usage)
        await session.commit()
    except Exception as e:
        logger.warning(f"AI usage tracking failed: {e}")


def parse_json(text: str) -> dict:
    t = (text or "").strip()
    if t.startswith("```"):
        lines = t.split("\n")
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        t = "\n".join(lines)
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        start = t.find("{")
        end = t.rfind("}")
        if start >= 0 and end > start:
            try:
                return json.loads(t[start:end + 1])
            except json.JSONDecodeError:
                pass
        raise ValueError("Could not parse JSON from LLM response")
