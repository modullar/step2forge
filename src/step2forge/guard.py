"""ASGI middleware that enforces the public-address limits before the body is read.

FastAPI parses a multipart body before a route function runs, so a check inside
the route would come after the upload has been spooled. This layer looks at the
request's headers first and answers 503, 429 or 413 itself:

1. Trust: the ``X-Step2forge-Token`` header is resolved; a trusted request
   skips every refusal below (it is still counted as in flight).
2. Busy: with ``max_queued`` set, a request that would be more than
   ``max_concurrent + max_queued`` in flight is refused 503 ``busy``.
3. Per-client concurrency: more than ``max_concurrent_per_client`` in flight
   for one client address is refused 429 ``too_many_concurrent``.
   Refusals 2 and 3 are not rate-limit hits.
4. Rate limit: counted per client address; a refusal never touches the body.
5. Size cap: a declared ``Content-Length`` over the cap is refused at once; a
   body without one (chunked) is counted as it arrives and cut off when the
   count passes the cap. The cap covers the whole body, multipart framing
   included. A mid-stream 413 on a chunked upload closes the connection, so a
   scripted chunked client may see a reset; browsers send ``Content-Length``
   and get the clean answer.
6. Upload deadline: with ``body_timeout_s`` set, a body that has not fully
   arrived that many seconds after admission is cut off and answered 408
   ``upload_too_slow``, the same way as a mid-stream 413, so a slow sender
   cannot hold a place in flight indefinitely.

The request is counted as in flight from the moment it is admitted until the
application is done with it, on every exit path (success, error, disconnect,
cancellation).

Only ``POST`` to the guarded paths (the upload endpoints, plus any an
application adds) is guarded, matched on the path the router sees (the mount
prefix, ``root_path``, is stripped); ``/health`` and CORS preflights pass
untouched. The caller's trust is left in ``request.state.trusted`` for the
handler to pick its time limit.

A trusted-only path (``create_app(trusted_only_paths=...)``) answers a request
without the token, of any method, with exactly the response of a path that
does not exist, before anything of the body is read; a trusted request to it
skips the limits above but is counted in flight like any other.

Every guarded or trusted-only request is logged once on ``step2forge.service``
at INFO: the path, status, body bytes received, seconds, the refusal or
failure reason, and the visitor as a salted hash prefix (never its address or
the uploaded file's name). The salt is drawn at start-up, so a visitor's
requests match within one process's log but the address cannot be recovered.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import secrets
import time
from collections.abc import Iterable

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from step2forge.limits import (
    InFlight,
    RateLimiter,
    Settings,
    client_address,
    is_trusted,
    normalise_client,
    retry_after_seconds,
)

GUARDED_PATHS = frozenset({"/extract", "/features", "/heal"})
log = logging.getLogger("step2forge.service")
TOKEN_HEADER = "x-step2forge-token"
BUSY_RETRY_AFTER_S = 15


def route_path(scope: Scope) -> str:
    """The path the router matches, without the mount prefix ``root_path``.

    A server run with ``--root-path /api`` reports ``/api/extract`` while
    routing sees ``/extract``; comparing the raw path would let every guarded
    request through.
    """
    path = scope["path"]
    root = scope.get("root_path", "").rstrip("/")
    if root and (path == root or path.startswith(root + "/")):
        return path[len(root) :] or "/"
    return path


def describe_bytes(count: int) -> str:
    """A size for a person: megabytes from 1 MB up (``0.5 MB`` is never ``0 MB``),
    kilobytes below it."""
    mb = count / (1024 * 1024)
    if mb >= 1:
        return f"{mb:.1f}".rstrip("0").rstrip(".") + " MB"
    return f"{max(1, round(count / 1024))} KB"


def _json(status: int, reason: str, detail: str, headers=None, **extra) -> JSONResponse:
    body = {"detail": {"reason": reason, "detail": detail, **extra}}
    return JSONResponse(body, status_code=status, headers=headers)


def _wait_response(status: int, reason: str, detail: str, seconds: int) -> JSONResponse:
    return _json(
        status,
        reason,
        detail,
        headers={"Retry-After": str(seconds)},
        retry_after_s=seconds,
    )


def _not_found() -> JSONResponse:
    """What the framework answers for a path no route has (FastAPI's handler
    for Starlette's 404), byte for byte."""
    return JSONResponse({"detail": "Not Found"}, status_code=404)


def path_matcher(paths: Iterable[str]):
    """A test for "is this path one of ``paths``": an entry matches itself
    with or without a trailing slash, and an entry ending in ``/`` matches
    every path under it."""
    exact = {p.rstrip("/") or "/" for p in paths if not p.endswith("/") or p == "/"}
    prefixes = tuple(p for p in paths if p.endswith("/") and p != "/")

    def matches(path: str) -> bool:
        return (path.rstrip("/") or "/") in exact or path.startswith(prefixes)

    return matches


def _declared_length(value: str | None) -> int | None:
    """A ``Content-Length`` as a number, or None when it is absent or not
    plain ASCII digits (``str.isdigit`` alone accepts other scripts' digits)."""
    if value is None or not value.isascii() or not value.isdigit():
        return None
    return int(value)


class _Observed:
    """What one request did, for its log line: the status sent, the body
    bytes received, and the ``reason`` of an error answer."""

    _KEEP = 4096

    def __init__(self, path: str, who: str) -> None:
        self.path = path
        self.who = who
        self.started = time.monotonic()
        self.status = 0
        self.received = 0
        self.reason: str | None = None
        self._error_body = b""

    def wrap_send(self, send: Send) -> Send:
        async def observed(message: Message) -> None:
            if message["type"] == "http.response.start":
                self.status = message["status"]
            elif message["type"] == "http.response.body" and self.status >= 400:
                if len(self._error_body) < self._KEEP:
                    self._error_body += message.get("body", b"")[: self._KEEP]
            await send(message)

        return observed

    def wrap_receive(self, receive: Receive) -> Receive:
        async def observed() -> Message:
            message = await receive()
            if message["type"] == "http.request":
                self.received += len(message.get("body", b""))
            return message

        return observed

    def _error_reason(self) -> str | None:
        if self.reason or not self._error_body:
            return self.reason
        try:
            detail = json.loads(self._error_body).get("detail")
        except (ValueError, AttributeError):
            return None
        return detail.get("reason") if isinstance(detail, dict) else None

    def log(self) -> None:
        reason = self._error_reason()
        log.info(
            "%s status=%d bytes=%d seconds=%.2f%s %s",
            self.path.lstrip("/") or "/",
            self.status,
            self.received,
            time.monotonic() - self.started,
            f" reason={reason}" if reason else "",
            self.who,
        )


class LimitsMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        *,
        settings: Settings,
        limiter: RateLimiter | None,
        inflight: InFlight,
        guarded_paths: Iterable[str] = GUARDED_PATHS,
        trusted_only_paths: Iterable[str] = (),
    ) -> None:
        self.app = app
        self.settings = settings
        self.limiter = limiter
        self.inflight = inflight
        self.guarded_paths = frozenset(guarded_paths)
        self._trusted_only = path_matcher(frozenset(trusted_only_paths))
        self._salt = secrets.token_bytes(16)

    def _visitor(self, key: str) -> str:
        digest = hmac.new(self._salt, key.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"client={digest[:10]}"

    def _too_large(self) -> JSONResponse:
        cap = self.settings.max_upload_bytes
        return _json(
            413,
            "file_too_large",
            f"the upload is larger than the {describe_bytes(cap)} limit",
            max_mb=cap // (1024 * 1024),
        )

    def _too_slow(self) -> JSONResponse:
        limit = self.settings.body_timeout_s
        return _json(
            408,
            "upload_too_slow",
            f"the upload did not arrive within {limit}s",
            timeout_s=limit,
        )

    def _refusal(self, key: str) -> JSONResponse | None:
        """Busy, per-client and rate-limit refusals, in that order. The first
        two are checked before the rate limiter so that they are not hits."""
        s = self.settings
        if s.max_queued > 0 and self.inflight.total >= s.max_concurrent + s.max_queued:
            return _wait_response(
                503,
                "busy",
                f"the service is busy; try again in {BUSY_RETRY_AFTER_S}s",
                BUSY_RETRY_AFTER_S,
            )
        cap = s.max_concurrent_per_client
        if cap > 0 and self.inflight.of(key) >= cap:
            return _wait_response(
                429,
                "too_many_concurrent",
                f"you already have {cap} uploads in progress; try again in {BUSY_RETRY_AFTER_S}s",
                BUSY_RETRY_AFTER_S,
            )
        if self.limiter is not None:
            wait = self.limiter.check(key)
            if wait is not None:
                seconds = retry_after_seconds(wait)
                return _wait_response(
                    429,
                    "rate_limited",
                    f"too many requests; try again in {seconds}s",
                    seconds,
                )
        return None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        trusted = is_trusted(headers.get(TOKEN_HEADER), self.settings)
        scope.setdefault("state", {})["trusted"] = trusted
        path = route_path(scope)

        if self._trusted_only(path):
            if trusted:
                await self._serve_trusted(scope, receive, send, path)
            else:
                # Not found, as for a path that does not exist, and not logged
                # as anything else: the path must not be detectable.
                await _not_found()(scope, receive, send)
            return
        if scope["method"] != "POST" or path not in self.guarded_paths:
            await self.app(scope, receive, send)
            return
        if trusted:
            await self._serve_trusted(scope, receive, send, path)
            return

        peer = scope["client"][0] if scope.get("client") else "unknown"
        key = normalise_client(
            client_address(
                peer,
                ", ".join(headers.getlist("x-forwarded-for")) or None,
                self.settings.trusted_proxy_hops,
            )
        )
        seen = _Observed(path, self._visitor(key))
        send = seen.wrap_send(send)
        receive = seen.wrap_receive(receive)
        try:
            refusal = self._refusal(key)
            if refusal is not None:
                await refusal(scope, receive, send)
                return

            cap = self.settings.max_upload_bytes
            declared = _declared_length(headers.get("content-length"))
            if cap > 0 and declared is not None and declared > cap:
                await self._too_large()(scope, receive, send)
                return

            self.inflight.enter(key)
            try:
                await self._counted(scope, receive, send, cap)
            finally:
                self.inflight.leave(key)
        finally:
            seen.log()

    async def _serve_trusted(self, scope: Scope, receive: Receive, send: Send, path: str) -> None:
        """No refusal and no cut-off, but counted in flight (so the busy bound
        sees it) and logged."""
        seen = _Observed(path, "trusted")
        self.inflight.enter(None)
        try:
            await self.app(scope, seen.wrap_receive(receive), seen.wrap_send(send))
        finally:
            self.inflight.leave(None)
            seen.log()

    async def _counted(self, scope: Scope, receive: Receive, send: Send, cap: int) -> None:
        """Run the app while counting body bytes and watching the upload
        deadline; past the cap (or the deadline), end the body for the app and
        answer 413 (or 408) in place of whatever it was going to say.

        The deadline applies only until the last body chunk has arrived: a
        later ``receive`` is the app waiting for a disconnect, not an upload.
        """
        limit = self.settings.body_timeout_s
        deadline = time.monotonic() + limit if limit > 0 else None
        if cap <= 0 and deadline is None:
            await self.app(scope, receive, send)
            return
        seen = 0
        body_done = False
        cut: JSONResponse | None = None

        async def counting_receive() -> Message:
            nonlocal seen, body_done, cut
            if cut is not None:
                return {"type": "http.disconnect"}
            if deadline is not None and not body_done:
                try:
                    message = await asyncio.wait_for(
                        receive(), timeout=max(0.0, deadline - time.monotonic())
                    )
                except TimeoutError:
                    cut = self._too_slow()
                    return {"type": "http.disconnect"}
            else:
                message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body", b""))
                if not message.get("more_body", False):
                    body_done = True
                if cap > 0 and seen > cap:
                    cut = self._too_large()
                    return {"type": "http.disconnect"}
            return message

        async def guarded_send(message: Message) -> None:
            if cut is None:
                await send(message)

        try:
            await self.app(scope, counting_receive, guarded_send)
        except Exception:
            if cut is None:
                raise
        if cut is not None:
            await cut(scope, receive, send)
