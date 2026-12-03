"""MCP servers a user adds for themselves on Lit's My MCPs page.

Admin-registered servers are shared through roles; these are private:
``McpServer.owner_user_id`` names the one user who sees them, and the
resolver attaches them to that user's agent sessions once connected.
"""

from __future__ import annotations
import re
import uuid
from urllib.parse import urlparse

from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ypl.db.external_mcp import McpAuthType, McpServer, McpServerSecrets
from ypl.external_mcp import crypto
from ypl.external_mcp.discovery import Discovery, Registration, build_oauth_config

# Names already used for servers in an agent's ``.mcp.json``; a user server
# with one of these slugs would replace the platform's own entry.
RESERVED_SLUGS = frozenset({"harness", "platform", "playwright", "ahs", "mcp"})
_MAX_SLUG = 32
_HOST_NOISE = {"mcp", "www", "api", "app", "server", "remote"}


def slug_base(name: str, url: str) -> str:
    """A readable slug from the display name, else from the host name.

    ``https://mcp.notion.com/mcp`` → ``notion``; ``Linear`` → ``linear``.
    """
    text = name.strip()
    if not text:
        labels = [p for p in (urlparse(url).hostname or "").split(".") if p]
        # Drop the TLD, then generic labels like "mcp" / "api".
        core = [p for p in labels[:-1] if p not in _HOST_NOISE] or labels[:1]
        text = core[-1] if core else "mcp"
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:_MAX_SLUG].strip("-")
    return slug or "mcp"


async def unique_slug(session: AsyncSession, base: str) -> str:
    taken = set((await session.exec(select(McpServer.slug).where(col(McpServer.slug).startswith(base)))).all())
    taken |= RESERVED_SLUGS
    if base not in taken:
        return base
    n = 2
    while f"{base}-{n}" in taken:
        n += 1
    return f"{base}-{n}"


async def find_owned_by_url(session: AsyncSession, *, user_id: str, url: str) -> McpServer | None:
    stmt = select(McpServer).where(col(McpServer.owner_user_id) == user_id).where(col(McpServer.url) == url)
    return (await session.exec(stmt)).first()


async def create_user_server(
    session: AsyncSession,
    *,
    user_id: str,
    disc: Discovery,
    display_name: str,
    registration: Registration | None = None,
    api_key_header: str | None = None,
    use_api_key: bool = False,
) -> McpServer:
    """Insert a private server for ``user_id``.  Caller commits.

    - OAuth server: pass ``registration`` (dynamic or hand-entered client).
    - API-key server: ``use_api_key=True``; the key itself is the user's grant.
    - Open server: neither.
    """
    if use_api_key:
        auth_type = McpAuthType.M2M_PER_USER
    elif disc.auth_required:
        if registration is None:
            raise ValueError("OAuth server needs a client registration")
        auth_type = McpAuthType.OAUTH_OBO
    else:
        auth_type = McpAuthType.NONE

    name = display_name.strip() or slug_base("", disc.url).replace("-", " ").title()
    slug = await unique_slug(session, slug_base(display_name, disc.url))
    srv = McpServer(
        slug=slug,
        display_name=name,
        description=None,
        url=disc.url,
        transport=disc.transport,
        auth_type=auth_type,
        oauth_config=(
            build_oauth_config(
                disc,
                client_id=registration.client_id,
                token_endpoint_auth_method=registration.token_endpoint_auth_method,
            )
            if auth_type == McpAuthType.OAUTH_OBO and registration is not None
            else None
        ),
        auth_header=(api_key_header or None) if use_api_key else None,
        enabled=True,
        owner_user_id=user_id,
    )
    session.add(srv)
    await session.flush()
    if registration is not None and registration.client_secret and auth_type == McpAuthType.OAUTH_OBO:
        session.add(
            McpServerSecrets(
                mcp_server_id=srv.mcp_server_id,
                oauth_client_secret_enc=crypto.encrypt(registration.client_secret),
            )
        )
    return srv


async def delete_user_server(session: AsyncSession, *, user_id: str, mcp_server_id: uuid.UUID) -> bool:
    """Delete one of the user's own servers (grants and secrets cascade).

    Returns False when the server doesn't exist or belongs to someone else /
    is admin-registered.  Caller commits.
    """
    srv = await session.get(McpServer, mcp_server_id)
    if srv is None or srv.owner_user_id != user_id:
        return False
    await session.delete(srv)
    return True
