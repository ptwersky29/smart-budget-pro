"""Regression tests for the two production-reported failures."""
import asyncio
import time
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, patch

import jwt
import pytest

import auth
import llm
from db import User
from statement_local import parse_csv_locally, parse_pdf_locally
from statements import _ai_parse_statement


def test_csv_import_preserves_signed_amount_and_refund():
    result = parse_csv_locally(b"Date,Description,Amount,Currency\n01/12/2026,Groceries,-12.50,GBP\n01/12/2026,Shop refund,8.50,GBP\n")
    assert result is not None
    assert result["currency"] == "GBP"
    assert [x["amount"] for x in result["transactions"]] == [-12.5, 8.5]
    assert [x["date"] for x in result["transactions"]] == ["2026-12-01"] * 2


def test_csv_separate_debit_credit_columns():
    result = parse_csv_locally(b"Date,Details,Money Out,Money In\n01/12/2026,Purchase,25.60,\n02/12/2026,Refund,,10.00\n")
    assert result is not None
    assert [x["amount"] for x in result["transactions"]] == [-25.6, 10.0]


def test_csv_rejects_bad_rows_instead_of_partial_import():
    assert parse_csv_locally(b"Date,Details,Amount\n01/12/2026,Purchase,-25.60\nbad date,Payment,10.00\n") is None


def test_pdf_explicit_direction():
    result = parse_pdf_locally("Statement\nDate Description Amount (CR/DR)\n01/12/2026 Purchase 12.50 DR\n02/12/2026 Refund 10.00 CR\nClosing balance 50.00")
    assert result is not None
    assert [x["amount"] for x in result["transactions"]] == [-12.5, 10.0]


def test_pdf_ambiguous_rows_are_not_silently_dropped():
    assert parse_pdf_locally("Date Description Signed Amount\n01/12/2026 Purchase -12.50\n02/12/2026 Other 10.00\nClosing balance 50.00") is None


def test_google_password_permission_requires_recent_verified_google_identity():
    user = cast(User, SimpleNamespace(google_sub="google-id", email_verified=True))
    now = int(time.time())
    assert auth._fresh_google_auth({"google_auth_at": now}, user)
    assert not auth._fresh_google_auth({}, user)
    assert not auth._fresh_google_auth({"google_auth_at": now - 601}, user)
    assert not auth._fresh_google_auth({"google_auth_at": now + 60}, user)
    unverified = cast(User, SimpleNamespace(google_sub="google-id", email_verified=False))
    assert not auth._fresh_google_auth({"google_auth_at": now}, unverified)


def test_google_sign_in_token_claim_not_present_in_normal_or_refresh_tokens():
    secret = auth._require_jwt_secret()
    verified = jwt.decode(auth.create_access_token("test_user", "example@example.test", google_verified=True), secret, algorithms=[auth.JWT_ALGORITHM])
    normal = jwt.decode(auth.create_access_token("test_user", "example@example.test"), secret, algorithms=[auth.JWT_ALGORITHM])
    refresh = jwt.decode(auth.create_refresh_token("test_user"), secret, algorithms=[auth.JWT_ALGORITHM])
    assert "google_auth_at" in verified
    assert "google_auth_at" not in normal
    assert "google_auth_at" not in refresh


def test_statement_timeout_switches_models(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("STATEMENT_AI_MODEL", "test/model:free")
    valid = ('{"currency":"GBP","transactions":[{"date":"2026-12-01","description":"Synthetic purchase","amount":-12.5}]}', "openrouter", "fallback", 1, 1, 0.0)
    with patch.object(llm, "call_llm", new_callable=AsyncMock, side_effect=[TimeoutError(), valid]) as provider:
        result = asyncio.run(_ai_parse_statement("synthetic statement"))
    assert result["transactions"][0]["amount"] == -12.5
    assert provider.await_args_list[0].kwargs["model"] == "test/model:free"
    assert provider.await_args_list[1].kwargs["model"] == "openrouter/free"


@pytest.mark.parametrize("bad", [b"Date,Description,Amount\n01/12/2026,Purchase,NaN\n", b"Date,Description,Amount\n01/12/2026,Purchase,\n"])
def test_csv_rejects_missing_or_nonfinite_amount(bad):
    assert parse_csv_locally(bad) is None
