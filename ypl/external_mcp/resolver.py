"""Inject external MCPs into a session's ``.mcp.json``.

Called from :mod:`ypl.agent_harness_service.executors.mcp_config` once the
baseline servers have been resolved.  We pull the list of MCP slugs the
agent declared in its config, intersect with what the user is allowed to
attach (RBAC roles ∩ ``mcp_server_roles``) and the agent's allowlist
(``mcp_server_agents``), resolve each grant to a bearer token, and emit
one ``mcpServers`` entry per server.

When a user is missing a grant, or a refresh fails, we don't fail the
turn — we just omit that server and append a one-line ``unavailable_mcps``
field to the resolver result so the harness can warn the agent via the
SYSTEM channel.

Servers a user added for themselves (``McpServer.owner_user_id``) are
attached to every session that user drives, on top of the agent's list;
an unconnected one is skipped silently rather than reported unavailable.
"""

from __future__ import annotations
import uuid
from typing import Any

import sqlalchemy as sa
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ypl.backend.db import get_isolated_async_session
from ypl.db.external_mcp import (
    McpAuthType,
    McpServer,
    McpServerAgent,
    McpServerRoleAccess,
    McpServerSecrets,
    McpTransport,
)
from ypl.db.rbac import UserRoleAssociation
from ypl.external_mcp import crypto
from ypl.external_mcp import grants as grants_svc
from ypl.structured_logger import get_logger

logger = get_logger()


async def _user_role_ids(session: AsyncSession, user_id: str) -> set[uuid.UUID]:
    rows = (await session.exec(select(UserRoleAssociation.role_id).where(UserRoleAssociation.user_id == user_id))).all()
    return set(rows)


async def _allowed_servers_for(
    session: AsyncSession,
    *,
    user_id: str,
    agent_id: uuid.UUID | None,
    requested_slugs: list[str],
) -> list[McpServer]:
    """Return the McpServer rows the agent+user pair may attach, in the
    order of ``requested_slugs``."""
    if not requested_slugs:
        return []

    user_roles = await _user_role_ids(session, user_id)
    servers = (
        await session.exec(
            select(McpServer).where(
                sa.and_(McpServer.slug.in_(requested_slugs), McpServer.enabled.is_(True))  # type: ignore[attr-defined]
            )
        )
    ).all()

    allowed: list[McpServer] = []
    for srv in servers:
        # Another user's private server is never theirs to attach.
        if srv.owner_user_id is not None and srv.owner_user_id != user_id:
            continue
        # Role gate: user's roles must intersect the server's allowed roles.
        role_rows = (
            await session.exec(
                select(McpServerRoleAccess.role_id).where(McpServerRoleAccess.mcp_server_id == srv.mcp_server_id)
            )
        ).all()
        allowed_roles = set(role_rows)
        if allowed_roles and not (user_roles & allowed_roles):
            logger.info("MCP role-gated for user", slug=srv.slug, user_id=user_id)
            continue
        # Agent gate (optional).  Empty list = available to every agent.
        agent_rows = (
            await session.exec(select(McpServerAgent.agent_id).where(McpServerAgent.mcp_server_id == srv.mcp_server_id))
        ).all()
        allowed_agents = set(agent_rows)
        if allowed_agents and (agent_id is None or agent_id not in allowed_agents):
            logger.info("MCP agent-gated", slug=srv.slug, agent_id=str(agent_id))
            continue
        allowed.append(srv)

    # Preserve agent-config order
    by_slug = {s.slug: s for s in allowed}
    return [by_slug[s] for s in requested_slugs if s in by_slug]


async def _owned_servers(session: AsyncSession, *, user_id: str, exclude: set[str]) -> list[McpServer]:
    """The user's own enabled servers, minus ones the agent already asked for."""
    rows = (
        await session.exec(
            select(McpServer)
            .where(McpServer.owner_user_id == user_id)
            .where(McpServer.enabled.is_(True))  # type: ignore[attr-defined]
            .order_by(McpServer.slug)
        )
    ).all()
    return [s for s in rows if s.slug not in exclude]


def _auth_headers(srv: McpServer, credential: str) -> dict[str, str]:
    """Render the credential as the HTTP header(s) the provider expects.

    Default is RFC 6750: ``Authorization: Bearer <token>``.  When the server
    row names a custom ``auth_header``, the credential is sent verbatim on
    that header instead — the ``Bearer`` prefix is a property of the
    ``Authorization`` header, not of tokens in general, and providers using a
    bespoke header (arti's ``X-Arti-Service-Secret``, a plain ``X-API-Key``)
    compare the raw value.
    """
    header = (srv.auth_header or "").strip()
    if not header or header.lower() == "authorization":
        return {"Authorization": f"Bearer {credential}"}
    return {header: credential}


def _transport_type(srv: McpServer) -> str:
    """Map our enum onto the string Claude Code / Codex expect in ``.mcp.json``."""
    if srv.transport == McpTransport.SSE:
        return "sse"
    return "http"


async def _m2m_fallback_headers(session: AsyncSession, srv: McpServer) -> dict[str, str] | None:
    """Shared-secret fallback for a server that also carries an M2M token.

    Lets one OAUTH_OBO server double as an M2M endpoint: interactive users who
    connected get per-user attribution, while sessions with no grant (scheduled
    / unattended agents) still reach the server via the admin-configured shared
    secret.  Returns ``None`` when no usable shared token is stored.
    """
    secrets = await session.get(McpServerSecrets, srv.mcp_server_id)
    if not secrets or not secrets.m2m_shared_token_enc:
        return None
    token = crypto.decrypt(secrets.m2m_shared_token_enc)
    if not token:
        return None
    return _auth_headers(srv, token)


async def _resolve_headers(
    session: AsyncSession,
    *,
    srv: McpServer,
    user_id: str,
    agent_session_id: uuid.UUID | None,
) -> tuple[dict[str, str] | None, str | None]:
    """Resolve the HTTP auth header(s) for ``srv``, or ``(None, reason)``.

    OAUTH_OBO prefers the connecting user's grant (``Authorization: Bearer``,
    the OAuth standard — never a custom header, even if one is set for the M2M
    fallback below).  When there is no grant we fall back to the server's shared
    M2M token if one is configured, so a single ``arti`` entry serves both
    attributed interactive sessions and unattended agents.  Other auth types
    keep their existing behavior.
    """
    if srv.auth_type == McpAuthType.OAUTH_OBO:
        bearer = await grants_svc.resolve_bearer(
            session, user_id=user_id, server=srv, agent_session_id=agent_session_id
        )
        if bearer:
            return {"Authorization": f"Bearer {bearer}"}, None
        fallback = await _m2m_fallback_headers(session, srv)
        if fallback is not None:
            return fallback, None
        return None, "no active grant — connect at /my_mcps"

    bearer = await grants_svc.resolve_bearer(session, user_id=user_id, server=srv, agent_session_id=agent_session_id)
    if bearer is None:
        return None, "no active grant — connect at /my_mcps"
    if bearer == "":  # NONE auth
        return {}, None
    return _auth_headers(srv, bearer), None


async def build_external_mcp_entries(
    *,
    user_id: str,
    agent_id: uuid.UUID | None,
    requested_slugs: list[str],
    agent_session_id: uuid.UUID | None = None,
    include_owned: bool = True,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Return ``(servers_dict, unavailable)``.

    ``servers_dict`` maps slug → MCP-json entry (ready to merge into the
    ``mcpServers`` block).  ``unavailable`` lists ``{slug, reason}`` items
    the caller can surface to the agent ("you asked for gmail but the user
    hasn't connected it yet — point them at https://lit.<apex>/my_mcps").

    ``include_owned`` adds the user's own servers (see module docstring); the
    caller turns it off in sessions someone else started, so one user's
    personal tokens never land in a workspace another user drives.
    """
    servers_out: dict[str, Any] = {}
    unavailable: list[dict[str, str]] = []

    # Called via ``asyncio.run`` in a runner worker thread: pooled connections belong to
    # another loop, so use a connection opened on this one.
    async with get_isolated_async_session() as session:
        servers = await _allowed_servers_for(
            session, user_id=user_id, agent_id=agent_id, requested_slugs=requested_slugs
        )
        allowed_slugs = {s.slug for s in servers}
        unavailable.extend(
            {"slug": slug, "reason": "not allowed or disabled"} for slug in requested_slugs if slug not in allowed_slugs
        )
        owned = await _owned_servers(session, user_id=user_id, exclude=set(requested_slugs)) if include_owned else []
        owned_ids = {s.mcp_server_id for s in owned}

        for srv in [*servers, *owned]:
            if not srv.allow_token_to_agent and srv.auth_type != McpAuthType.NONE:
                # Phase-2 will introduce a sidecar proxy; until then this is
                # a hard refusal so we don't leak a sensitive token.
                unavailable.append({"slug": srv.slug, "reason": "token-to-agent disabled (proxy not yet supported)"})
                continue

            headers, reason = await _resolve_headers(
                session, srv=srv, user_id=user_id, agent_session_id=agent_session_id
            )
            if headers is None:
                if srv.mcp_server_id in owned_ids:
                    continue  # the user added it but hasn't connected it yet
                unavailable.append({"slug": srv.slug, "reason": reason or "unavailable"})
                continue

            entry: dict[str, Any] = {
                "type": _transport_type(srv),
                "url": srv.url,
            }
            if headers:  # NONE auth returns {}
                entry["headers"] = headers
            servers_out[srv.slug] = entry

        await session.commit()

    if unavailable:
        logger.info(
            "External MCPs unavailable for session",
            user_id=user_id,
            unavailable=unavailable,
        )
    return servers_out, unavailable
