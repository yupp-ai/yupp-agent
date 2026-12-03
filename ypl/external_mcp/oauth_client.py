"""Generic OAuth 2.0 authorization-code client for external MCPs.

The platform doesn't talk to one provider — admins can register any
OAuth-capable MCP (Gmail, Drive, Calendar, Linear, Notion, …).  Each
server stores its own ``oauth_config`` (authorize_url, token_url, scopes,
client_id) and ``oauth_client_secret_enc``; this module turns those into:

- :func:`build_authorize_url`  — kicks the user's browser to the provider.
- :func:`exchange_code`        — turns ``code`` into tokens.
- :func:`refresh_access_token` — refresh-token flow when a token expires.
- :func:`sign_state` / :func:`verify_state` — HS256 ``state`` JWT so the
  callback handler can trust ``(user_id, server_slug)`` without a side
  channel.  Reuses ``MCP_OAUTH_JWT_SIGNING_KEY`` (already used by the
  in-tree harness MCP OAuth provider).

Most providers conform; the ``extra_authorize_params`` slot on
``oauth_config`` is the escape hatch for the ones that don't (e.g. Google's
``access_type=offline`` + ``prompt=consent`` to force refresh-token issuance,
Notion's ``owner=user``).
"""

from __future__ import annotations
import base64
import hashlib
import secrets
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote, urlencode

import httpx
import jwt

from ypl.backend.config import settings
from ypl.structured_logger import get_logger

logger = get_logger()

_STATE_ALG = "HS256"
_STATE_LEEWAY_S = 30
_STATE_DEFAULT_TTL_S = 600  # 10 minutes — plenty for browser hop


def generate_pkce() -> tuple[str, str]:
    """Return ``(code_verifier, code_challenge)`` for PKCE (RFC 7636, S256).

    Some providers *require* PKCE for the authorization-code grant — arti
    rejects ``/oauth/authorize`` without a ``code_challenge`` — and it is a
    strict security improvement for the ones that merely tolerate it (Google).
    The verifier is a high-entropy secret kept by us until the token exchange;
    the challenge is its URL-safe base64 SHA-256, sent to the provider.
    """
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _signing_key() -> str:
    key = settings.MCP_OAUTH_JWT_SIGNING_KEY
    if not key:
        raise ValueError("MCP_OAUTH_JWT_SIGNING_KEY is not configured (used to sign OAuth state).")
    return key


def sign_state(
    user_id: str,
    server_slug: str,
    return_to: str = "",
    ttl_s: int = _STATE_DEFAULT_TTL_S,
    code_verifier: str = "",
    popup: bool = False,
) -> str:
    """Encode an opaque ``state`` token the provider will echo back.

    The token binds ``(user_id, server_slug)`` so the callback can resolve
    who's connecting which MCP without trusting URL params.  ``return_to``
    is the Lit page we redirect the browser to after the callback succeeds
    (typically ``/my_mcps``); empty string means "use the default".
    """
    now = int(time.time())
    payload = {
        "sub": user_id,
        "slug": server_slug,
        "ret": return_to,
        # PKCE verifier round-trips inside the signed (tamper-proof) state so
        # the callback can present it at token exchange. Confidentiality rests
        # on the confidential client_secret arti also verifies; the signature
        # alone prevents an attacker substituting their own challenge/verifier.
        "cv": code_verifier,
        # Started from a popup window: the callback closes it instead of
        # redirecting to ``return_to``.
        "pop": popup,
        "iat": now,
        "exp": now + ttl_s,
        "nonce": jwt.utils.base64url_encode(time.time_ns().to_bytes(16, "big")).decode(),
    }
    return jwt.encode(payload, _signing_key(), algorithm=_STATE_ALG)


def verify_state(state: str) -> dict[str, Any]:
    """Decode + validate a ``state`` token.  Raises :class:`ValueError` if
    the token is tampered, expired, or wrong shape."""
    try:
        payload = jwt.decode(
            state,
            _signing_key(),
            algorithms=[_STATE_ALG],
            leeway=_STATE_LEEWAY_S,
            options={"require": ["sub", "slug", "iat", "exp"]},
        )
    except jwt.PyJWTError as e:
        raise ValueError(f"Invalid OAuth state: {e}") from e
    return payload


def build_authorize_url(
    *,
    authorize_url: str,
    client_id: str,
    redirect_uri: str,
    scopes: list[str],
    state: str,
    extra_params: dict[str, str] | None = None,
    code_challenge: str = "",
    scope_separator: str = " ",
) -> str:
    """Construct the provider's authorize URL.  Caller hands the result to
    the user's browser via 302.

    ``scope_separator`` defaults to RFC 6749's space; Slack wants commas.
    """
    params: dict[str, str] = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "state": state,
    }
    if scopes:
        params["scope"] = (scope_separator or " ").join(scopes)
    if code_challenge:
        params["code_challenge"] = code_challenge
        params["code_challenge_method"] = "S256"
    if extra_params:
        # Provider-specific knobs win; e.g. Google needs access_type=offline
        # to issue a refresh token at all.
        params.update(extra_params)
    sep = "&" if "?" in authorize_url else "?"
    return f"{authorize_url}{sep}{urlencode(params)}"


def _token_request(
    *,
    client_id: str,
    client_secret: str,
    auth_method: str,
    data: dict[str, str],
    extra_params: dict[str, str] | None,
) -> tuple[dict[str, str], dict[str, str]]:
    """Build ``(form_data, headers)`` for a token-endpoint POST.

    ``auth_method`` is the RFC 7591 ``token_endpoint_auth_method``:
    ``client_secret_post`` (default; secret in the body), ``client_secret_basic``
    (HTTP Basic) or ``none`` (public client, PKCE only, no secret).  An empty
    ``client_secret`` is never sent, whatever the method says.
    """
    form = {**data, **(extra_params or {})}
    headers = {"Accept": "application/json"}
    if auth_method == "client_secret_basic" and client_secret:
        raw = f"{quote(client_id, safe='')}:{quote(client_secret, safe='')}".encode()
        headers["Authorization"] = "Basic " + base64.b64encode(raw).decode("ascii")
    else:
        form["client_id"] = client_id
        if client_secret and auth_method != "none":
            form["client_secret"] = client_secret
    return form, headers


async def exchange_code(
    *,
    token_url: str,
    client_id: str,
    client_secret: str,
    code: str,
    redirect_uri: str,
    code_verifier: str = "",
    auth_method: str = "client_secret_post",
    extra_params: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Trade an authorization ``code`` for an access (+ refresh) token.

    Returns the parsed JSON body the provider sent back.  Standard fields:
    ``access_token``, ``token_type``, ``expires_in`` (seconds),
    ``refresh_token`` (sometimes), ``scope``.  ``extra_params`` carries
    provider extras such as RFC 8707 ``resource`` for MCP servers.
    """
    data = {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri}
    if code_verifier:
        data["code_verifier"] = code_verifier
    form, headers = _token_request(
        client_id=client_id,
        client_secret=client_secret,
        auth_method=auth_method,
        data=data,
        extra_params=extra_params,
    )
    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.post(token_url, data=form, headers=headers)
    if resp.status_code >= 400:
        raise RuntimeError(f"Token exchange failed ({resp.status_code}): {resp.text[:500]}")
    return _checked_token_payload(resp, "Token exchange")


async def refresh_access_token(
    *,
    token_url: str,
    client_id: str,
    client_secret: str,
    refresh_token: str,
    auth_method: str = "client_secret_post",
    extra_params: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Refresh an access token.  Returns the new JSON payload.

    Providers may or may not echo a fresh ``refresh_token``; if absent,
    the caller should keep the existing one.
    """
    form, headers = _token_request(
        client_id=client_id,
        client_secret=client_secret,
        auth_method=auth_method,
        data={"grant_type": "refresh_token", "refresh_token": refresh_token},
        extra_params=extra_params,
    )
    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.post(token_url, data=form, headers=headers)
    if resp.status_code >= 400:
        raise RuntimeError(f"Token refresh failed ({resp.status_code}): {resp.text[:500]}")
    return _checked_token_payload(resp, "Token refresh")


def _checked_token_payload(resp: httpx.Response, what: str) -> dict[str, Any]:
    """Parse a 2xx token response and reject ones that carry no token.

    Slack (and a few others) answer errors with HTTP 200 and
    ``{"ok": false, "error": "invalid_code"}``; without this check the caller
    would hit a ``KeyError`` on ``access_token`` instead of a readable error.
    """
    payload: dict[str, Any] = resp.json()
    if payload.get("ok") is False or payload.get("error") or not payload.get("access_token"):
        err = payload.get("error") or "no access_token in response"
        raise RuntimeError(f"{what} failed: {err}")
    return payload


def is_public_client(oauth_config: dict[str, Any]) -> bool:
    """True when the server's OAuth client has no secret (PKCE-only)."""
    return oauth_config.get("token_endpoint_auth_method") == "none"


def parse_scopes(scope: str | None) -> list[str] | None:
    """Split a granted-scope string from a token response.

    RFC 6749 uses spaces; Slack returns commas.  Accept either.
    """
    if not scope:
        return None
    return [s for s in scope.replace(",", " ").split() if s]


def expiry_from_expires_in(expires_in: int | float | None) -> datetime | None:
    """Convert the provider's ``expires_in`` (seconds-from-now) into an
    absolute ``datetime``.  Returns ``None`` when the field is absent
    (some providers omit it — token won't auto-refresh; caller can flag)."""
    if expires_in is None:
        return None
    return datetime.now(UTC) + timedelta(seconds=int(expires_in))
