"""Tests for provider errors and real synthetic PDFs."""
import asyncio
import io
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from reportlab.pdfgen import canvas

import llm
from statement_local import parse_pdf_locally
from statements import _ai_parse_statement, _pdf_to_text

SAMPLE = (
    "Date Description Money In Money Out Balance\n"
    "Opening balance 100.00\n"
    "01/12/2026 Grocery shop 12.50 87.50\n"
    "02/12/2026 Refund 10.00 97.50\n"
    "Closing balance 97.50"
)


def test_real_generated_pdf_is_parsed_and_reconciled_without_ai():
    buf = io.BytesIO()
    pdf = canvas.Canvas(buf)
    for i, line in enumerate(SAMPLE.splitlines()):
        pdf.drawString(40, 750 - i * 20, line)
    pdf.save()
    result = parse_pdf_locally(_pdf_to_text(buf.getvalue()))
    assert result is not None
    assert [r["amount"] for r in result["transactions"]] == [-12.5, 10.0]
    assert [r["date"] for r in result["transactions"]] == ["2026-12-01", "2026-12-02"]


def test_unreconciled_pdf_is_rejected():
    assert parse_pdf_locally(SAMPLE.replace("87.50", "89.50")) is None
    assert parse_pdf_locally(SAMPLE.replace("Closing balance 97.50", "Closing balance 96.50")) is None
    assert parse_pdf_locally(SAMPLE + "\n03/12/2026 More 1.00 98.50") is None


def test_dated_opening_and_closing_rows():
    result = parse_pdf_locally(SAMPLE.replace("Opening balance", "30/11/2026 Opening balance").replace("Closing balance", "02/12/2026 Closing balance"))
    assert result is not None
    assert len(result["transactions"]) == 2


@pytest.mark.parametrize("body", [
    {"error": {"message": "provider failed"}, "choices": []},
    {"choices": [{"finish_reason": "error", "message": {"content": "{}"}}]},
    {"choices": [{"finish_reason": "length", "message": {"content": "{}"}}]},
    {"choices": [{"finish_reason": "stop", "message": {"content": ""}}]},
])
def test_http_200_does_not_hide_incomplete_or_empty_completion(monkeypatch, body):
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic")
    client = AsyncMock()
    client.post.return_value = httpx.Response(200, json=body)
    with patch.object(llm, "get_llm_client", new_callable=AsyncMock, return_value=client):
        with pytest.raises(llm.LLMProviderError):
            asyncio.run(llm.call_llm("system", "synthetic", provider_hint="openrouter"))


def test_rate_limit_moves_to_next_model_without_repeated_requests(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic")
    client = AsyncMock()
    client.post.return_value = httpx.Response(429, json={"error": {"message": "rate limited"}})
    with patch.object(llm, "get_llm_client", new_callable=AsyncMock, return_value=client):
        with pytest.raises(llm.LLMProviderError, match="rate_limited"):
            asyncio.run(llm.call_llm("system", "synthetic", provider_hint="openrouter", retry_rate_limit=False))
    client.post.assert_awaited_once()


def test_provider_key_and_json_parameters_are_routed_correctly(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic-google")
    client = AsyncMock()
    client.post.return_value = httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": "{}"}}]})
    with patch.object(llm, "get_llm_client", new_callable=AsyncMock, return_value=client):
        with patch.object(llm, "_call_gemini", new_callable=AsyncMock) as google:
            asyncio.run(llm.call_llm("system", "synthetic", model="openrouter/free", api_key="synthetic-router", provider_hint="openrouter", strict_parameters=True))
    google.assert_not_called()
    kwargs = client.post.call_args.kwargs
    assert kwargs["headers"]["Authorization"] == "Bearer synthetic-router"
    assert kwargs["json"]["provider"]["require_parameters"] is True
    assert kwargs["json"]["provider"]["max_price"]["prompt"] == 0


def test_invalid_json_rows_trigger_fallback(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    bad = ('{"transactions":[{"date":"bad","description":"Purchase","amount":-12.5}]}', "openrouter", "primary", 1, 1, 0.0)
    good = ('{"currency":"GBP","transactions":[{"date":"2026-12-01","description":"Purchase","amount":-12.5}]}', "openrouter", "fallback", 1, 1, 0.0)
    with patch.object(llm, "call_llm", new_callable=AsyncMock, side_effect=[bad, good]) as provider:
        result = asyncio.run(_ai_parse_statement("synthetic"))
    assert provider.await_count == 2
    assert result["transactions"][0]["amount"] == -12.5
