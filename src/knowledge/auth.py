"""Bearer-token authentication middleware for the streamable-http transport.

Resolves the ``Authorization: Bearer <token>`` header to a principal
(:mod:`knowledge.principals`) and leaves it on the request for what runs
after: ``request.state.knowledge_principal`` holds its id,
``request.state.knowledge_scopes`` its scopes and
``request.state.knowledge_vaults`` the slugs it may see (``None`` for all).
An MCP session belongs to the caller that opened it: the same id presented by
anyone else, or an id this process did not issue, gets 404, so a client
initializes again. A token that matches no principal gets 401. Which scope a tool needs is decided by the tool itself
(``knowledge.server`` reads the scopes back through the MCP request context),
because the tool name travels inside the JSON-RPC body this middleware does
not read.

Routes that should NOT require auth (health checks and webhook endpoints
that authenticate via their own mechanism) are listed in
``_UNAUTHENTICATED_PREFIXES`` / ``_UNAUTHENTICATED_PATHS``.
"""

from __future__ import annotations

import logging
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp

from knowledge import errors, principals, settings

log = logging.getLogger(__name__)

_SESSION_HEADER = "mcp-session-id"

# Who a session belongs to: the principal id and its vault set, never the token,
# so renewing a token keeps the session.
_Owner = tuple[str, frozenset[str] | None]

# Exact paths that bypass auth.
_UNAUTHENTICATED_PATHS: frozenset[str] = frozenset({"/health"})

# Path prefixes that bypass the global Bearer middleware. The webhook endpoint
# enforces its own HMAC / Bearer auth inside the handler.
_UNAUTHENTICATED_PREFIXES: tuple[str, ...] = ("/webhook/",)


def _is_public(path: str) -> bool:
    if path in _UNAUTHENTICATED_PATHS:
        return True
    return any(path.startswith(prefix) for prefix in _UNAUTHENTICATED_PREFIXES)


def _unauthorized(message: str = "unauthorized") -> JSONResponse:
    return JSONResponse({"error": message}, status_code=401)


def _misconfigured(message: str) -> JSONResponse:
    return JSONResponse({"error": f"server misconfigured: {message}"}, status_code=500)


#: Seconds without a request after which a session is forgotten, and the most kept.
_SESSION_IDLE_S = 24 * 3600.0
_SESSION_LIMIT = 1_000


class _Sessions:
    """Who owns each session id, forgotten when idle.

    ``limit`` bounds each owner (a caller and its vaults) on its own, so one
    caller opening sessions only ever evicts its own oldest.
    """

    def __init__(self, idle_seconds: float = _SESSION_IDLE_S, limit: int = _SESSION_LIMIT) -> None:
        self._idle = idle_seconds
        self._limit = limit
        # Least recently used first.
        self._entries: OrderedDict[str, tuple[_Owner, float]] = OrderedDict()
        self._owned: dict[_Owner, OrderedDict[str, None]] = {}

    def _expire(self, now: float) -> None:
        while self._entries and now - next(iter(self._entries.values()))[1] > self._idle:
            self.close(next(iter(self._entries)))

    def open(self, session_id: str, owner: _Owner, *, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        self._expire(now)
        self._entries[session_id] = (owner, now)
        self._entries.move_to_end(session_id)
        owned = self._owned.setdefault(owner, OrderedDict())
        owned[session_id] = None
        owned.move_to_end(session_id)
        while len(owned) > self._limit:
            self.close(next(iter(owned)))

    def owner(self, session_id: str, *, now: float | None = None) -> _Owner | None:
        now = time.monotonic() if now is None else now
        self._expire(now)
        entry = self._entries.get(session_id)
        return None if entry is None else entry[0]

    def touch(self, session_id: str) -> None:
        entry = self._entries.get(session_id)
        if entry is not None:
            self.open(session_id, entry[0])

    def close(self, session_id: str) -> None:
        entry = self._entries.pop(session_id, None)
        if entry is None:
            return
        owned = self._owned[entry[0]]
        owned.pop(session_id, None)
        if not owned:
            del self._owned[entry[0]]


class BearerAuthMiddleware(BaseHTTPMiddleware):
    """Reject any request that does not present the token of a known principal.

    The principals come from :meth:`principals.PrincipalTable.current`, so
    the process-wide configuration decides them (``MCP_API_KEY``,
    ``MCP_ADMIN_KEY``, ``bearers``). Tokens are compared in constant time.
    """

    def __init__(self, app: ASGIApp) -> None:
        super().__init__(app)
        self._sessions = _Sessions()

    async def dispatch(  # type: ignore[override]
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        path = request.url.path

        if _is_public(path):
            return await call_next(request)

        try:
            table = principals.PrincipalTable.current()
        except errors.KnowledgeConfigError as exc:
            log.error("Bearer configuration refused (%s). Refusing request to %s.", exc.code, path)
            return _misconfigured(exc.code)
        issuers = settings.current().issuers
        if not table and not issuers:
            log.error(
                "No bearer is configured but HTTP transport is active (MCP_API_KEY, MCP_ADMIN_KEY "
                "or bearers). Refusing request to %s.",
                path,
            )
            return _misconfigured("MCP_API_KEY not set")

        provided = principals.bearer_token(request.headers.get("authorization"))
        if provided is None:
            return _unauthorized()

        principal = table.resolve(provided)
        tenant_of: str | None = None
        if principal is None and issuers:
            from knowledge import tokens

            signed = tokens.resolve(provided, issuers)
            if signed is not None:
                principal, tenant_of = signed
        if principal is None:
            return _unauthorized()

        request.state.knowledge_tenant_of = tenant_of
        request.state.knowledge_principal = principal.id
        request.state.knowledge_scopes = principal.scopes
        request.state.knowledge_vaults = principal.vaults
        log.debug("principal=%s path=%s", principal.id, path)

        owner: _Owner = (
            principal.id if tenant_of is None else f"token:{tenant_of}:{principal.id}",
            None if principal.vaults is None else frozenset(principal.vaults),
        )
        session_id = request.headers.get(_SESSION_HEADER)
        if session_id is not None:
            if self._sessions.owner(session_id) != owner:
                log.warning("principal=%s presented a session it did not open; refused", principal.id)
                return JSONResponse({"error": "session not found"}, status_code=404)
            self._sessions.touch(session_id)

        response = await call_next(request)

        # Recorded before the response leaves, so nobody else can claim the id.
        issued = response.headers.get(_SESSION_HEADER)
        if session_id is None and issued is not None:
            self._sessions.open(issued, owner)
        elif session_id is not None and request.method == "DELETE" and response.status_code < 300:
            self._sessions.close(session_id)
        return response
