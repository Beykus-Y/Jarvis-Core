"""OAuth 2.1 authorization server, scoped tokens, and owner login.

The MCP Python SDK owns the protocol endpoints (``/authorize``, ``/token``,
``/register``, ``/revoke`` and discovery metadata). This module implements the
provider behind those endpoints plus the owner password page. Tokens are
opaque, stored only as SHA-256 hashes, and bound to the public MCP resource URL.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import logging
import os
import secrets
import time
from collections import deque
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
)
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyHttpUrl, AnyUrl
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from .config import LOOPBACK_NAMES, Settings
from .db import Database
from .secrets import SecretBox
from .timeutil import iso_in, isoformat, parse_iso, utcnow

logger = logging.getLogger(__name__)

READ_SCOPE = "jarvis.read"
WRITE_SCOPE = "jarvis.write"
MAINTENANCE_SCOPE = "jarvis.maintenance"
ALLOWED_SCOPES = (READ_SCOPE, WRITE_SCOPE, MAINTENANCE_SCOPE)
DEFAULT_SCOPES = (READ_SCOPE, WRITE_SCOPE)
SCRYPT_N = 2**14
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32
_HASH_PREFIX = "scrypt"
_MAX_REDIRECT_URIS = 20
_MAX_STATE_LENGTH = 4096


# --------------------------------------------------------------------- passwords


def hash_password(password: str, *, salt: bytes | None = None) -> str:
    """Return a self-describing scrypt password hash suitable for an env file."""

    if not password:
        raise ValueError("Password must not be empty")
    salt = salt or os.urandom(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
        maxmem=64 * 1024 * 1024,
    )
    return "$".join(
        (
            _HASH_PREFIX,
            str(SCRYPT_N),
            str(SCRYPT_R),
            str(SCRYPT_P),
            base64.b64encode(salt).decode("ascii"),
            base64.b64encode(digest).decode("ascii"),
        )
    )


def password_hash_is_valid(encoded: str | None) -> bool:
    if not encoded:
        return False
    parts = encoded.split("$")
    if len(parts) != 6 or parts[0] != _HASH_PREFIX:
        return False
    try:
        n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
        salt = base64.b64decode(parts[4], validate=True)
        digest = base64.b64decode(parts[5], validate=True)
    except Exception:  # noqa: BLE001 - normalize malformed configuration
        return False
    return n > 0 and r > 0 and p > 0 and bool(salt) and len(digest) == SCRYPT_DKLEN


def verify_password(encoded: str, password: str) -> bool:
    if not password_hash_is_valid(encoded):
        return False
    parts = encoded.split("$")
    try:
        n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
        salt = base64.b64decode(parts[4], validate=True)
        expected = base64.b64decode(parts[5], validate=True)
        actual = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            dklen=len(expected),
            maxmem=64 * 1024 * 1024,
        )
    except Exception:  # noqa: BLE001
        return False
    return hmac.compare_digest(actual, expected)


# ------------------------------------------------------------------ small helpers


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _validate_redirect_uri(value: AnyUrl) -> None:
    parsed = urlsplit(str(value))
    if parsed.fragment:
        raise RegistrationError("invalid_redirect_uri", "redirect URIs must not contain fragments")
    if parsed.scheme == "https":
        return
    if parsed.scheme == "http" and parsed.hostname in LOOPBACK_NAMES:
        return
    raise RegistrationError("invalid_redirect_uri", "redirect URIs must use HTTPS (loopback HTTP is allowed)")


def _append_query(url: str, **params: str | None) -> str:
    parsed = urlsplit(url)
    query = list(parse_qsl(parsed.query, keep_blank_values=True))
    for key, value in params.items():
        if value is not None:
            query.append((key, value))
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment))


def _normalized_resource(value: str | None, expected: str) -> str:
    if value is None:
        return expected
    if value.rstrip("/") != expected.rstrip("/"):
        raise AuthorizeError("invalid_target", "Token resource does not match this MCP server")
    return expected


class LoginRateLimiter:
    def __init__(self, *, max_failures: int, window_seconds: int) -> None:
        self.max_failures = max_failures
        self.window_seconds = window_seconds
        self._failures: dict[str, deque[float]] = {}

    def blocked(self, key: str) -> bool:
        now = time.monotonic()
        entries = self._failures.get(key)
        if not entries:
            return False
        while entries and now - entries[0] > self.window_seconds:
            entries.popleft()
        if not entries:
            self._failures.pop(key, None)
            return False
        return len(entries) >= self.max_failures

    def record_failure(self, key: str) -> None:
        self._failures.setdefault(key, deque()).append(time.monotonic())

    def reset(self, key: str) -> None:
        self._failures.pop(key, None)


@dataclass(frozen=True)
class PendingAuthorization:
    id: str
    client_id: str
    scopes: list[str]
    code_challenge: str
    redirect_uri: str
    redirect_uri_provided_explicitly: bool
    resource: str
    state: str | None
    subject: str
    expires_at: str


class SQLiteOAuthProvider:
    def __init__(
        self,
        db: Database,
        secret_box: SecretBox,
        settings: Settings,
        *,
        password_hash: str,
    ) -> None:
        self.db = db
        self.secret_box = secret_box
        self.settings = settings
        self.password_hash = password_hash
        # The pinned SDK normalizes AnyHttpUrl issuer identifiers with a trailing
        # slash; RFC 9207 `iss` must match that exact metadata value.
        self.issuer = settings.public_base_url.rstrip("/") + "/"
        self.base_url = settings.public_base_url.rstrip("/")
        self.resource = settings.public_mcp_url
        self.limiter = LoginRateLimiter(
            max_failures=settings.oauth_login_max_failures,
            window_seconds=settings.oauth_login_window_seconds,
        )

    # ---------------------------------------------------------------- provider API

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        row = self.db.fetchone("SELECT client_json_encrypted FROM oauth_clients WHERE client_id=?", (client_id,))
        if row is None:
            return None
        try:
            return OAuthClientInformationFull.model_validate_json(self.secret_box.decrypt(row["client_json_encrypted"]))
        except Exception:  # noqa: BLE001 - corrupted client records must not crash auth
            logger.exception("Unable to decrypt OAuth client record %s", client_id)
            return None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        redirect_uris = client_info.redirect_uris or []
        if not redirect_uris:
            raise RegistrationError("invalid_redirect_uri", "At least one redirect URI is required")
        if len(redirect_uris) > _MAX_REDIRECT_URIS:
            raise RegistrationError("invalid_redirect_uri", "Too many redirect URIs")
        for uri in redirect_uris:
            _validate_redirect_uri(uri)
        encrypted = self.secret_box.encrypt(client_info.model_dump_json())
        try:
            with self.db.transaction() as conn:
                count = int(conn.execute("SELECT COUNT(*) FROM oauth_clients").fetchone()[0] or 0)
                if count >= self.settings.oauth_max_clients:
                    raise RegistrationError("invalid_client_metadata", "OAuth client registration limit reached")
                conn.execute(
                    "INSERT INTO oauth_clients(client_id, client_json_encrypted, created_at) VALUES(?,?,?)",
                    (client_info.client_id, encrypted, isoformat(utcnow())),
                )
        except RegistrationError:
            raise
        except Exception as exc:  # noqa: BLE001 - duplicate or storage failure
            raise RegistrationError("invalid_client_metadata", "Client registration failed") from exc

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        resource = _normalized_resource(params.resource, self.resource)
        if params.scopes is not None:
            scopes = list(dict.fromkeys(params.scopes))
        elif client.scope:
            scopes = list(dict.fromkeys(client.scope.split()))
        else:
            scopes = list(DEFAULT_SCOPES)
        if READ_SCOPE not in scopes:
            scopes.insert(0, READ_SCOPE)
        if not set(scopes).issubset(ALLOWED_SCOPES):
            raise AuthorizeError("invalid_scope", "Requested scope is not supported")
        state = params.state
        if state is not None and len(state) > _MAX_STATE_LENGTH:
            raise AuthorizeError("invalid_request", "state is too long")
        redirect_uri = str(params.redirect_uri)
        if len(redirect_uri) > 4096:
            raise AuthorizeError("invalid_request", "redirect_uri is too long")
        if not 43 <= len(params.code_challenge) <= 128:
            raise AuthorizeError("invalid_request", "PKCE code_challenge is invalid")

        request_id = "req_" + secrets.token_urlsafe(24)
        now = utcnow()
        expires_at = iso_in(self.settings.oauth_pending_ttl_seconds, now=now)
        self.db.execute(
            "INSERT INTO oauth_pending_authorizations("
            "id, client_id, scopes_json, code_challenge, redirect_uri, redirect_uri_provided_explicitly, "
            "resource, state, subject, created_at, expires_at"
            ") VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                request_id,
                client.client_id,
                json.dumps(scopes),
                params.code_challenge,
                redirect_uri,
                1 if params.redirect_uri_provided_explicitly else 0,
                resource,
                state,
                self.settings.oauth_subject,
                isoformat(now),
                expires_at,
            ),
        )
        return f"{self.base_url}/oauth/login?" + urlencode({"request_id": request_id})

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        row = self.db.fetchone(
            "SELECT * FROM oauth_authorization_codes WHERE code_hash=?", (_sha256(authorization_code),)
        )
        if row is None or row["client_id"] != client.client_id:
            return None
        return AuthorizationCode(
            code=authorization_code,
            scopes=json.loads(row["scopes_json"]),
            expires_at=parse_iso(row["expires_at"]).timestamp(),
            client_id=row["client_id"],
            code_challenge=row["code_challenge"],
            redirect_uri=AnyUrl(row["redirect_uri"]),
            redirect_uri_provided_explicitly=bool(row["redirect_uri_provided_explicitly"]),
            resource=row["resource"],
            subject=row["subject"],
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        now = utcnow()
        token_error: TokenError | None = None
        tokens: OAuthToken | None = None
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM oauth_authorization_codes WHERE code_hash=?",
                (_sha256(authorization_code.code),),
            ).fetchone()
            if (
                row is None
                or row["used_at"] is not None
                or parse_iso(row["expires_at"]) <= now
                or row["client_id"] != client.client_id
            ):
                token_error = TokenError("invalid_grant", "Authorization code is invalid or already used")
            else:
                conn.execute(
                    "UPDATE oauth_authorization_codes SET used_at=? WHERE code_hash=? AND used_at IS NULL",
                    (isoformat(now), _sha256(authorization_code.code)),
                )
                tokens = self._issue_tokens(
                    conn,
                    client_id=client.client_id,
                    scopes=json.loads(row["scopes_json"]),
                    resource=row["resource"] or self.resource,
                    subject=row["subject"],
                    now=now,
                )
        if token_error is not None:
            raise token_error
        assert tokens is not None
        return tokens

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        row = self.db.fetchone("SELECT * FROM oauth_refresh_tokens WHERE token_hash=?", (_sha256(refresh_token),))
        if row is None or row["client_id"] != client.client_id or row["revoked_at"] is not None:
            return None
        if float(row["expires_at"]) <= time.time():
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=row["client_id"],
            scopes=json.loads(row["scopes_json"]),
            expires_at=int(row["expires_at"]),
            resource=row["resource"],
            subject=row["subject"],
        )

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        if not set(scopes).issubset(set(refresh_token.scopes)):
            raise TokenError("invalid_scope", "Requested scope was not granted to this refresh token")
        now = utcnow()
        token_error: TokenError | None = None
        tokens: OAuthToken | None = None
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM oauth_refresh_tokens WHERE token_hash=?",
                (_sha256(refresh_token.token),),
            ).fetchone()
            if row is None or row["revoked_at"] is not None or float(row["expires_at"]) <= time.time():
                token_error = TokenError("invalid_grant", "Refresh token is invalid or already used")
            else:
                conn.execute(
                    "UPDATE oauth_refresh_tokens SET revoked_at=? WHERE token_hash=? AND revoked_at IS NULL",
                    (isoformat(now), _sha256(refresh_token.token)),
                )
                tokens = self._issue_tokens(
                    conn,
                    client_id=client.client_id,
                    scopes=scopes,
                    resource=row["resource"] or self.resource,
                    subject=row["subject"],
                    now=now,
                )
        if token_error is not None:
            raise token_error
        assert tokens is not None
        return tokens

    async def load_access_token(self, token: str) -> AccessToken | None:
        row = self.db.fetchone("SELECT * FROM oauth_access_tokens WHERE token_hash=?", (_sha256(token),))
        if row is None or row["revoked_at"] is not None or float(row["expires_at"]) <= time.time():
            return None
        subject = row["subject"]
        return AccessToken(
            token=token,
            client_id=row["client_id"],
            scopes=json.loads(row["scopes_json"]),
            expires_at=int(row["expires_at"]),
            resource=row["resource"],
            subject=subject,
            claims={"iss": self.issuer, "sub": subject},
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        token_hash = _sha256(token.token)
        now = isoformat(utcnow())
        row = self.db.fetchone("SELECT grant_id FROM oauth_access_tokens WHERE token_hash=?", (token_hash,))
        if row is None:
            row = self.db.fetchone("SELECT grant_id FROM oauth_refresh_tokens WHERE token_hash=?", (token_hash,))
        if row is not None and row["grant_id"]:
            self.db.execute(
                "UPDATE oauth_access_tokens SET revoked_at=? WHERE grant_id=? AND revoked_at IS NULL",
                (now, row["grant_id"]),
            )
            self.db.execute(
                "UPDATE oauth_refresh_tokens SET revoked_at=? WHERE grant_id=? AND revoked_at IS NULL",
                (now, row["grant_id"]),
            )
            return
        self.db.execute(
            "UPDATE oauth_access_tokens SET revoked_at=? WHERE token_hash=? AND revoked_at IS NULL",
            (now, token_hash),
        )
        self.db.execute(
            "UPDATE oauth_refresh_tokens SET revoked_at=? WHERE token_hash=? AND revoked_at IS NULL",
            (now, token_hash),
        )

    # -------------------------------------------------------------------- internals

    def _issue_tokens(
        self,
        conn,
        *,
        client_id: str,
        scopes: list[str],
        resource: str,
        subject: str,
        now,
    ) -> OAuthToken:
        access_token = secrets.token_urlsafe(40)
        refresh_token = secrets.token_urlsafe(48)
        grant_id = secrets.token_urlsafe(16)
        access_expires = time.time() + self.settings.oauth_access_token_ttl_seconds
        refresh_expires = time.time() + self.settings.oauth_refresh_token_ttl_seconds
        conn.execute(
            "INSERT INTO oauth_access_tokens("
            "token_hash, grant_id, client_id, scopes_json, resource, subject, created_at, expires_at"
            ") VALUES(?,?,?,?,?,?,?,?)",
            (
                _sha256(access_token),
                grant_id,
                client_id,
                json.dumps(scopes),
                resource,
                subject,
                isoformat(now),
                access_expires,
            ),
        )
        conn.execute(
            "INSERT INTO oauth_refresh_tokens("
            "token_hash, grant_id, client_id, scopes_json, resource, subject, created_at, expires_at"
            ") VALUES(?,?,?,?,?,?,?,?)",
            (
                _sha256(refresh_token),
                grant_id,
                client_id,
                json.dumps(scopes),
                resource,
                subject,
                isoformat(now),
                refresh_expires,
            ),
        )
        return OAuthToken(
            access_token=access_token,
            expires_in=self.settings.oauth_access_token_ttl_seconds,
            scope=" ".join(scopes),
            refresh_token=refresh_token,
        )

    def cleanup_expired(self) -> None:
        now = isoformat(utcnow())
        epoch = time.time()
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM oauth_pending_authorizations WHERE expires_at <= ?", (now,))
            conn.execute("DELETE FROM oauth_authorization_codes WHERE expires_at <= ?", (now,))
            conn.execute("DELETE FROM oauth_access_tokens WHERE expires_at <= ?", (epoch - 86_400,))
            conn.execute("DELETE FROM oauth_refresh_tokens WHERE expires_at <= ?", (epoch - 86_400,))

    # ------------------------------------------------------------------ login page

    def _load_pending(self, request_id: str) -> PendingAuthorization | None:
        row = self.db.fetchone("SELECT * FROM oauth_pending_authorizations WHERE id=?", (request_id,))
        if row is None:
            return None
        if parse_iso(row["expires_at"]) <= utcnow():
            self.db.execute("DELETE FROM oauth_pending_authorizations WHERE id=?", (request_id,))
            return None
        return PendingAuthorization(
            id=row["id"],
            client_id=row["client_id"],
            scopes=json.loads(row["scopes_json"]),
            code_challenge=row["code_challenge"],
            redirect_uri=row["redirect_uri"],
            redirect_uri_provided_explicitly=bool(row["redirect_uri_provided_explicitly"]),
            resource=row["resource"] or self.resource,
            state=row["state"],
            subject=row["subject"],
            expires_at=row["expires_at"],
        )

    @staticmethod
    def _response_headers() -> dict[str, str]:
        return {
            "Cache-Control": "no-store",
            "Pragma": "no-cache",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": (
                "default-src 'none'; style-src 'unsafe-inline'; "
                "form-action 'self' https://chatgpt.com/connector_platform_oauth_redirect; "
                "frame-ancestors 'none'; base-uri 'none'"
            ),
        }

    def _login_page(self, pending: PendingAuthorization, client_name: str, error: str = "", status: int = 200):
        scopes = ", ".join(html.escape(scope) for scope in pending.scopes)
        redirect_uri = html.escape(pending.redirect_uri)
        client_label = html.escape(client_name or pending.client_id)
        error_html = f'<p class="error" role="alert">{html.escape(error)}</p>' if error else ""
        body = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Authorize Jarvis Core</title>
<style>
:root {{ color-scheme: dark; }}
body {{ margin: 0; min-height: 100vh; display: grid; place-items: center;
  background: #0b1020; color: #e8ecf8; font: 16px/1.5 system-ui, sans-serif; }}
main {{ width: min(92vw, 420px); background: #151c33; border: 1px solid #2b365c;
  border-radius: 14px; padding: 28px; box-shadow: 0 20px 60px #0008; }}
h1 {{ font-size: 1.35rem; margin: 0 0 4px; }}
p {{ margin: 10px 0; color: #b8c2df; }}
code {{ color: #dce4ff; overflow-wrap: anywhere; }}
label {{ display: block; margin: 18px 0 6px; font-weight: 600; }}
input[type=password] {{ box-sizing: border-box; width: 100%; padding: 11px 12px;
  border-radius: 8px; border: 1px solid #3a4876; background: #0e1427; color: #fff; }}
button {{ margin-top: 16px; width: 100%; padding: 11px 14px; border: 0; border-radius: 8px;
  background: #5167ff; color: #fff; font-weight: 700; cursor: pointer; }}
.error {{ color: #ffb4b4; }}
.note {{ font-size: .88rem; }}
</style>
</head>
<body>
<main>
<h1>Authorize Jarvis Core</h1>
<p>Client <strong>{client_label}</strong> is requesting access.</p>
<p>Redirect: <code>{redirect_uri}</code><br>Scopes: <code>{scopes}</code></p>
{error_html}
<form method="post" action="/oauth/login">
  <input type="hidden" name="request_id" value="{html.escape(pending.id)}">
  <label for="password">Owner password</label>
  <input id="password" name="password" type="password" autocomplete="current-password" required autofocus>
  <button type="submit">Authorize</button>
</form>
<p class="note">Only the Jarvis Core owner can approve this request. The password is verified
against a local scrypt hash and is never logged.</p>
</main>
</body>
</html>"""
        return HTMLResponse(body, status_code=status, headers=self._response_headers())

    async def handle_login(self, request: Request) -> Response:
        if request.method == "GET":
            request_id = request.query_params.get("request_id", "")
            pending = self._load_pending(request_id)
            if pending is None:
                return HTMLResponse(
                    "<h1>Authorization request expired</h1>",
                    status_code=400,
                    headers=self._response_headers(),
                )
            client = await self.get_client(pending.client_id)
            return self._login_page(pending, client.client_name if client else "")

        client_ip = self._client_ip(request)
        if self.limiter.blocked(client_ip):
            return HTMLResponse(
                "<h1>Too many attempts</h1><p>Try again later.</p>",
                status_code=429,
                headers=self._response_headers(),
            )
        form = await request.form()
        request_id = str(form.get("request_id", ""))
        password = form.get("password")
        pending = self._load_pending(request_id)
        if pending is None:
            return HTMLResponse(
                "<h1>Authorization request expired</h1>",
                status_code=400,
                headers=self._response_headers(),
            )
        if (
            not isinstance(password, str)
            or len(password) > 4096
            or not await _verify_password_async(self.password_hash, password)
        ):
            self.limiter.record_failure(client_ip)
            client = await self.get_client(pending.client_id)
            return self._login_page(
                pending,
                client.client_name if client else "",
                error="Invalid password.",
                status=401,
            )
        self.limiter.reset(client_ip)

        code = secrets.token_urlsafe(32)
        now = utcnow()
        with self.db.transaction() as conn:
            deleted = conn.execute(
                "DELETE FROM oauth_pending_authorizations WHERE id=? AND expires_at > ?",
                (pending.id, isoformat(now)),
            )
            if deleted.rowcount != 1:
                return HTMLResponse(
                    "<h1>Authorization request already used</h1>",
                    status_code=400,
                    headers=self._response_headers(),
                )
            conn.execute(
                "INSERT INTO oauth_authorization_codes("
                "code_hash, client_id, scopes_json, code_challenge, redirect_uri, "
                "redirect_uri_provided_explicitly, resource, subject, created_at, expires_at"
                ") VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    _sha256(code),
                    pending.client_id,
                    json.dumps(pending.scopes),
                    pending.code_challenge,
                    pending.redirect_uri,
                    1 if pending.redirect_uri_provided_explicitly else 0,
                    pending.resource,
                    pending.subject,
                    isoformat(now),
                    iso_in(self.settings.oauth_code_ttl_seconds, now=now),
                ),
            )
        target = _append_query(
            pending.redirect_uri,
            code=code,
            state=pending.state,
            iss=self.issuer,
        )
        # 303 makes the browser follow the redirect with GET after the password POST.
        # Edge requires this for the ChatGPT connector callback. The CSP
        # form-action allow-list stays scoped to the exact ChatGPT callback.
        return RedirectResponse(target, status_code=303, headers=self._response_headers())

    def _client_ip(self, request: Request) -> str:
        if self.settings.trust_proxy_headers:
            forwarded = request.headers.get("x-forwarded-for")
            if forwarded:
                return forwarded.split(",", 1)[0].strip()
        return request.client.host if request.client else "unknown"


async def _verify_password_async(encoded: str, password: str) -> bool:
    import asyncio

    return await asyncio.to_thread(verify_password, encoded, password)


def build_auth_settings(settings: Settings) -> AuthSettings:
    return AuthSettings(
        issuer_url=AnyHttpUrl(settings.public_base_url),
        resource_server_url=AnyHttpUrl(settings.public_mcp_url),
        service_documentation_url=None,
        client_registration_options=ClientRegistrationOptions(
            enabled=True,
            valid_scopes=list(ALLOWED_SCOPES),
            default_scopes=list(DEFAULT_SCOPES),
        ),
        revocation_options=RevocationOptions(enabled=True),
        required_scopes=[READ_SCOPE],
        validate_token_resource=True,
    )


def create_oauth_provider(
    db: Database,
    secret_box: SecretBox,
    settings: Settings,
) -> SQLiteOAuthProvider:
    assert settings.oauth_password_hash is not None
    if not password_hash_is_valid(settings.oauth_password_hash):
        raise ValueError("JARVIS_OAUTH_PASSWORD_HASH is not a valid scrypt hash")
    return SQLiteOAuthProvider(db, secret_box, settings, password_hash=settings.oauth_password_hash)


def register_login_route(mcp, provider: SQLiteOAuthProvider) -> None:
    """Attach the owner password/consent page to the MCP Starlette app."""

    @mcp.custom_route("/oauth/login", methods=["GET", "POST"])
    async def oauth_login(request: Request) -> Response:
        return await provider.handle_login(request)
