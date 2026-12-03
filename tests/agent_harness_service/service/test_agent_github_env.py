"""Tests for agent_github_env — the per-turn GH_TOKEN handed to agent CLIs."""

from unittest.mock import AsyncMock, patch

from ypl.agent_harness_service.service import agent_github_env as mod

_SESSION = "00000000-0000-0000-0000-000000000001"


async def test_off_by_default_returns_nothing() -> None:
    lookup = AsyncMock(return_value="ghu_x")
    with (
        patch.object(mod, "AHS_AGENT_GITHUB_TOKEN", False),
        patch.object(mod, "_get_valid_github_token", lookup),
    ):
        assert await mod.agent_github_env(_SESSION) == {}
    lookup.assert_not_called()


async def test_on_returns_session_requesters_token() -> None:
    with (
        patch.object(mod, "AHS_AGENT_GITHUB_TOKEN", True),
        patch.object(mod, "_get_valid_github_token", AsyncMock(return_value="ghu_x")),
    ):
        assert await mod.agent_github_env(_SESSION) == {"GH_TOKEN": "ghu_x"}


async def test_user_id_looks_up_that_user() -> None:
    by_user = AsyncMock(return_value="ghu_u")
    with (
        patch.object(mod, "AHS_AGENT_GITHUB_TOKEN", True),
        patch.object(mod, "_get_valid_github_token_for_user", by_user),
    ):
        assert await mod.agent_github_env(_SESSION, "user-1") == {"GH_TOKEN": "ghu_u"}
    by_user.assert_awaited_once_with("user-1", _SESSION)


async def test_no_token_returns_nothing() -> None:
    with (
        patch.object(mod, "AHS_AGENT_GITHUB_TOKEN", True),
        patch.object(mod, "_get_valid_github_token", AsyncMock(return_value=None)),
    ):
        assert await mod.agent_github_env(_SESSION) == {}


async def test_lookup_failure_never_blocks_the_turn() -> None:
    with (
        patch.object(mod, "AHS_AGENT_GITHUB_TOKEN", True),
        patch.object(mod, "_get_valid_github_token", AsyncMock(side_effect=RuntimeError("redis down"))),
    ):
        assert await mod.agent_github_env(_SESSION) == {}
