"""Adding any MCP by URL: auth discovery, dynamic registration, user servers."""

import base64
import json
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from ypl.db.external_mcp import McpTransport
from ypl.external_mcp import discovery, oauth_client, routes, user_servers

MCP = "https://mcp.example.com/mcp"
AS = "https://auth.example.com"


def _client(handler: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _json(data: dict[str, Any], status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=data)


def _modern_server(request: httpx.Request) -> httpx.Response:
    """RFC 9728 server: 401 with resource_metadata, separate auth server."""
    url = str(request.url)
    if url == MCP:
        return httpx.Response(
            401,
            headers={
                "WWW-Authenticate": (
                    'Bearer resource_metadata="https://mcp.example.com/.well-known/oauth-protected-resource/mcp", '
                    'scope="read write"'
                )
            },
        )
    if url == "https://mcp.example.com/.well-known/oauth-protected-resource/mcp":
        return _json({"resource": MCP, "authorization_servers": [AS], "scopes_supported": ["read"]})
    if url == f"{AS}/.well-known/oauth-authorization-server":
        return _json(
            {
                "issuer": AS,
                "authorization_endpoint": f"{AS}/authorize",
                "token_endpoint": f"{AS}/token",
                "registration_endpoint": f"{AS}/register",
                "token_endpoint_auth_methods_supported": ["none", "client_secret_post"],
            }
        )
    if url == f"{AS}/register":
        body = json.loads(request.content)
        assert body["redirect_uris"] == ["https://ahs.x/mcp_oauth/callback"]
        assert body["token_endpoint_auth_method"] == "client_secret_post"
        assert body["scope"] == "read write"
        return _json(
            {"client_id": "cid-1", "client_secret": "sec-1", "token_endpoint_auth_method": "client_secret_post"}
        )
    return httpx.Response(404)


async def test_discover_modern_server() -> None:
    async with _client(_modern_server) as c:
        disc = await discovery.discover(MCP, client=c)
        reg = await discovery.register_client(disc, redirect_uri="https://ahs.x/mcp_oauth/callback", client=c)
    assert disc.auth_required
    assert disc.transport == McpTransport.STREAMABLE_HTTP
    assert disc.resource == MCP
    assert disc.authorize_url == f"{AS}/authorize"
    assert disc.token_url == f"{AS}/token"
    # WWW-Authenticate scope beats the PRM's scopes_supported.
    assert disc.scopes == ["read", "write"]
    assert reg.client_id == "cid-1"
    assert reg.client_secret == "sec-1"
    cfg = discovery.build_oauth_config(disc, client_id=reg.client_id, token_endpoint_auth_method="client_secret_post")
    assert cfg["extra_authorize_params"] == {"resource": MCP}
    assert cfg["token_params"] == {"resource": MCP}


async def test_discover_finds_prm_by_well_known_without_header() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == MCP:
            return httpx.Response(401)
        return _modern_server(request)

    async with _client(handler) as c:
        disc = await discovery.discover(MCP, client=c)
    assert disc.authorize_url == f"{AS}/authorize"
    assert disc.scopes == ["read"]


async def test_discover_open_server() -> None:
    async with _client(lambda r: _json({"jsonrpc": "2.0", "id": 1, "result": {}})) as c:
        disc = await discovery.discover(MCP, client=c)
    assert not disc.auth_required


async def test_discover_legacy_server_defaults_to_origin_endpoints() -> None:
    """2025-03-26 servers: 401, no PRM, no AS metadata → /authorize, /token, /register."""
    async with _client(lambda r: httpx.Response(401) if str(r.url) == MCP else httpx.Response(404)) as c:
        disc = await discovery.discover(MCP, client=c)
    assert disc.authorize_url == "https://mcp.example.com/authorize"
    assert disc.registration_url == "https://mcp.example.com/register"
    assert disc.resource == ""  # don't send RFC 8707 to servers that predate it


async def test_discover_rejects_non_mcp_url() -> None:
    async with _client(lambda r: httpx.Response(404)) as c:
        with pytest.raises(discovery.DiscoveryError, match="HTTP 404"):
            await discovery.discover(MCP, client=c)


async def test_public_client_when_registration_returns_no_secret() -> None:
    disc = discovery.Discovery(
        url=MCP,
        transport=McpTransport.STREAMABLE_HTTP,
        auth_required=True,
        registration_url=f"{AS}/register",
        token_auth_methods=["none"],
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["token_endpoint_auth_method"] == "none"
        return _json({"client_id": "pub"}, status=201)

    async with _client(handler) as c:
        reg = await discovery.register_client(disc, redirect_uri="https://ahs.x/cb", client=c)
    assert reg.client_secret == ""
    assert reg.token_endpoint_auth_method == "none"


async def test_register_without_endpoint_asks_for_manual_client() -> None:
    disc = discovery.Discovery(url=MCP, transport=McpTransport.STREAMABLE_HTTP, auth_required=True)
    with pytest.raises(discovery.DiscoveryError, match="client ID"):
        await discovery.register_client(disc, redirect_uri="https://ahs.x/cb")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("mcp.notion.com/mcp", "https://mcp.notion.com/mcp"),
        ("https://mcp.linear.app/sse#x", "https://mcp.linear.app/sse"),
    ],
)
def test_normalize_url(raw: str, expected: str) -> None:
    assert discovery.normalize_url(raw) == expected


@pytest.mark.parametrize("raw", ["", "ftp://x.com/mcp", "http://example.com/mcp", "http://localhost:8000/mcp"])
def test_normalize_url_rejects(raw: str) -> None:
    with pytest.raises(discovery.DiscoveryError):
        discovery.normalize_url(raw)


def test_guess_transport() -> None:
    assert discovery.guess_transport("https://mcp.linear.app/sse") == McpTransport.SSE
    assert discovery.guess_transport("https://mcp.linear.app/mcp") == McpTransport.STREAMABLE_HTTP


def test_parse_www_authenticate() -> None:
    params = discovery.parse_www_authenticate('Bearer realm="x", resource_metadata="https://a/b", error=invalid_token')
    assert params == {"realm": "x", "resource_metadata": "https://a/b", "error": "invalid_token"}


@pytest.mark.parametrize(
    ("name", "url", "slug"),
    [
        ("", "https://mcp.notion.com/mcp", "notion"),
        ("", "https://mcp.linear.app/sse", "linear"),
        ("", "https://huggingface.co/mcp", "huggingface"),
        ("", "http://localhost:8000/mcp", "localhost"),
        ("My Sentry!", "https://mcp.sentry.dev/mcp", "my-sentry"),
    ],
)
def test_slug_base(name: str, url: str, slug: str) -> None:
    assert user_servers.slug_base(name, url) == slug


# ----------------------- token endpoint auth methods -----------------------


def _form(request: httpx.Request) -> dict[str, list[str]]:
    return parse_qs(request.content.decode())


async def _exchange(auth_method: str, secret: str) -> httpx.Request:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _json({"access_token": "at", "token_type": "Bearer"})

    real = httpx.AsyncClient

    def fake_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        return real(transport=httpx.MockTransport(handler))

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(oauth_client.httpx, "AsyncClient", fake_client)
        await oauth_client.exchange_code(
            token_url=f"{AS}/token",
            client_id="cid",
            client_secret=secret,
            code="c",
            redirect_uri="https://ahs.x/cb",
            code_verifier="v",
            auth_method=auth_method,
            extra_params={"resource": MCP},
        )
    return seen[0]


async def test_exchange_public_client_sends_no_secret() -> None:
    form = _form(await _exchange("none", ""))
    assert form["client_id"] == ["cid"]
    assert "client_secret" not in form
    assert form["resource"] == [MCP]


async def test_exchange_client_secret_post() -> None:
    form = _form(await _exchange("client_secret_post", "s3"))
    assert form["client_secret"] == ["s3"]


async def test_exchange_client_secret_basic() -> None:
    req = await _exchange("client_secret_basic", "s3")
    assert "client_secret" not in _form(req)
    assert req.headers["Authorization"] == "Basic " + base64.b64encode(b"cid:s3").decode()


# ----------------------- callback result page -----------------------


def test_result_page_escapes_provider_text() -> None:
    page = routes._result_page(ok=False, message="<script>alert(1)</script>", return_to="")
    assert b"<script>alert(1)" not in page.body
    assert b"&lt;script&gt;" in page.body


def test_result_page_popup_closes_on_success() -> None:
    page = routes._result_page(ok=True, message="Connected to X.", return_to="https://lit.x/my_mcps", popup=True)
    assert b"mcp_oauth_done" in page.body
    assert b"window.close()" in page.body


def test_state_carries_popup_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(oauth_client.settings, "MCP_OAUTH_JWT_SIGNING_KEY", "k" * 32, raising=False)
    claims = oauth_client.verify_state(oauth_client.sign_state("u", "notion", popup=True))
    assert claims["pop"] is True


async def test_discover_rejects_plain_http_endpoints() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == f"{AS}/.well-known/oauth-authorization-server":
            return _json({"authorization_endpoint": "http://169.254.169.254/a", "token_endpoint": f"{AS}/token"})
        return _modern_server(request)

    async with _client(handler) as c:
        with pytest.raises(discovery.DiscoveryError, match="authorize endpoint"):
            await discovery.discover(MCP, client=c)
