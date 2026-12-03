"""``get_isolated_async_session`` gives each short-lived event loop its own unpooled engine.

Regression: the runner resolves a session's external MCPs with ``asyncio.run`` in a
worker thread.  Through the shared pooled engine that borrowed asyncpg connections
opened on another loop and failed with "attached to a different loop", so sessions
silently started without the user's MCPs (e.g. Exa added on Lit's My MCPs page).
"""

import asyncio
import threading
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.pool import NullPool
from ypl.backend import db
from ypl.external_mcp import resolver


def test_each_loop_gets_its_own_nullpool_engine_and_disposes_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(db.settings, "ENABLE_CLOUD_SQL_CONNECTOR", False)
    engines: list[MagicMock] = []

    def fake_create_async_engine(url: str, **kwargs: Any) -> MagicMock:
        assert kwargs["poolclass"] is NullPool
        eng = MagicMock()
        eng.dispose = AsyncMock()
        engines.append(eng)
        return eng

    session = MagicMock()
    session.close = AsyncMock()
    monkeypatch.setattr(db, "create_async_engine", fake_create_async_engine)
    monkeypatch.setattr(db, "async_sessionmaker", lambda *a, **k: lambda: session)

    async def use() -> None:
        async with db.get_isolated_async_session() as s:
            assert s is session

    for _ in range(2):  # the runner's shape: a fresh loop in a fresh thread, per session
        t = threading.Thread(target=asyncio.run, args=(use(),))
        t.start()
        t.join()

    assert len(engines) == 2
    for eng in engines:
        eng.dispose.assert_awaited_once()
    assert session.close.await_count == 2

    async def fail() -> None:
        async with db.get_isolated_async_session():
            raise ValueError("boom")

    with pytest.raises(ValueError):
        asyncio.run(fail())
    assert len(engines) == 3
    engines[-1].dispose.assert_awaited_once()
    assert session.close.await_count == 3


def test_resolver_does_not_use_the_shared_pool() -> None:
    assert resolver.get_isolated_async_session is db.get_isolated_async_session
    assert not hasattr(resolver, "get_async_session")
