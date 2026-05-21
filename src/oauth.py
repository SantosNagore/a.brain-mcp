"""OAuth 2.1 + PKCE provider for the MCP server.

Identity is delegated to Microsoft Entra ID (the @again.capital tenant). The
user clicks "Sign in with Microsoft" on /authorize, completes the round-trip
through login.microsoftonline.com, we exchange the auth code for an access
token (scope=User.Read — already admin-consented on the app), then call
Microsoft Graph /me to read the verified email. We check it against
`allowed_emails.json`, then mint our own auth code → access JWT for the
MCP client.

State:
  - clients: in-memory dict (lost on restart; Claude apps just re-register)
  - codes:   JWT-encoded (10 min TTL), no server state needed
  - tokens:  JWT-encoded (90 day TTL), validated by signature
  - pending_auth: short-lived map (5 min TTL) of MS-state → original Claude
                  /authorize params (needed across the MS round-trip)
  - allowed_emails: JSON file mounted into the container, hot-reloaded
"""
from __future__ import annotations

import hashlib
import json
import logging
import secrets
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx
import jwt
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from .config import (
    ALLOWED_EMAILS_FILE,
    INVITATIONS_FILE,
    JWT_SECRET,
    MICROSOFT_CLIENT_ID,
    MICROSOFT_CLIENT_SECRET,
    MICROSOFT_TENANT_ID,
    OAUTH_ACCESS_TTL,
    OAUTH_CODE_TTL,
    PUBLIC_URL,
)

logger = logging.getLogger("mcp-rag.oauth")

# Static "well-known" client — for clients (like Claude mobile) that demand a
# pre-configured client_id/secret in their UI instead of doing dynamic registration.
# Accepts any redirect_uri. The secret is unused (we run PKCE-only) but exposing one
# satisfies UIs that require a non-empty Secret field.
_WELL_KNOWN_CLIENT_ID = "claude"
_WELL_KNOWN_CLIENT_SECRET = "unused"  # PKCE makes this irrelevant; field is here for client UIs

_clients: dict[str, dict[str, Any]] = {
    _WELL_KNOWN_CLIENT_ID: {
        "client_id": _WELL_KNOWN_CLIENT_ID,
        "redirect_uris": ["*"],  # sentinel: any redirect_uri accepted
        "client_name": "well-known",
        "registered_at": 0,
    },
}
_used_codes: set[str] = set()  # codes that have been redeemed; prevents replay
# Pending /authorize requests, keyed by Microsoft `state` (random nonce).
# Holds the original Claude params across the MS OAuth round-trip. 5-min TTL.
_pending_auth: dict[str, dict[str, Any]] = {}


def _redirect_uri_ok(client_id: str, redirect_uri: str) -> bool:
    client = _clients.get(client_id)
    if not client:
        return False
    uris = client["redirect_uris"]
    return "*" in uris or redirect_uri in uris


def _now() -> int:
    return int(time.time())


def _load_invitations() -> dict[str, dict[str, str]]:
    """Legacy: read invitations.json. Kept as a fallback admin escape hatch
    (Santos can still mint himself a token via scripts/make-invite). Not used
    in the normal Microsoft sign-in flow.
    """
    p = Path(INVITATIONS_FILE)
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text())
    except Exception as e:
        logger.error(f"failed to parse {INVITATIONS_FILE}: {e}")
        return {}


def _load_allowed_emails() -> dict[str, dict[str, str]]:
    """Hot-reloadable email allowlist. Keys are emails (case-insensitive on
    lookup); values carry name/added metadata for logging.
    """
    p = Path(ALLOWED_EMAILS_FILE)
    if not p.exists():
        logger.warning(f"{ALLOWED_EMAILS_FILE} not found; nobody can sign in")
        return {}
    try:
        data = json.loads(p.read_text())
        return {k.lower(): v for k, v in data.items()}
    except Exception as e:
        logger.error(f"failed to parse {ALLOWED_EMAILS_FILE}: {e}")
        return {}


# Microsoft Entra ID OAuth endpoints (built lazily from tenant id)
def _ms_authorize_url() -> str:
    return f"https://login.microsoftonline.com/{MICROSOFT_TENANT_ID}/oauth2/v2.0/authorize"


def _ms_token_url() -> str:
    return f"https://login.microsoftonline.com/{MICROSOFT_TENANT_ID}/oauth2/v2.0/token"


def _ms_callback_uri() -> str:
    return f"{PUBLIC_URL}/oauth/microsoft/callback"


def _purge_old_pending() -> None:
    """Drop pending_auth entries older than 5 min. Called opportunistically."""
    cutoff = _now() - 300
    stale = [k for k, v in _pending_auth.items() if v.get("created_at", 0) < cutoff]
    for k in stale:
        _pending_auth.pop(k, None)


# ─── well-known metadata ──────────────────────────────────────────────────────


async def protected_resource_metadata(request: Request) -> JSONResponse:
    """RFC 9728 — points Claude at the auth server."""
    return JSONResponse({
        "resource": f"{PUBLIC_URL}/mcp",
        "authorization_servers": [PUBLIC_URL],
        "scopes_supported": ["mcp"],
        "bearer_methods_supported": ["header"],
    })


async def authorization_server_metadata(request: Request) -> JSONResponse:
    """RFC 8414 — endpoint discovery."""
    return JSONResponse({
        "issuer": PUBLIC_URL,
        "authorization_endpoint": f"{PUBLIC_URL}/authorize",
        "token_endpoint": f"{PUBLIC_URL}/token",
        "registration_endpoint": f"{PUBLIC_URL}/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": ["mcp"],
        "service_documentation": PUBLIC_URL,
        "logo_uri": f"{PUBLIC_URL}/logo.png",
    })


# ─── dynamic client registration (RFC 7591) ───────────────────────────────────


async def register(request: Request) -> JSONResponse:
    body = await request.json()
    redirect_uris = body.get("redirect_uris") or []
    if not redirect_uris:
        return JSONResponse({"error": "invalid_redirect_uri"}, status_code=400)

    client_id = secrets.token_urlsafe(16)
    _clients[client_id] = {
        "client_id": client_id,
        "redirect_uris": redirect_uris,
        "client_name": body.get("client_name", "unknown"),
        "registered_at": _now(),
    }
    logger.info(f"registered client {client_id} ({body.get('client_name')}) — redirects={redirect_uris}")
    return JSONResponse({
        "client_id": client_id,
        "redirect_uris": redirect_uris,
        "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code"],
        "response_types": ["code"],
    })


# ─── /authorize ───────────────────────────────────────────────────────────────


_LANDING_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>A.brain — Sign in</title>
<style>
  body {{ font-family: -apple-system, system-ui, sans-serif; max-width: 420px; margin: 100px auto; padding: 0 16px; color: #222; text-align: center; }}
  img.logo {{ width: 140px; height: auto; margin-bottom: 24px; }}
  h1 {{ font-size: 22px; margin: 0 0 8px; font-weight: 600; }}
  p {{ color: #666; font-size: 14px; line-height: 1.5; }}
  a.btn {{ display: inline-block; width: 100%; padding: 14px; margin-top: 24px; background: #2F2F2F; color: #fff; text-decoration: none; border-radius: 8px; font-size: 16px; font-weight: 500; box-sizing: border-box; }}
  a.btn:hover {{ background: #111; }}
  .ms-icon {{ display: inline-block; width: 18px; height: 18px; vertical-align: middle; margin-right: 8px; }}
  .err {{ color: #c00; font-size: 14px; margin-top: 16px; background: #fff3f3; padding: 12px; border-radius: 6px; border: 1px solid #fbb; }}
  .meta {{ font-size: 12px; color: #999; margin-top: 24px; }}
</style></head><body>
<img class="logo" src="{public_url}/logo.png" alt="A.GAIN" />
<h1>A.brain</h1>
<p>Sign in with your <strong>@again.capital</strong> Microsoft account.<br>Access is restricted to authorized users.</p>
<a class="btn" href="{ms_login_url}">
  <svg class="ms-icon" viewBox="0 0 21 21" xmlns="http://www.w3.org/2000/svg"><rect x="1" y="1" width="9" height="9" fill="#f25022"/><rect x="11" y="1" width="9" height="9" fill="#7fba00"/><rect x="1" y="11" width="9" height="9" fill="#00a4ef"/><rect x="11" y="11" width="9" height="9" fill="#ffb900"/></svg>
  Sign in with Microsoft
</a>
{error_html}
<p class="meta">If your email isn't on the allowlist, ask Santos to add it.</p>
</body></html>
"""


def _render_landing(ms_login_url: str, error: str = "") -> HTMLResponse:
    err_html = f'<p class="err">{error}</p>' if error else ""
    return HTMLResponse(_LANDING_HTML.format(
        public_url=PUBLIC_URL,
        ms_login_url=ms_login_url,
        error_html=err_html,
    ))


async def authorize_get(request: Request) -> Response:
    """Entry point from Claude's OAuth flow. Validates params, stashes them
    under a random state nonce, redirects to Microsoft for sign-in.
    """
    params = dict(request.query_params)
    client_id = params.get("client_id")
    redirect_uri = params.get("redirect_uri")

    if not client_id or client_id not in _clients:
        return HTMLResponse(f"unknown client_id={client_id}", status_code=400)
    if not _redirect_uri_ok(client_id, redirect_uri):
        return HTMLResponse("redirect_uri not registered", status_code=400)
    if params.get("response_type") != "code":
        return HTMLResponse("only response_type=code is supported", status_code=400)
    if params.get("code_challenge_method", "S256") != "S256":
        return HTMLResponse("only S256 code_challenge_method is supported", status_code=400)
    if not params.get("code_challenge"):
        return HTMLResponse("code_challenge required", status_code=400)

    if not (MICROSOFT_TENANT_ID and MICROSOFT_CLIENT_ID and MICROSOFT_CLIENT_SECRET):
        return HTMLResponse(
            "Microsoft OAuth is not configured on this server. "
            "Set MICROSOFT_TENANT_ID / MICROSOFT_CLIENT_ID / MICROSOFT_CLIENT_SECRET.",
            status_code=500,
        )

    # Stash original params under a random nonce that we'll pass to MS as state
    _purge_old_pending()
    ms_state = secrets.token_urlsafe(24)
    _pending_auth[ms_state] = {
        "claude_client_id": client_id,
        "claude_redirect_uri": redirect_uri,
        "claude_state": params.get("state", ""),
        "code_challenge": params.get("code_challenge"),
        "code_challenge_method": params.get("code_challenge_method", "S256"),
        "created_at": _now(),
    }

    ms_login_url = _ms_authorize_url() + "?" + urlencode({
        "client_id": MICROSOFT_CLIENT_ID,
        "response_type": "code",
        "redirect_uri": _ms_callback_uri(),
        "response_mode": "query",
        "scope": "User.Read",
        "state": ms_state,
        "prompt": "select_account",
    })
    return _render_landing(ms_login_url)


async def microsoft_callback(request: Request) -> Response:
    """Microsoft redirects here after the user signs in. We exchange the
    code for an ID token, extract the verified email, check the allowlist,
    and complete the original Claude /authorize flow.
    """
    params = dict(request.query_params)
    ms_code = params.get("code")
    ms_state = params.get("state", "")
    if "error" in params:
        return HTMLResponse(
            f"Microsoft returned error: {params.get('error')} "
            f"({params.get('error_description','')})",
            status_code=400,
        )
    if not ms_code or not ms_state:
        return HTMLResponse("missing code or state", status_code=400)

    pending = _pending_auth.pop(ms_state, None)
    if not pending:
        return HTMLResponse("unknown / expired auth session — please start over", status_code=400)

    # Exchange MS code for access token, then call Graph /me for the email.
    # We use scope=User.Read (already admin-consented on the app) instead of
    # the OIDC scopes (openid/email) which the tenant policy blocks.
    try:
        async with httpx.AsyncClient(timeout=15) as cli:
            r = await cli.post(_ms_token_url(), data={
                "client_id": MICROSOFT_CLIENT_ID,
                "client_secret": MICROSOFT_CLIENT_SECRET,
                "code": ms_code,
                "redirect_uri": _ms_callback_uri(),
                "grant_type": "authorization_code",
                "scope": "User.Read",
            })
            if r.status_code != 200:
                logger.error(f"MS token exchange failed: {r.status_code} {r.text[:300]}")
                return HTMLResponse(f"Microsoft token exchange failed: {r.status_code}", status_code=502)
            tokens = r.json()
            access = tokens.get("access_token")
            if not access:
                return HTMLResponse("Microsoft did not return an access_token", status_code=502)

            me = await cli.get(
                "https://graph.microsoft.com/v1.0/me",
                headers={"Authorization": f"Bearer {access}"},
            )
            if me.status_code != 200:
                logger.error(f"Graph /me failed: {me.status_code} {me.text[:300]}")
                return HTMLResponse(f"Graph /me failed: {me.status_code}", status_code=502)
            profile = me.json()
    except Exception as e:
        logger.exception("MS token exchange / Graph /me error")
        return HTMLResponse(f"network error talking to Microsoft: {e}", status_code=502)

    email = (profile.get("mail") or profile.get("userPrincipalName") or "").lower()
    name = profile.get("displayName") or email

    if not email:
        logger.warning(f"Graph /me returned no email. keys={list(profile.keys())}")
        return HTMLResponse("Microsoft did not return an email — cannot authorize.", status_code=400)

    allowed = _load_allowed_emails()
    if email not in allowed:
        logger.warning(f"login REJECTED for {email!r} (not in allowlist)")
        # Re-render landing with error + new MS state
        new_state = secrets.token_urlsafe(24)
        _pending_auth[new_state] = pending
        ms_login_url = _ms_authorize_url() + "?" + urlencode({
            "client_id": MICROSOFT_CLIENT_ID,
            "response_type": "code",
            "redirect_uri": _ms_callback_uri(),
            "response_mode": "query",
            "scope": "User.Read",
            "state": new_state,
            "prompt": "select_account",
        })
        return _render_landing(
            ms_login_url,
            error=f"Your account ({email}) is not authorized. Contact Santos.",
        )

    logger.info(f"MS sign-in OK — user={email} ({name}); minting code for client={pending['claude_client_id']}")

    # Mint our authorization code (JWT, 10 min TTL)
    code = jwt.encode(
        {
            "typ": "code",
            "sub": email,
            "name": name,
            "cid": pending["claude_client_id"],
            "cch": pending["code_challenge"],
            "ruri": pending["claude_redirect_uri"],
            "exp": _now() + OAUTH_CODE_TTL,
            "jti": secrets.token_urlsafe(12),
        },
        JWT_SECRET,
        algorithm="HS256",
    )
    redirect_uri = pending["claude_redirect_uri"]
    sep = "&" if "?" in redirect_uri else "?"
    callback = redirect_uri + sep + urlencode({"code": code, "state": pending["claude_state"]})
    return RedirectResponse(callback, status_code=302)


# ─── /token ───────────────────────────────────────────────────────────────────


def _pkce_verify(verifier: str, challenge: str) -> bool:
    import base64
    digest = hashlib.sha256(verifier.encode()).digest()
    computed = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return secrets.compare_digest(computed, challenge)


async def token(request: Request) -> JSONResponse:
    form = await request.form()
    grant = form.get("grant_type")
    if grant != "authorization_code":
        return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)

    code = form.get("code") or ""
    client_id = form.get("client_id") or ""
    code_verifier = form.get("code_verifier") or ""
    redirect_uri = form.get("redirect_uri") or ""

    try:
        payload = jwt.decode(code, JWT_SECRET, algorithms=["HS256"])
    except jwt.PyJWTError as e:
        return JSONResponse({"error": "invalid_grant", "detail": str(e)}, status_code=400)

    if payload.get("typ") != "code":
        return JSONResponse({"error": "invalid_grant"}, status_code=400)
    if payload.get("cid") != client_id:
        return JSONResponse({"error": "invalid_grant", "detail": "client mismatch"}, status_code=400)
    if payload.get("ruri") != redirect_uri:
        return JSONResponse({"error": "invalid_grant", "detail": "redirect_uri mismatch"}, status_code=400)
    if not _pkce_verify(code_verifier, payload.get("cch", "")):
        return JSONResponse({"error": "invalid_grant", "detail": "pkce failed"}, status_code=400)
    if payload["jti"] in _used_codes:
        return JSONResponse({"error": "invalid_grant", "detail": "code reused"}, status_code=400)
    _used_codes.add(payload["jti"])

    access_token = jwt.encode(
        {
            "typ": "access",
            "sub": payload["sub"],
            "cid": client_id,
            "exp": _now() + OAUTH_ACCESS_TTL,
        },
        JWT_SECRET,
        algorithm="HS256",
    )
    logger.info(f"issued access token for user={payload['sub']} client={client_id}")
    return JSONResponse({
        "access_token": access_token,
        "token_type": "Bearer",
        "expires_in": OAUTH_ACCESS_TTL,
        "scope": "mcp",
    })


# ─── bearer-token validation (used by middleware) ─────────────────────────────


def validate_bearer(token: str) -> dict | None:
    """Returns the JWT payload if valid, else None."""
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
    except jwt.PyJWTError:
        return None
    if payload.get("typ") != "access":
        return None
    return payload


# ─── routes export ────────────────────────────────────────────────────────────


def routes() -> list[Route]:
    return [
        Route("/.well-known/oauth-protected-resource", protected_resource_metadata, methods=["GET"]),
        Route("/.well-known/oauth-protected-resource/mcp", protected_resource_metadata, methods=["GET"]),
        Route("/.well-known/oauth-authorization-server", authorization_server_metadata, methods=["GET"]),
        Route("/register", register, methods=["POST"]),
        Route("/authorize", authorize_get, methods=["GET"]),
        Route("/oauth/microsoft/callback", microsoft_callback, methods=["GET"]),
        Route("/token", token, methods=["POST"]),
    ]
