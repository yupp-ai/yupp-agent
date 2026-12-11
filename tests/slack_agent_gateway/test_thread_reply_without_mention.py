"""Tests for handle_thread_message (thread replies without an @mention)."""

from __future__ import annotations
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from ypl.slack_agent_gateway.events import handle_event_callback, handle_thread_message
from ypl.slack_agent_gateway.types import AgentAppConfig, AgentSession, SessionStatus

THREAD_TS = "1234567890.000"


def _config(enabled: bool = True) -> AgentAppConfig:
    return AgentAppConfig(
        app_id="A001",
        agent_name="test-agent",
        slack_name="testbot",
        bot_token="xoxb-test-token",
        signing_secret="test-secret",
        display_name="Test Bot",
        reply_in_thread_without_mention=enabled,
    )


def _session(status: SessionStatus = SessionStatus.ACTIVE) -> AgentSession:
    now = datetime.now(UTC)
    return AgentSession(
        session_id=f"C123:{THREAD_TS}:A001",
        channel_id="C123",
        thread_ts=THREAD_TS,
        creator_slack_user_id="U999",
        app_id="A001",
        agent_name="test-agent",
        status=status,
        created_at=now,
        last_activity_at=now,
        expires_at=now + timedelta(hours=8),
    )


def _event(**overrides: object) -> dict:
    event: dict = {
        "type": "message",
        "channel": "C123",
        "user": "U456",
        "ts": "1234567999.000",
        "thread_ts": THREAD_TS,
        "text": "and what about yesterday?",
    }
    event.update(overrides)
    return {k: v for k, v in event.items() if v is not None}


@pytest.mark.asyncio
async def test_forwards_reply_when_enabled_and_session_active() -> None:
    with (
        patch("ypl.slack_agent_gateway.events.get_session", new_callable=AsyncMock, return_value=_session()) as gs,
        patch(
            "ypl.slack_agent_gateway.events.handle_app_mention",
            new_callable=AsyncMock,
            return_value={"status": "session_updated"},
        ) as ham,
    ):
        result = await handle_thread_message(_event(), _config())

    assert result == {"status": "session_updated"}
    gs.assert_awaited_once_with(f"C123:{THREAD_TS}:A001")
    ham.assert_awaited_once()


@pytest.mark.asyncio
async def test_file_share_subtype_is_forwarded() -> None:
    with (
        patch("ypl.slack_agent_gateway.events.get_session", new_callable=AsyncMock, return_value=_session()),
        patch(
            "ypl.slack_agent_gateway.events.handle_app_mention",
            new_callable=AsyncMock,
            return_value={"status": "session_updated"},
        ) as ham,
    ):
        await handle_thread_message(_event(subtype="file_share"), _config())
    ham.assert_awaited_once()


@pytest.mark.parametrize(
    ("config", "event", "reason"),
    [
        (_config(enabled=False), _event(), "reply_in_thread_without_mention disabled"),
        (_config(), _event(subtype="message_changed"), "ignored subtype message_changed"),
        (_config(), _event(bot_id="B123"), "bot message"),
        (_config(), _event(thread_ts=None), "not a thread reply"),
        (_config(), _event(thread_ts="1234567999.000"), "not a thread reply"),
        (_config(), _event(text="<@UBOT> hi"), "message contains a mention"),
        (_config(), _event(text="cc <@U777|alice> can you check"), "message contains a mention"),
    ],
)
@pytest.mark.asyncio
async def test_skipped_without_session_lookup(config: AgentAppConfig, event: dict, reason: str) -> None:
    with (
        patch("ypl.slack_agent_gateway.events.get_session", new_callable=AsyncMock) as gs,
        patch("ypl.slack_agent_gateway.events.handle_app_mention", new_callable=AsyncMock) as ham,
    ):
        result = await handle_thread_message(event, config)

    assert result == {"status": "skipped", "reason": reason}
    gs.assert_not_awaited()
    ham.assert_not_awaited()


@pytest.mark.parametrize("session", [None, _session(SessionStatus.EXPIRED)])
@pytest.mark.asyncio
async def test_skipped_without_active_session(session: AgentSession | None) -> None:
    with (
        patch("ypl.slack_agent_gateway.events.get_session", new_callable=AsyncMock, return_value=session),
        patch("ypl.slack_agent_gateway.events.handle_app_mention", new_callable=AsyncMock) as ham,
    ):
        result = await handle_thread_message(_event(), _config())

    assert result == {"status": "skipped", "reason": "no active session for thread"}
    ham.assert_not_awaited()


@pytest.mark.asyncio
async def test_event_callback_routes_message_events() -> None:
    payload = {"event_id": "Ev1", "api_app_id": "A001", "event": _event()}
    with (
        patch("ypl.slack_agent_gateway.events.try_claim_event", new_callable=AsyncMock, return_value=True),
        patch(
            "ypl.slack_agent_gateway.events.get_agent_config_by_app_id",
            new_callable=AsyncMock,
            return_value=_config(),
        ),
        patch(
            "ypl.slack_agent_gateway.events.handle_thread_message",
            new_callable=AsyncMock,
            return_value={"status": "skipped", "reason": "x"},
        ) as htm,
    ):
        response = await handle_event_callback(payload)

    assert response.status_code == 200
    htm.assert_awaited_once()


# --- @mention written with the app's bot id (<@B...>) -----------------------

BOT_ID = "B0BOT"
BOT_USER_ID = "U0BOTUSER"


@pytest.fixture
def bot_identity() -> Iterator[AsyncMock]:
    from ypl.slack_agent_gateway import events

    events._bot_identity_cache.clear()
    with patch(
        "ypl.slack_agent_gateway.events._get_bot_identity",
        new_callable=AsyncMock,
        return_value=(BOT_ID, BOT_USER_ID),
    ) as gbi:
        yield gbi
    events._bot_identity_cache.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_top_level_bot_id_mention_is_forwarded(bot_identity: AsyncMock, enabled: bool) -> None:
    event = _event(thread_ts=None, text=f"<@{BOT_ID}> remind <@U0TIAN> about the schedule")
    with (
        patch("ypl.slack_agent_gateway.events.get_session", new_callable=AsyncMock) as gs,
        patch(
            "ypl.slack_agent_gateway.events.handle_app_mention",
            new_callable=AsyncMock,
            return_value={"status": "session_created"},
        ) as ham,
    ):
        result = await handle_thread_message(event, _config(enabled=enabled))

    assert result == {"status": "session_created"}
    ham.assert_awaited_once()
    gs.assert_not_awaited()


@pytest.mark.asyncio
async def test_bot_id_and_user_id_mention_not_forwarded_twice(bot_identity: AsyncMock) -> None:
    # Slack already sent app_mention for the <@U...> form.
    event = _event(thread_ts=None, text=f"<@{BOT_USER_ID}> <@{BOT_ID}> hi")
    with patch("ypl.slack_agent_gateway.events.handle_app_mention", new_callable=AsyncMock) as ham:
        result = await handle_thread_message(event, _config(enabled=False))

    assert result["status"] == "skipped"
    ham.assert_not_awaited()


@pytest.mark.asyncio
async def test_other_bots_id_mention_is_ignored(bot_identity: AsyncMock) -> None:
    event = _event(thread_ts=None, text="<@B0OTHER> hi")
    with patch("ypl.slack_agent_gateway.events.handle_app_mention", new_callable=AsyncMock) as ham:
        result = await handle_thread_message(event, _config(enabled=False))

    assert result["status"] == "skipped"
    ham.assert_not_awaited()


@pytest.mark.asyncio
async def test_bot_id_mention_from_a_bot_is_ignored(bot_identity: AsyncMock) -> None:
    event = _event(thread_ts=None, text=f"<@{BOT_ID}> hi", bot_id="B0SOMEBOT")
    with patch("ypl.slack_agent_gateway.events.handle_app_mention", new_callable=AsyncMock) as ham:
        result = await handle_thread_message(event, _config())

    assert result == {"status": "skipped", "reason": "bot message"}
    ham.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_bot_identity_caches_auth_test() -> None:
    from ypl.slack_agent_gateway import events

    events._bot_identity_cache.clear()
    client = AsyncMock()
    client.auth_test.return_value = {"ok": True, "bot_id": BOT_ID, "user_id": BOT_USER_ID}
    with patch("ypl.slack_agent_gateway.events.build_slack_client", return_value=client):
        assert await events._get_bot_identity(_config()) == (BOT_ID, BOT_USER_ID)
        assert await events._get_bot_identity(_config()) == (BOT_ID, BOT_USER_ID)
    client.auth_test.assert_awaited_once()
    events._bot_identity_cache.clear()
