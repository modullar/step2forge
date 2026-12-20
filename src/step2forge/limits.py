"""Limits for a service reachable from a public web page.

Every limit below the first two is off unless configured: with none set, the
service accepts a body of any size at any rate, waits for it as long as it
takes, and gives a child process all the memory the host has. Settings come
from environment variables and are read once at start-up: a malformed value
raises ``ValueError`` naming the variable instead of failing at the first
request.

========================================  =======  ==============================
Environment variable                      Default  Meaning
========================================  =======  ==============================
``EXTRACT_TIMEOUT_S``                     ``240``  Seconds a child process may
                                                   run before it is killed (504);
                                                   at least 1.
``MAX_CONCURRENT_EXTRACTIONS``            ``2``    Requests reading a file at
                                                   once (at least 1); the rest
                                                   queue.
``STEP2FORGE_ALLOWED_ORIGINS``            empty    Comma list of browser origins
                                                   allowed to call the service.
                                                   Empty sends no CORS header.
``STEP2FORGE_MAX_UPLOAD_MB``              ``0``    Largest request body in
                                                   megabytes (413 above it).
                                                   ``0`` is no cap.
``STEP2FORGE_RATE_LIMIT_PER_HOUR``        ``0``    Requests per visitor per
                                                   hour, across ``/extract``,
                                                   ``/features`` and ``/heal``
                                                   (429 above it). ``0`` is off.
``STEP2FORGE_PUBLIC_TIMEOUT_S``           ``0``    Shorter time limit for every
                                                   request without the trusted
                                                   token; the lower of this and
                                                   ``EXTRACT_TIMEOUT_S`` applies.
                                                   ``0`` means no shorter limit.
``STEP2FORGE_MAX_QUEUED``                 ``0``    Requests allowed to wait
                                                   beyond the concurrency limit;
                                                   more get 503 ``busy`` before
                                                   their body is read. ``0`` is
                                                   unbounded.
``STEP2FORGE_MAX_CONCURRENT_PER_CLIENT``  ``0``    Requests one client address
                                                   may have in flight; more get
                                                   429 ``too_many_concurrent``.
                                                   ``0`` is off.
``STEP2FORGE_TRUSTED_PROXY_HOPS``         ``0``    Reverse proxies in front of
                                                   the service that append to
                                                   ``X-Forwarded-For``. ``0``
                                                   ignores the header.
``STEP2FORGE_TRUSTED_TOKEN``              empty    Secret a trusted caller sends
                                                   as ``X-Step2forge-Token``.
                                                   Empty trusts nobody.
``STEP2FORGE_CHILD_MEMORY_MB``            ``0``    Address-space ceiling for each
                                                   child process, in megabytes
                                                   (``RLIMIT_AS``; Linux only).
                                                   A child that exceeds it is a
                                                   422. ``0`` is off. Applies to
                                                   trusted callers too.
``STEP2FORGE_MAX_GLB_MB``                 ``0``    Largest GLB returned to an
                                                   untrusted caller; a bigger
                                                   one is left out and
                                                   ``glb_omitted`` says why.
                                                   ``0`` is off.
``STEP2FORGE_BODY_TIMEOUT_S``             ``0``    Seconds an untrusted upload
                                                   may take to arrive in full
                                                   (408 ``upload_too_slow``
                                                   after it). ``0`` is off.
========================================  =======  ==============================

A trusted request skips the size cap, the rate limit, the per-client cap, the
upload deadline, the GLB cap and the shorter time limit, and is never refused
as busy (it may queue); it still counts toward the requests in flight and its
child still gets the memory ceiling, which protects the host rather than
rationing visitors. The size cap counts the whole request
body, multipart framing included, so a file must be a little smaller than the
cap. A visitor is keyed by client address (see ``normalise_client``): an IPv6
visitor by its /64 prefix.

The rate limiter and the in-flight counts live in this process's memory:
restarting forgets them, and several replicas each count separately (the
effective limit is then the per-replica limit times the replicas).
"""

from __future__ import annotations

import hmac
import ipaddress
import math
import os
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass

_MB = 1024 * 1024


def _int_var(env: Mapping[str, str], name: str, default: int, *, minimum: int = 0) -> int:
    raw = env.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"{name} must be a whole number, got {raw!r}") from None
    if value < minimum:
        raise ValueError(f"{name} must be at least {minimum}, got {value}")
    return value


def _origins(raw: str) -> tuple[str, ...]:
    entries = (part.strip().rstrip("/") for part in raw.split(","))
    return tuple(entry for entry in entries if entry)


@dataclass(frozen=True)
class Settings:
    """What the service reads from its environment (see the module table)."""

    # Generous: every real file that finishes does so well inside it, and a
    # wedged kernel read is reaped rather than held forever.
    extract_timeout_s: int = 240
    max_concurrent: int = 2
    allowed_origins: tuple[str, ...] = ()
    max_upload_bytes: int = 0
    rate_limit_per_hour: int = 0
    public_timeout_s: int = 0
    trusted_proxy_hops: int = 0
    trusted_token: str = ""
    max_queued: int = 0
    max_concurrent_per_client: int = 0
    child_memory_mb: int = 0
    max_glb_mb: int = 0
    body_timeout_s: int = 0

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> Settings:
        return cls(
            extract_timeout_s=_int_var(env, "EXTRACT_TIMEOUT_S", 240, minimum=1),
            max_concurrent=_int_var(env, "MAX_CONCURRENT_EXTRACTIONS", 2, minimum=1),
            allowed_origins=_origins(env.get("STEP2FORGE_ALLOWED_ORIGINS", "")),
            max_upload_bytes=_int_var(env, "STEP2FORGE_MAX_UPLOAD_MB", 0) * _MB,
            rate_limit_per_hour=_int_var(env, "STEP2FORGE_RATE_LIMIT_PER_HOUR", 0),
            public_timeout_s=_int_var(env, "STEP2FORGE_PUBLIC_TIMEOUT_S", 0),
            trusted_proxy_hops=_int_var(env, "STEP2FORGE_TRUSTED_PROXY_HOPS", 0),
            trusted_token=env.get("STEP2FORGE_TRUSTED_TOKEN", ""),
            max_queued=_int_var(env, "STEP2FORGE_MAX_QUEUED", 0),
            max_concurrent_per_client=_int_var(env, "STEP2FORGE_MAX_CONCURRENT_PER_CLIENT", 0),
            child_memory_mb=_int_var(env, "STEP2FORGE_CHILD_MEMORY_MB", 0),
            max_glb_mb=_int_var(env, "STEP2FORGE_MAX_GLB_MB", 0),
            body_timeout_s=_int_var(env, "STEP2FORGE_BODY_TIMEOUT_S", 0),
        )


def client_address(peer: str, forwarded_for: str | None, hops: int) -> str:
    """The address a visitor is counted under.

    With ``hops == 0`` this is the connecting peer and the header is never
    read: anyone can send it. Otherwise it is the entry ``hops`` from the
    right of ``X-Forwarded-For`` (what the nearest trusted proxy appended;
    entries to its left are whatever the client claimed), or the peer when the
    header is shorter than that.
    """
    if hops <= 0 or not forwarded_for:
        return peer
    entries = [part.strip() for part in forwarded_for.split(",") if part.strip()]
    if len(entries) < hops:
        return peer
    return entries[-hops]


def is_trusted(request_token: str | None, settings: Settings) -> bool:
    """Whether the header value is the configured token. No token configured
    means nobody is trusted, an empty header included."""
    if not settings.trusted_token or not request_token:
        return False
    return hmac.compare_digest(
        request_token.encode("utf-8"), settings.trusted_token.encode("utf-8")
    )


def time_limit_for(settings: Settings, *, trusted: bool) -> int:
    """Seconds the child process may run: the shorter public limit for every
    request without the trusted token, whether or not it came from a browser."""
    if not trusted and settings.public_timeout_s > 0:
        return min(settings.public_timeout_s, settings.extract_timeout_s)
    return settings.extract_timeout_s


_MAX_KEY_CHARS = 64


def normalise_client(address: str) -> str:
    """The key a visitor is counted under, from a client-supplied address.

    A port is dropped (``1.2.3.4:5``, ``[::1]:5``), an IPv6 address is keyed
    by its /64 prefix (one subscriber holds the whole prefix, so counting full
    addresses would give an attacker 2**64 identities), and an IPv4-mapped
    IPv6 address is keyed as the IPv4 one. Text that is not an address is used
    as given, trimmed, lower-cased and cut to 64 characters; this never raises.
    """
    text = address.strip()
    host = text
    if text.startswith("[") and "]" in text:
        host = text[1 : text.index("]")]
    elif text.count(":") == 1:
        host = text.split(":", 1)[0]
    host = host.split("%", 1)[0]  # an IPv6 zone id is not part of the address
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return text.lower()[:_MAX_KEY_CHARS]
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network((ip, 64), strict=False))
    return str(ip)


class InFlight:
    """How many guarded requests are being served, in total and per client.

    ``enter`` and ``leave`` bracket a request; the middleware calls ``leave``
    in a ``finally`` so a failure, a disconnect or a cancellation cannot leak a
    count. Single event loop, so no locking.
    """

    def __init__(self) -> None:
        self.total = 0
        self._per_client: dict[str, int] = {}

    def of(self, key: str) -> int:
        return self._per_client.get(key, 0)

    def enter(self, key: str | None) -> None:
        self.total += 1
        if key is not None:
            self._per_client[key] = self._per_client.get(key, 0) + 1

    def leave(self, key: str | None) -> None:
        self.total -= 1
        if key is not None:
            left = self._per_client[key] - 1
            if left:
                self._per_client[key] = left
            else:
                del self._per_client[key]


class RateLimiter:
    """At most ``limit`` hits per key in any ``window_s`` seconds (sliding).

    ``check`` returns ``None`` and records the hit when allowed, otherwise the
    seconds until the oldest hit leaves the window; a refusal is not a hit.
    Memory stays bounded: a key whose hits have all expired is dropped when
    touched, and every ``prune_every`` checks all stale keys are dropped.
    Single process, in memory; replicas count separately.
    """

    def __init__(
        self,
        limit: int,
        window_s: float = 3600,
        clock: Callable[[], float] = time.monotonic,
        prune_every: int = 256,
    ) -> None:
        if limit < 1:
            raise ValueError("limit must be at least 1")
        self._limit = limit
        self._window = window_s
        self._clock = clock
        self._prune_every = prune_every
        self._hits: dict[str, deque[float]] = {}
        self._since_prune = 0

    @property
    def tracked_keys(self) -> int:
        return len(self._hits)

    def _expire(self, key: str, now: float) -> deque[float] | None:
        hits = self._hits.get(key)
        if hits is None:
            return None
        cutoff = now - self._window
        while hits and hits[0] <= cutoff:
            hits.popleft()
        if not hits:
            del self._hits[key]
            return None
        return hits

    def check(self, key: str) -> float | None:
        now = self._clock()
        self._since_prune += 1
        if self._since_prune >= self._prune_every:
            self._since_prune = 0
            for stale in list(self._hits):
                self._expire(stale, now)
        hits = self._expire(key, now)
        if hits is not None and len(hits) >= self._limit:
            return hits[0] + self._window - now
        if hits is None:
            hits = self._hits[key] = deque()
        hits.append(now)
        return None


def retry_after_seconds(wait: float) -> int:
    """A wait as the whole seconds a ``Retry-After`` header carries (never 0)."""
    return max(1, math.ceil(wait))
