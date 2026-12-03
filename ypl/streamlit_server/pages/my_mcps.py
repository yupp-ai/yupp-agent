"""My MCPs — add, connect and revoke external MCP servers for the logged-in user."""

from __future__ import annotations
import html
import json
import os
import uuid
from datetime import UTC, datetime
from urllib.parse import urlencode

import streamlit as st
import streamlit.components.v1 as components
from sqlmodel import col, select
from ypl.backend.db import get_async_session, get_async_session_read_replica
from ypl.backend.utils.streamlit_utils import run_coroutine_in_lit_worker
from ypl.db.external_mcp import (
    McpAuthType,
    McpServer,
    McpServerRoleAccess,
    McpUserGrant,
)
from ypl.db.rbac import UserRoleAssociation
from ypl.db.users import User
from ypl.external_mcp import discovery, user_servers
from ypl.external_mcp import grants as grants_svc
from ypl.streamlit_server.auth import require_auth
from ypl.streamlit_server.permissions import get_current_user_email
from ypl.structured_logger import get_logger

st.set_page_config(page_title="My MCPs", page_icon="🔌", layout="wide")
require_auth()

logger = get_logger()
st.title("🔌 My MCPs")
st.caption(
    "Connect MCP servers (Gmail, Drive, Slack, Notion, Linear, …) to your account. "
    "Once connected, your agents can use their tools on your behalf."
)


# ----------------------- DB lookups -----------------------


async def _current_user_id(email: str) -> str | None:
    async with get_async_session_read_replica() as session:
        return (await session.exec(select(User.user_id).where(User.email == email))).first()


async def _visible_servers(user_id: str) -> list[dict]:
    """Servers this user may connect: shared ones their roles allow, plus their own."""
    async with get_async_session_read_replica() as session:
        user_roles = set(
            (
                await session.exec(select(UserRoleAssociation.role_id).where(UserRoleAssociation.user_id == user_id))
            ).all()
        )
        servers = (
            await session.exec(
                select(McpServer).where(McpServer.enabled.is_(True)).order_by(col(McpServer.display_name))  # type: ignore[attr-defined]
            )
        ).all()

        out: list[dict] = []
        for srv in servers:
            if srv.owner_user_id is not None:
                if srv.owner_user_id != user_id:
                    continue  # someone else's private server
            else:
                srv_roles = set(
                    (
                        await session.exec(
                            select(McpServerRoleAccess.role_id).where(
                                McpServerRoleAccess.mcp_server_id == srv.mcp_server_id
                            )
                        )
                    ).all()
                )
                # No role restriction → visible to everyone.  Otherwise need intersection.
                if srv_roles and not (user_roles & srv_roles):
                    continue
            grant = (
                await session.exec(
                    select(McpUserGrant)
                    .where(col(McpUserGrant.user_id) == user_id)
                    .where(col(McpUserGrant.mcp_server_id) == srv.mcp_server_id)
                    .where(col(McpUserGrant.revoked_at).is_(None))
                )
            ).first()
            out.append({"server": srv, "grant": grant})
        # The user's own servers first, newest additions easy to find.
        out.sort(key=lambda e: (e["server"].owner_user_id is None, e["server"].display_name.lower()))
        return out


async def _revoke(user_id: str, mcp_server_id: uuid.UUID) -> None:
    async with get_async_session() as session:
        await grants_svc.revoke_grant(session, user_id=user_id, mcp_server_id=mcp_server_id)
        await session.commit()


async def _set_m2m(user_id: str, mcp_server_id: uuid.UUID, api_key: str) -> None:
    async with get_async_session() as session:
        await grants_svc.upsert_m2m_grant(session, user_id=user_id, mcp_server_id=mcp_server_id, api_key=api_key)
        await session.commit()


async def _remove_own(user_id: str, mcp_server_id: uuid.UUID) -> bool:
    async with get_async_session() as session:
        ok = await user_servers.delete_user_server(session, user_id=user_id, mcp_server_id=mcp_server_id)
        await session.commit()
        return ok


async def _existing_url(user_id: str, url: str) -> str | None:
    """Display name of a server already listed for this user at ``url``."""
    async with get_async_session_read_replica() as session:
        own = await user_servers.find_owned_by_url(session, user_id=user_id, url=url)
        if own is not None:
            return own.display_name
        shared = (
            await session.exec(
                select(McpServer).where(col(McpServer.url) == url).where(col(McpServer.owner_user_id).is_(None))
            )
        ).first()
        return shared.display_name if shared else None


async def _add_server(
    user_id: str,
    disc: discovery.Discovery,
    name: str,
    registration: discovery.Registration | None,
    api_key: str | None = None,
    api_key_header: str | None = None,
) -> str:
    """Create the user's server (and, for an API key, its grant).  Returns the slug."""
    async with get_async_session() as session:
        srv = await user_servers.create_user_server(
            session,
            user_id=user_id,
            disc=disc,
            display_name=name,
            registration=registration,
            use_api_key=api_key is not None,
            api_key_header=api_key_header,
        )
        if api_key is not None:
            await grants_svc.upsert_m2m_grant(
                session, user_id=user_id, mcp_server_id=srv.mcp_server_id, api_key=api_key
            )
        await session.commit()
        return srv.slug


async def _discover_and_register(
    url: str, redirect_uri: str
) -> tuple[discovery.Discovery, discovery.Registration | None]:
    """Discover; for an OAuth server also register a client.  Registration
    failures surface as DiscoveryError with the discovery attached."""
    disc = await discovery.discover(url)
    if not disc.auth_required:
        return disc, None
    try:
        return disc, await discovery.register_client(disc, redirect_uri=redirect_uri)
    except discovery.DiscoveryError as e:
        raise _NeedsManualClient(disc, str(e)) from e


class _NeedsManualClient(Exception):
    def __init__(self, disc: discovery.Discovery, reason: str) -> None:
        super().__init__(reason)
        self.disc = disc
        self.reason = reason


# ----------------------- URLs -----------------------

# AHS public URL — where the OAuth start/callback endpoints live.  Default to
# the variable the installer writes (GATEWAY_BASE_URL); fall back to localhost
# for dev runs.  Must match ``ypl.external_mcp.routes._redirect_uri``.
_AHS_BASE = os.environ.get("GATEWAY_BASE_URL", "").rstrip("/") or "http://localhost:8090"
_REDIRECT_URI = f"{_AHS_BASE}/mcp_oauth/callback"

# Where the browser should come back to after the OAuth callback finishes.
try:
    _lit_base = (st.context.headers.get("origin") or "").rstrip("/")
except Exception:
    _lit_base = ""
if not _lit_base:
    _lit_base = os.environ.get("AHS_LIT_BASE_URL", "").rstrip("/")
_return_to = f"{_lit_base}/my_mcps" if _lit_base else ""


def _connect_url(slug: str, user_id: str) -> str:
    params = {"server": slug, "user_id": user_id, "popup": "1"}
    if _return_to:
        params["return_to"] = _return_to
    return f"{_AHS_BASE}/mcp_oauth/start?{urlencode(params)}"


def _oauth_popup_button(label: str, url: str, key: str) -> None:
    """A button that opens the provider's sign-in in a popup window.

    When the flow ends the callback page closes itself and messages us; the
    provider's Cross-Origin-Opener-Policy can cut that link, so the page also
    reloads the next time this tab regains focus.  If the browser blocks the
    popup, the sign-in opens in a new tab instead.
    """
    components.html(
        f"""
<style>
  body {{ margin: 0; font-family: "Source Sans Pro", sans-serif; }}
  button {{ background: #ff4b4b; color: #fff; border: 1px solid #ff4b4b; border-radius: 8px;
           padding: 6px 16px; font-size: 15px; cursor: pointer; line-height: 1.6; }}
  button:hover {{ background: #ff2b2b; }}
  button:focus-visible {{ outline: 2px solid #1f2328; outline-offset: 2px; }}
</style>
<button id="go" type="button">{html.escape(label)}</button>
<script>
(function () {{
  const url = {json.dumps(url)};
  const top = window.top;
  let armed = false;
  // The component iframe is sandboxed without allow-top-navigation, so a
  // reload started from here is blocked. It is same-origin, though: run the
  // reload as a script of the top document itself.
  function reload() {{
    try {{
      const s = top.document.createElement("script");
      s.textContent = "window.location.reload()";
      top.document.head.appendChild(s);
    }} catch (e) {{}}
  }}
  window.addEventListener("message", function (e) {{
    if (e.data && e.data.type === "mcp_oauth_done") reload();
  }});
  document.getElementById("go").addEventListener("click", function () {{
    const w = 520, h = 700;
    const left = (top.screenX || 0) + Math.max(0, ((top.outerWidth || w) - w) / 2);
    const y = (top.screenY || 0) + Math.max(0, ((top.outerHeight || h) - h) / 2);
    const features = "popup=yes,width=" + w + ",height=" + h + ",left=" + left + ",top=" + y;
    const pop = window.open(url, "mcp_oauth_{key}", features);
    if (!pop) {{ window.open(url, "_blank"); }}
    if (!armed) {{
      armed = true;
      // Arm after the popup has taken focus, so its own opening doesn't count.
      setTimeout(function () {{ top.addEventListener("focus", reload, {{ once: true }}); }}, 800);
    }}
  }});
}})();
</script>
""",
        height=44,
    )


# ----------------------- Who am I -----------------------


email = get_current_user_email()
if not email:
    st.error("Could not resolve your Google identity. Sign in again from the home page.")
    st.stop()

user_id = run_coroutine_in_lit_worker(_current_user_id(email), timeout=10)
if not user_id:
    st.warning(f"No user record for {email}. Ask an admin to create one on **Users → Add User**.")
    st.stop()


# ----------------------- Add an MCP -----------------------

_PENDING_KEY = "my_mcps_pending_manual"  # discovery awaiting a hand-entered OAuth client
_ADDED_KEY = "my_mcps_just_added"

with st.expander("➕ Add an MCP", expanded=bool(st.session_state.get(_PENDING_KEY))):
    st.caption(
        "Paste the server's URL. We find out how it signs in; most servers (Notion, Linear, Sentry, "
        "Hugging Face, …) then ask you to approve access in a popup. Only you see the servers you add."
    )
    sign_in = st.radio(
        "Sign-in",
        ["Automatic (OAuth or none)", "API key"],
        horizontal=True,
        key="my_mcps_sign_in",
        label_visibility="collapsed",
    )
    with st.form("add_mcp", clear_on_submit=False):
        url_in = st.text_input("Server URL", placeholder="https://mcp.example.com/mcp")
        name_in = st.text_input("Name (optional)", placeholder="Taken from the URL if empty")
        key_in = header_in = ""
        if sign_in == "API key":
            key_in = st.text_input("API key / bearer token", type="password")
            header_in = st.text_input(
                "Header (optional)", placeholder="Authorization: Bearer <key> if empty, e.g. X-API-Key"
            )
        submitted = st.form_submit_button("Add", type="primary")

    if submitted:
        st.session_state.pop(_PENDING_KEY, None)
        try:
            url_norm = discovery.normalize_url(url_in)
            dup = run_coroutine_in_lit_worker(_existing_url(user_id, url_norm), timeout=10)
            if dup:
                st.info(f"**{dup}** is already on this page.")
            elif sign_in == "API key":
                if not key_in.strip():
                    st.error("Enter the API key.")
                else:
                    disc = discovery.Discovery(
                        url=url_norm, transport=discovery.guess_transport(url_norm), auth_required=True
                    )
                    slug = run_coroutine_in_lit_worker(
                        _add_server(user_id, disc, name_in, None, key_in.strip(), header_in.strip() or None),
                        timeout=15,
                    )
                    st.session_state[_ADDED_KEY] = slug
                    st.rerun()
            else:
                with st.spinner("Looking up how this server signs in…"):
                    disc, reg = run_coroutine_in_lit_worker(_discover_and_register(url_norm, _REDIRECT_URI), timeout=45)
                slug = run_coroutine_in_lit_worker(_add_server(user_id, disc, name_in, reg), timeout=15)
                st.session_state[_ADDED_KEY] = slug
                st.rerun()
        except _NeedsManualClient as e:
            st.session_state[_PENDING_KEY] = {"disc": e.disc, "name": name_in, "reason": e.reason}
            st.rerun()
        except discovery.DiscoveryError as e:
            st.error(str(e))
        except Exception as e:  # network oddities, DB errors: show, don't crash the page
            logger.warning("Add MCP failed", user_id=user_id, url=url_in, error=str(e))
            st.error(f"Could not add this server: {type(e).__name__}: {e}")

    pending = st.session_state.get(_PENDING_KEY)
    if pending:
        disc_p: discovery.Discovery = pending["disc"]
        st.warning(f"{pending['reason']}")
        st.markdown(
            f"Create an OAuth app with the provider of **{disc_p.url}** and set its redirect URL to "
            f"`{_REDIRECT_URI}`. Then enter its client ID (and secret, if it has one)."
        )
        with st.form("add_mcp_manual"):
            cid = st.text_input("Client ID")
            csec = st.text_input("Client secret (optional)", type="password")
            go = st.form_submit_button("Add", type="primary")
            cancel = st.form_submit_button("Cancel")
        if cancel:
            st.session_state.pop(_PENDING_KEY, None)
            st.rerun()
        if go:
            if not cid.strip():
                st.error("Enter the client ID.")
            else:
                reg = discovery.Registration(
                    client_id=cid.strip(),
                    client_secret=csec.strip(),
                    token_endpoint_auth_method="client_secret_post" if csec.strip() else "none",
                )
                try:
                    slug = run_coroutine_in_lit_worker(_add_server(user_id, disc_p, pending["name"], reg), timeout=15)
                except Exception as e:
                    logger.warning("Add MCP (manual client) failed", user_id=user_id, error=str(e))
                    st.error(f"Could not add this server: {type(e).__name__}: {e}")
                else:
                    st.session_state.pop(_PENDING_KEY, None)
                    st.session_state[_ADDED_KEY] = slug
                    st.rerun()


# ----------------------- Server list -----------------------

servers = run_coroutine_in_lit_worker(_visible_servers(user_id), timeout=15) or []
if not servers:
    st.info("No MCP servers yet. Add one above, or ask an admin to share one with your role.")
    st.stop()


def _grant_status_badge(grant: McpUserGrant | None) -> tuple[str, str]:
    """Return (icon, text) describing the grant state."""
    if grant is None:
        return "⚪", "Not connected"
    if grant.last_refresh_error:
        return "⚠️", f"Refresh failed: {grant.last_refresh_error[:80]}"
    if grant.expires_at is not None:
        remaining = grant.expires_at - datetime.now(UTC)
        mins = int(remaining.total_seconds() // 60)
        if mins < 0:
            return "🟡", "Token expired (will auto-refresh on next use)"
        if mins < 60:
            return "🟢", f"Connected · expires in {mins}m"
        hours = mins // 60
        return "🟢", f"Connected · expires in {hours}h"
    return "🟢", "Connected"


just_added = st.session_state.get(_ADDED_KEY)

for entry in servers:
    srv: McpServer = entry["server"]
    grant: McpUserGrant | None = entry["grant"]
    icon, status = _grant_status_badge(grant)
    own = srv.owner_user_id == user_id
    if srv.auth_type == McpAuthType.NONE:
        icon, status = "🟢", "Connected (no sign-in needed)"

    with st.container(border=True):
        c1, c2 = st.columns([3, 2])
        with c1:
            st.markdown(f"### {icon} {srv.display_name}")
            st.caption(f"`{srv.slug}` · {srv.auth_type.value} · {srv.url}" + (" · added by you" if own else ""))
            if srv.description:
                st.write(srv.description)
            st.write(f"**Status:** {status}")
            if grant and grant.scopes:
                st.caption("Scopes: " + ", ".join(grant.scopes))
            if srv.slug == just_added and grant is None and srv.auth_type == McpAuthType.OAUTH_OBO:
                st.success("Added. Click **Connect** to sign in and approve access.")

        with c2:
            if srv.auth_type == McpAuthType.OAUTH_OBO:
                _oauth_popup_button("Reconnect" if grant else "Connect", _connect_url(srv.slug, user_id), srv.slug)
                if grant and st.button("Revoke", key=f"revoke_{srv.slug}"):
                    run_coroutine_in_lit_worker(_revoke(user_id, srv.mcp_server_id), timeout=10)
                    st.success(f"Revoked {srv.slug}.")
                    st.rerun()

            elif srv.auth_type == McpAuthType.M2M_PER_USER:
                with st.form(f"m2m_{srv.slug}"):
                    key = st.text_input("API key / bearer token", type="password")
                    save = st.form_submit_button("Save")
                    if save and key.strip():
                        run_coroutine_in_lit_worker(
                            _set_m2m(user_id, srv.mcp_server_id, key.strip()),
                            timeout=10,
                        )
                        st.success(f"Saved key for {srv.slug}.")
                        st.rerun()
                if grant and st.button("Revoke", key=f"revoke_m2m_{srv.slug}"):
                    run_coroutine_in_lit_worker(_revoke(user_id, srv.mcp_server_id), timeout=10)
                    st.success(f"Revoked {srv.slug}.")
                    st.rerun()

            elif srv.auth_type == McpAuthType.M2M_SHARED:
                st.info(
                    "This server uses a shared admin-managed key — no per-user setup needed. "
                    "It will appear in your agents automatically if your role has access."
                )
            elif own:
                st.info("Open server (no sign-in). Your agents get it automatically.")
            else:
                st.info("Open server (no auth).  Available to agents your role allows.")

            if own and st.button("Remove", key=f"remove_{srv.slug}"):
                run_coroutine_in_lit_worker(_remove_own(user_id, srv.mcp_server_id), timeout=10)
                st.session_state.pop(_ADDED_KEY, None)
                st.rerun()
