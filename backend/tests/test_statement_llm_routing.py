"""Regression tests for routing a statement's free-model request."""
import asyncio
from unittest.mock import AsyncMock, patch

import httpx
import pytest

import llm
from statements import _ai_parse_statement


def test_free_alias_uses_configured_gemini_model(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-test-model")
    expected = ('{"transactions":[]}', "google", "gemini-test-model", 1, 1, 0.0)
    with patch.object(llm, "_call_gemini", new_callable=AsyncMock, return_value=expected) as google:
        result = asyncio.run(llm.call_llm("system", "synthetic statement"))
    assert result == expected
    assert google.call_args.args[2] == "gemini-test-model"


def test_free_alias_falls_back_when_gemini_fails(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-fallback-key")
    client = AsyncMock()
    client.post.return_value = httpx.Response(
        200, json={"choices": [{"message": {"content": '{"transactions":[]}'}}],
                   "model": "openrouter/free", "usage": {}}
    )
    with patch.object(llm, "_call_gemini", new_callable=AsyncMock, side_effect=RuntimeError("test unavailable")):
        with patch.object(llm, "get_llm_client", new_callable=AsyncMock, return_value=client):
            result = asyncio.run(llm.call_llm("system", "synthetic statement"))
    assert result[0] == '{"transactions":[]}'
    assert client.post.call_args.kwargs["json"]["model"] == "openrouter/free"


def test_explicit_openrouter_model_is_not_sent_to_gemini(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-fallback-key")
    client = AsyncMock()
    client.post.return_value = httpx.Response(
        200, json={"choices": [{"message": {"content": "{}"}}], "usage": {}}
    )
    with patch.object(llm, "_call_gemini", new_callable=AsyncMock) as google:
        with patch.object(llm, "get_llm_client", new_callable=AsyncMock, return_value=client):
            asyncio.run(llm.call_llm("system", "synthetic", model="openai/gpt-4o-mini"))
    google.assert_not_called()
    assert client.post.call_args.kwargs["json"]["model"] == "openai/gpt-4o-mini"


def test_statement_retries_empty_success_response(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    empty = ("", "openrouter", "openrouter/free", 1, 0, 0.0)
    valid = ('{"currency":"GBP","transactions":[{"date":"2026-12-01","description":"Synthetic purchase","amount":-12.5}]}',
             "openrouter", "openrouter/free", 1, 2, 0.0)
    with patch.object(llm, "call_llm", new_callable=AsyncMock, side_effect=[empty, valid]) as provider:
        parsed = asyncio.run(_ai_parse_statement("synthetic statement"))
    assert parsed["transactions"][0]["amount"] == -12.5
    assert provider.await_count == 2


def test_statement_does_not_accept_two_empty_responses(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    empty = ("", "openrouter", "openrouter/free", 1, 0, 0.0)
    with patch.object(llm, "call_llm", new_callable=AsyncMock, return_value=empty) as provider:
        with pytest.raises(RuntimeError, match="failed after retry"):
            asyncio.run(_ai_parse_statement("synthetic statement"))
    assert provider.await_count == 2
