"""Add any remote MCP server by URL: discover its auth, register a client.

Implements the client side of the MCP authorization spec so a user can paste
just a URL on Lit's My MCPs page:

1. Probe the server with an ``initialize`` call.  A 2xx means it needs no
   auth; a 401 carries ``WWW-Authenticate: Bearer resource_metadata=...``.
2. Read the Protected Resource Metadata (RFC 9728) — from that header, or
   ``/.well-known/oauth-protected-resource[/path]`` — to find the
   authorization server.
3. Read the Authorization Server Metadata (RFC 8414, or OIDC discovery).
4. Register a client dynamically (RFC 7591) with our callback as the
   redirect URI.

Servers built before RFC 9728 (MCP spec 2025-03-26) get the legacy fallback:
the authorization server is the MCP server's own origin, with ``/authorize``,
``/token`` and ``/register`` as default endpoints.

The result is an ``oauth_config`` the existing ``/mcp_oauth`` routes run
unchanged, plus RFC 8707 ``resource`` on the authorize and token requests.
"""

from __future__ import annotations
import os
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse, urlunparse

import httpx

from ypl.db.external_mcp import McpTransport
from ypl.structured_logger import get_logger

logger = get_logger()

_TIMEOUT = httpx.Timeout(15.0, connect=10.0)
_PROTOCOL_VERSION = "2025-06-18"
_CLIENT_NAME_ENV = "EXTERNAL_MCP_CLIENT_NAME"
_DEFAULT_CLIENT_NAME = "yupp-agent"
# Order we ask for a token-endpoint auth method in, when the server offers several.
_AUTH_METHOD_PREFERENCE = ("client_secret_post", "client_secret_basic", "none")


class DiscoveryError(Exception):
    """Discovery or registration failed; the message is shown to the user."""


@dataclass
class Discovery:
    """What we learned about one MCP server."""

    url: str
    transport: McpTransport
    auth_required: bool
    # RFC 8707 resource indicator; empty for legacy (pre-RFC 9728) servers.
    resource: str = ""
    issuer: str = ""
    authorize_url: str = ""
    token_url: str = ""
    registration_url: str = ""
    scopes: list[str] = field(default_factory=list)
    token_auth_methods: list[str] = field(default_factory=list)


@dataclass
class Registration:
    client_id: str
    client_secret: str
    token_endpoint_auth_method: str


def normalize_url(raw: str) -> str:
    """Validate and tidy a user-typed MCP URL."""
    url = raw.strip()
    if url and "://" not in url:
        url = "https://" + url
    parsed = urlparse(url)
    if parsed.scheme not in ("https", "http") or not parsed.netloc:
        raise DiscoveryError("Enter a full http(s) URL, e.g. https://mcp.example.com/mcp")
    if parsed.scheme != "https":
        raise DiscoveryError("Use an https:// URL.")
    return urlunparse(parsed._replace(fragment=""))


def _checked(url: str, what: str) -> str:
    """A URL the server pointed us at (metadata, endpoints) must be https too."""
    if not url:
        return ""
    try:
        return normalize_url(url)
    except DiscoveryError as e:
        raise DiscoveryError(f"The server's {what} ({url[:100]}) is not an https URL.") from e


def guess_transport(url: str) -> McpTransport:
    """Legacy SSE endpoints conventionally end in ``/sse``."""
    path = urlparse(url).path.rstrip("/")
    return McpTransport.SSE if path.endswith("/sse") else McpTransport.STREAMABLE_HTTP


def parse_www_authenticate(header: str) -> dict[str, str]:
    """Pull ``key="value"`` (or bare ``key=value``) params out of a Bearer challenge."""
    params: dict[str, str] = {}
    for key, quoted, bare in re.findall(r'([A-Za-z_][\w-]*)\s*=\s*(?:"((?:[^"\\]|\\.)*)"|([^\s,]+))', header):
        params[key.lower()] = quoted if quoted or not bare else bare
    return params


def _origin(url: str) -> str:
    p = urlparse(url)
    return f"{p.scheme}://{p.netloc}"


def _path(url: str) -> str:
    return urlparse(url).path.rstrip("/")


def _prm_candidates(mcp_url: str) -> list[str]:
    """RFC 9728 §3.1: path-aware well-known URL first, then the root one."""
    origin, path = _origin(mcp_url), _path(mcp_url)
    urls = [f"{origin}/.well-known/oauth-protected-resource{path}"] if path else []
    urls.append(f"{origin}/.well-known/oauth-protected-resource")
    return urls


def _as_metadata_candidates(issuer: str) -> list[str]:
    """RFC 8414 §3.1 plus OIDC discovery, in the order the MCP spec gives."""
    origin, path = _origin(issuer), _path(issuer)
    if path:
        return [
            f"{origin}/.well-known/oauth-authorization-server{path}",
            f"{origin}/.well-known/openid-configuration{path}",
            f"{origin}{path}/.well-known/openid-configuration",
        ]
    return [
        f"{origin}/.well-known/oauth-authorization-server",
        f"{origin}/.well-known/openid-configuration",
    ]


async def _get_json(client: httpx.AsyncClient, url: str) -> dict[str, Any] | None:
    try:
        resp = await client.get(url, headers={"Accept": "application/json", "MCP-Protocol-Version": _PROTOCOL_VERSION})
    except httpx.HTTPError as e:
        logger.info("MCP discovery fetch failed", url=url, error=str(e))
        return None
    if resp.status_code != 200:
        return None
    try:
        body = resp.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


async def _probe(client: httpx.AsyncClient, url: str, transport: McpTransport) -> tuple[int, str]:
    """Return ``(status, www_authenticate)`` for an unauthenticated first call."""
    # Streamed so a 2xx answer that opens an SSE stream doesn't hold us until the
    # read timeout: only the status line and headers matter here.
    if transport == McpTransport.SSE:
        method, body = "GET", None
        headers = {"Accept": "text/event-stream"}
    else:
        method = "POST"
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": _PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": _client_name(), "version": "1.0"},
            },
        }
        headers = {"Accept": "application/json, text/event-stream"}
    try:
        async with client.stream(method, url, json=body, headers=headers) as resp:
            return resp.status_code, resp.headers.get("www-authenticate", "")
    except httpx.HTTPError as e:
        raise DiscoveryError(f"Could not reach {url}: {type(e).__name__}: {e}") from e


def _client_name() -> str:
    return os.environ.get(_CLIENT_NAME_ENV, "").strip() or _DEFAULT_CLIENT_NAME


async def discover(raw_url: str, *, client: httpx.AsyncClient | None = None) -> Discovery:
    """Find out whether ``raw_url`` needs auth and, if so, where to get it."""
    url = normalize_url(raw_url)
    transport = guess_transport(url)
    own_client = client is None
    client = client or httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=True)
    try:
        status, challenge = await _probe(client, url, transport)
        if 200 <= status < 300:
            return Discovery(url=url, transport=transport, auth_required=False)

        params = parse_www_authenticate(challenge) if challenge else {}
        prm: dict[str, Any] | None = None
        if params.get("resource_metadata"):
            prm = await _get_json(client, _checked(params["resource_metadata"], "resource metadata URL"))
        if prm is None:
            for candidate in _prm_candidates(url):
                prm = await _get_json(client, candidate)
                if prm is not None:
                    break

        if prm is None and status not in (401, 403):
            raise DiscoveryError(
                f"{url} answered HTTP {status} and publishes no OAuth metadata. Is this an MCP server URL?"
            )

        auth_servers = (prm or {}).get("authorization_servers") or []
        issuer = _checked(str(auth_servers[0]), "authorization server") if auth_servers else _origin(url)
        as_meta: dict[str, Any] | None = None
        for candidate in _as_metadata_candidates(issuer):
            as_meta = await _get_json(client, candidate)
            if as_meta is not None:
                break

        if as_meta is None and prm is not None:
            raise DiscoveryError(f"Could not read the authorization server metadata for {issuer}.")
        if as_meta is None:
            # Legacy (2025-03-26) servers: default endpoints on the MCP origin.
            base = _origin(url)
            as_meta = {
                "authorization_endpoint": f"{base}/authorize",
                "token_endpoint": f"{base}/token",
                "registration_endpoint": f"{base}/register",
            }

        if not as_meta.get("authorization_endpoint") or not as_meta.get("token_endpoint"):
            raise DiscoveryError(f"The authorization server {issuer} does not list its authorize/token endpoints.")

        scope_hint = params.get("scope", "")
        scopes = scope_hint.split() if scope_hint else [str(s) for s in (prm or {}).get("scopes_supported") or []]
        return Discovery(
            url=url,
            transport=transport,
            auth_required=True,
            resource=str((prm or {}).get("resource") or url) if prm is not None else "",
            issuer=issuer,
            authorize_url=_checked(str(as_meta["authorization_endpoint"]), "authorize endpoint"),
            token_url=_checked(str(as_meta["token_endpoint"]), "token endpoint"),
            registration_url=_checked(str(as_meta.get("registration_endpoint") or ""), "registration endpoint"),
            scopes=scopes,
            token_auth_methods=[str(m) for m in as_meta.get("token_endpoint_auth_methods_supported") or []],
        )
    finally:
        if own_client:
            await client.aclose()


def _pick_auth_method(supported: list[str]) -> str:
    # RFC 8414: absent means client_secret_basic is the only one.
    offered = supported or ["client_secret_basic"]
    return next((m for m in _AUTH_METHOD_PREFERENCE if m in offered), "none")


async def register_client(
    disc: Discovery, *, redirect_uri: str, client: httpx.AsyncClient | None = None
) -> Registration:
    """RFC 7591 dynamic client registration against ``disc.registration_url``."""
    if not disc.registration_url:
        raise DiscoveryError(
            "This server does not support automatic client registration. "
            "Register an OAuth app with the provider and enter its client ID below."
        )
    method = _pick_auth_method(disc.token_auth_methods)
    body: dict[str, Any] = {
        "client_name": _client_name(),
        "redirect_uris": [redirect_uri],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": method,
    }
    if disc.scopes:
        body["scope"] = " ".join(disc.scopes)
    own_client = client is None
    client = client or httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=True)
    try:
        resp = await client.post(disc.registration_url, json=body, headers={"Accept": "application/json"})
    except httpx.HTTPError as e:
        raise DiscoveryError(f"Client registration failed: {type(e).__name__}: {e}") from e
    finally:
        if own_client:
            await client.aclose()
    if resp.status_code >= 400:
        # Only the OAuth error fields, never the raw body.
        try:
            err = resp.json()
            detail = f"{err.get('error', '')} {err.get('error_description', '')}".strip()[:200]
        except (ValueError, AttributeError):
            detail = ""
        raise DiscoveryError(f"Client registration failed (HTTP {resp.status_code}) {detail}".strip())
    try:
        data = resp.json()
    except ValueError as e:
        raise DiscoveryError("Client registration returned a non-JSON response.") from e
    if not isinstance(data, dict) or not data.get("client_id"):
        raise DiscoveryError("Client registration returned no client_id.")
    secret = str(data.get("client_secret") or "")
    granted = str(data.get("token_endpoint_auth_method") or method)
    if not secret:
        granted = "none"
    return Registration(client_id=str(data["client_id"]), client_secret=secret, token_endpoint_auth_method=granted)


def build_oauth_config(
    disc: Discovery,
    *,
    client_id: str,
    token_endpoint_auth_method: str,
) -> dict[str, Any]:
    """The ``McpServer.oauth_config`` the ``/mcp_oauth`` routes read."""
    resource = {"resource": disc.resource} if disc.resource else {}
    # RFC 6749 joins scopes with spaces; Slack's authorize endpoint wants commas.
    slack = (urlparse(disc.authorize_url).hostname or "").endswith("slack.com")
    return {
        "client_id": client_id,
        "authorize_url": disc.authorize_url,
        "token_url": disc.token_url,
        "scopes": disc.scopes,
        "extra_authorize_params": dict(resource),
        "token_params": dict(resource),
        "token_endpoint_auth_method": token_endpoint_auth_method,
        "scope_separator": "," if slack else " ",
        "issuer": disc.issuer,
        "discovered": True,
    }
