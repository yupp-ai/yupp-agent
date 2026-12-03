"""Per-turn GitHub credentials for the agent's own git and gh commands.

With ``AHS_AGENT_GITHUB_TOKEN`` on, every agent turn's CLI subprocess gets the
requesting user's GitHub token as ``GH_TOKEN``. ``gh`` reads it directly, and the
image's system git credential helper hands it to HTTPS git (fetch, pull, push).

The lookup refreshes an expiring token, so a value is at most one turn old.
Failures never block a turn: the agent simply runs without the token.
"""

from ypl.agent_harness_service.common.constants import AHS_AGENT_GITHUB_TOKEN
from ypl.agent_harness_service.tools.github_auth import (
    _get_valid_github_token,
    _get_valid_github_token_for_user,
)
from ypl.structured_logger import get_logger

logger = get_logger()


async def agent_github_env(session_id: str, user_id: str | None = None) -> dict[str, str]:
    """Return ``{"GH_TOKEN": <token>}`` for this turn's requester, or ``{}``.

    Pass ``user_id`` when the session's current user is not recorded yet (the
    pre-spawn that runs before a new session is committed).
    """
    if not AHS_AGENT_GITHUB_TOKEN:
        return {}
    try:
        if user_id:
            token = await _get_valid_github_token_for_user(user_id, session_id)
        else:
            token = await _get_valid_github_token(session_id)
    except Exception:
        logger.warning("GitHub token lookup for agent env failed; running without it", session_id=session_id)
        return {}
    if not token:
        return {}
    return {"GH_TOKEN": token}
