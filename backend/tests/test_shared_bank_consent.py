"""Regression tests for rotating a shared TrueLayer consent."""
import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

from db import BankConnection
from truelayer import _decrypt, _encrypt, _get_valid_token


def _connection(name, refresh):
    return BankConnection(
        user_id="test_shared_consent",
        connection_id=name,
        provider="truelayer",
        access_token=_encrypt("expired-access"),
        refresh_token=_encrypt(refresh),
        expires_at=datetime.now(timezone.utc) - timedelta(hours=1),
    )


def test_shared_consent_is_rotated_once_without_touching_other_consents():
    first = _connection("first", "old-refresh")
    second = _connection("second", "old-refresh")
    unrelated = _connection("third", "separate-refresh")
    result = MagicMock()
    result.scalars.return_value.all.return_value = [first, second, unrelated]
    session = MagicMock()
    session.execute = AsyncMock(return_value=result)
    session.commit = AsyncMock()
    with patch("truelayer._refresh_access_token", new_callable=AsyncMock) as refresh:
        refresh.return_value = {"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 3600}

        async def run():
            assert await _get_valid_token(session, first) == "new-access"
            assert await _get_valid_token(session, second) == "new-access"

        asyncio.run(run())
        refresh.assert_awaited_once_with("old-refresh", session)
    assert _decrypt(first.refresh_token or "") == "new-refresh"
    assert _decrypt(second.refresh_token or "") == "new-refresh"
    assert _decrypt(unrelated.refresh_token or "") == "separate-refresh"
    session.commit.assert_awaited_once()


def test_rejected_access_token_forces_refresh_even_before_expiry():
    conn = _connection("rejected", "old-refresh")
    conn.expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
    result = MagicMock()
    result.scalars.return_value.all.return_value = [conn]
    session = MagicMock()
    session.execute = AsyncMock(return_value=result)
    session.commit = AsyncMock()
    with patch("truelayer._refresh_access_token", new_callable=AsyncMock) as refresh:
        refresh.return_value = {"access_token": "replacement", "expires_in": 3600}
        assert asyncio.run(_get_valid_token(session, conn, rejected_token="expired-access")) == "replacement"
        refresh.assert_awaited_once()
