"""Self-contained OAuth for agent-bus.

The server is its own OAuth 2.1 authorization server: no outside identity
provider is involved. An MCP client registers itself (Dynamic Client
Registration), the user's browser is sent to a login page served here, and a
single shared password approves the connection. After that the client holds an
access token (1 hour) and a rotating refresh token.

Registered clients and tokens are mirrored to a JSON file so a restart does not
force everyone to connect again. An optional static bearer token gives scripts
and header-only clients a way in without the browser step.
"""

from __future__ import annotations

import hmac
import html
import json
import os
import secrets
import time
from collections import deque
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastmcp.server.auth.auth import AccessToken as ScopedAccessToken
from fastmcp.server.auth.auth import ClientRegistrationOptions, RevocationOptions
from fastmcp.server.auth.providers.in_memory import InMemoryOAuthProvider
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
)
from mcp.shared.auth import OAuthClientInformationFull
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

PENDING_TTL = 600  # seconds a login page stays valid
MAX_CLIENTS = 500  # registered clients kept; idle ones are dropped first
MAX_PENDING = 1000  # login pages open at once; the oldest give way
FAIL_WINDOW = 600  # seconds
FAIL_LIMIT = 10  # wrong passwords allowed per window from one address
# Where a browser may be sent back to after sign-in. Loopback addresses are
# always allowed: that is how clients running on the user's machine listen.
DEFAULT_REDIRECTS = (
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
)


def redirect_allowed(uri: str, allowed: tuple[str, ...]) -> bool:
    parsed = urlparse(uri)
    if parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1", "::1"):
        return True
    return uri in allowed


def _read_secret(path: Path | None) -> bytes | None:
    if path is None or not path.exists():
        return None
    value = path.read_text().strip().encode()
    return value or None


class PasswordOAuthProvider(InMemoryOAuthProvider):
    """OAuth authorization server whose consent step is one shared password."""

    def __init__(
        self,
        *,
        base_url: str,
        password_file: Path,
        store_file: Path,
        static_token_file: Path | None = None,
        allowed_redirects: tuple[str, ...] = DEFAULT_REDIRECTS,
    ) -> None:
        super().__init__(
            base_url=base_url.rstrip("/"),
            client_registration_options=ClientRegistrationOptions(enabled=True),
            revocation_options=RevocationOptions(enabled=True),
        )
        self.public_url = base_url.rstrip("/")
        self._password_file = password_file
        self._store_file = store_file
        self._static_token = _read_secret(static_token_file)
        self._allowed_redirects = tuple(allowed_redirects)
        if _read_secret(password_file) is None:
            raise RuntimeError(f"OAuth is on but the password file {password_file} is missing or empty")
        # login transaction id -> (client, authorization params, expiry)
        self._pending: dict[str, tuple[OAuthClientInformationFull, AuthorizationParams, float]] = {}
        # caller address -> times of its recent wrong passwords
        self._fails: dict[str, deque[float]] = {}
        self._load()

    # -- persistence -------------------------------------------------------
    def _load(self) -> None:
        if not self._store_file.exists():
            return
        try:
            data = json.loads(self._store_file.read_text())
        except (OSError, ValueError):
            return
        for c in data.get("clients", []):
            client = OAuthClientInformationFull.model_validate(c)
            if client.client_id:
                self.clients[client.client_id] = client
        for t in data.get("access_tokens", []):
            self.access_tokens[t["token"]] = AccessToken.model_validate(t)
        for t in data.get("refresh_tokens", []):
            self.refresh_tokens[t["token"]] = RefreshToken.model_validate(t)
        self._access_to_refresh_map.update(data.get("access_to_refresh", {}))
        self._refresh_to_access_map.update(data.get("refresh_to_access", {}))

    def _save(self) -> None:
        data = {
            "clients": [c.model_dump(mode="json", exclude_none=True) for c in self.clients.values()],
            "access_tokens": [t.model_dump(mode="json") for t in self.access_tokens.values()],
            "refresh_tokens": [t.model_dump(mode="json") for t in self.refresh_tokens.values()],
            "access_to_refresh": self._access_to_refresh_map,
            "refresh_to_access": self._refresh_to_access_map,
        }
        tmp = self._store_file.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        tmp.replace(self._store_file)

    def _trim_clients(self) -> None:
        """Registration is open to anyone, so keep the client table bounded."""
        if len(self.clients) <= MAX_CLIENTS:
            return
        live = {t.client_id for t in self.refresh_tokens.values()}
        live |= {t.client_id for t in self.access_tokens.values()}
        idle = sorted(
            (c for c in self.clients.values() if c.client_id not in live),
            key=lambda c: c.client_id_issued_at or 0,
        )
        for c in idle[: len(self.clients) - MAX_CLIENTS]:
            self.clients.pop(c.client_id or "", None)

    # -- login step --------------------------------------------------------
    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        """Park the request and send the browser to the password page."""
        now = time.time()
        for key in [k for k, v in self._pending.items() if v[2] < now]:
            del self._pending[key]
        while len(self._pending) >= MAX_PENDING:
            del self._pending[next(iter(self._pending))]
        txn = secrets.token_urlsafe(24)
        self._pending[txn] = (client, params, now + PENDING_TTL)
        return f"{self.public_url}/login?txn={txn}"

    def pending(self, txn: str) -> tuple[OAuthClientInformationFull, AuthorizationParams] | None:
        entry = self._pending.get(txn)
        if entry is None or entry[2] < time.time():
            self._pending.pop(txn, None)
            return None
        return entry[0], entry[1]

    def locked(self, who: str) -> bool:
        """True while this address has used up its wrong passwords for the window."""
        fails = self._fails.get(who)
        if not fails:
            return False
        now = time.time()
        while fails and fails[0] < now - FAIL_WINDOW:
            fails.popleft()
        if not fails:
            del self._fails[who]
        return len(fails) >= FAIL_LIMIT

    def check_password(self, given: str, who: str) -> bool:
        expected = _read_secret(self._password_file)
        ok = expected is not None and hmac.compare_digest(given.encode(), expected)
        if not ok:
            if len(self._fails) > 5000:  # forget addresses whose window has passed
                for key in list(self._fails):
                    self.locked(key)
            self._fails.setdefault(who, deque()).append(time.time())
        return ok

    async def approve(self, txn: str) -> str | None:
        """Finish a parked request: issue the code and return the client redirect."""
        entry = self.pending(txn)
        if entry is None:
            return None
        del self._pending[txn]
        try:
            return await super().authorize(*entry)
        except AuthorizeError:  # the client's registration was dropped meanwhile
            return None

    # -- storage hooks -----------------------------------------------------
    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        for uri in client_info.redirect_uris or []:
            if not redirect_allowed(str(uri), self._allowed_redirects):
                raise RegistrationError(
                    "invalid_redirect_uri",
                    f"Redirect {str(uri)!r} is not allowed here. Allowed: loopback addresses and "
                    + ", ".join(self._allowed_redirects),
                )
        await super().register_client(client_info)
        self._trim_clients()
        self._save()

    async def exchange_authorization_code(self, client: Any, authorization_code: Any) -> Any:
        token = await super().exchange_authorization_code(client, authorization_code)
        self._save()
        return token

    async def exchange_refresh_token(self, client: Any, refresh_token: Any, scopes: list[str]) -> Any:
        token = await super().exchange_refresh_token(client, refresh_token, scopes)
        self._save()
        return token

    async def revoke_token(self, token: Any) -> None:
        await super().revoke_token(token)
        self._save()

    def is_static(self, token: str) -> bool:
        return self._static_token is not None and hmac.compare_digest(token.encode(), self._static_token)

    @staticmethod
    def _with_subject(token: AccessToken) -> AccessToken:
        """Name the token's owner, so background tasks follow the client and not the token.

        FastMCP scopes a task to (client, subject). A token without a subject is
        scoped to its own text instead, and a wait started with it can no longer
        be polled once the client refreshes, an hour later at most.
        """
        data = token.model_dump()
        data["subject"] = token.client_id
        data["claims"] = {**(data.get("claims") or {}), "sub": token.client_id}
        return ScopedAccessToken(**data)

    async def load_access_token(self, token: str) -> AccessToken | None:  # type: ignore[override]
        if self.is_static(token):
            return self._with_subject(
                AccessToken(token=token, client_id="static-token", scopes=[], expires_at=None)
            )
        found = self.access_tokens.get(token)
        if found is None:
            return None
        if found.expires_at is not None and found.expires_at < time.time():
            # Drop only the access token. The parent class would also revoke the
            # refresh token here, which forces a new login after every expiry.
            del self.access_tokens[token]
            refresh = self._access_to_refresh_map.pop(token, None)
            if refresh:
                self._refresh_to_access_map.pop(refresh, None)
            self._save()
            return None
        return self._with_subject(found)

    async def verify_token(self, token: str) -> AccessToken | None:  # type: ignore[override]
        return await self.load_access_token(token)


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>agent-bus sign-in</title>
<style>
body{{font:16px/1.5 system-ui,sans-serif;background:#f4f4f2;color:#1b1b1a;margin:0;
display:flex;min-height:100vh;align-items:center;justify-content:center}}
main{{background:#fff;border:1px solid #d9d8d3;border-radius:10px;padding:28px 32px;width:340px}}
h1{{font-size:20px;margin:0 0 4px}}
p{{margin:8px 0;color:#55554f;font-size:14px}}
b{{color:#1b1b1a;word-break:break-all}}
input{{font:inherit;width:100%;box-sizing:border-box;padding:9px 10px;margin:14px 0 12px;
border:1px solid #b9b8b2;border-radius:6px}}
button{{font:inherit;width:100%;padding:9px;border:0;border-radius:6px;background:#1b1b1a;color:#fff;cursor:pointer}}
.err{{color:#a3261a}}
</style></head><body><main>
<h1>agent-bus</h1>
{body}
</main></body></html>"""

FORM = """<p><b>{client}</b> wants to connect. After you approve, your browser returns to <b>{host}</b>.</p>
{error}<form method="post" action="login">
<input type="hidden" name="txn" value="{txn}">
<input type="password" name="password" placeholder="Password" autocomplete="current-password" autofocus required>
<button type="submit">Approve</button>
</form>"""


def _page(body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(
        PAGE.format(body=body),
        status_code=status,
        headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "no-referrer",
        },
    )


def _form(provider: PasswordOAuthProvider, txn: str, error: str = "", status: int = 200) -> Response:
    entry = provider.pending(txn)
    if entry is None:
        return _page("<p>This sign-in link has expired. Start the connection again from your MCP client.</p>", 400)
    client, params = entry
    return _page(
        FORM.format(
            client=html.escape(client.client_name or client.client_id or "An MCP client"),
            host=html.escape(urlparse(str(params.redirect_uri)).netloc),
            txn=html.escape(txn),
            error=f'<p class="err">{html.escape(error)}</p>' if error else "",
        ),
        status,
    )


def make_login_endpoint(provider: PasswordOAuthProvider):
    """Build the GET/POST handler for the password page."""

    async def login(request: Request) -> Response:
        if request.method == "GET":
            return _form(provider, request.query_params.get("txn", ""))
        form = await request.form()
        txn = str(form.get("txn", ""))
        if provider.pending(txn) is None:
            return _form(provider, txn)
        who = request.client.host if request.client else "unknown"
        if provider.locked(who):
            return _form(provider, txn, "Too many wrong passwords. Try again in a few minutes.", 429)
        if not provider.check_password(str(form.get("password", "")), who):
            return _form(provider, txn, "Wrong password.", 401)
        target = await provider.approve(txn)
        if target is None:
            return _form(provider, txn)
        return RedirectResponse(target, status_code=302, headers={"Cache-Control": "no-store"})

    return login
