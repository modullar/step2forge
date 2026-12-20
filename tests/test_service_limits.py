"""The limits of a public address, over HTTP, with the reading command stubbed.

Same approach as test_service.py: a throwaway script stands in for the child
process, so the real middleware, multipart parsing and timeout reaping run
without OCCT.
"""

import asyncio
import sys
import textwrap

import pytest
from fastapi.testclient import TestClient

from step2forge import service as svc
from step2forge.limits import Settings

ORIGIN = "https://loopforgelab.com"
TOKEN = "test-token-not-a-secret"

_OK = """
    import json, sys
    out = sys.argv[sys.argv.index("--json") + 1]
    json.dump({"schema": 1, "unit": "mm", "unit_source": "declared"}, open(out, "w"))
"""
_SLOW = """
    import sys, time
    time.sleep(5)
"""
_FILE = {"file": ("x.stp", b"ISO-10303-21;", "application/step")}


def _cmd(tmp_path, body=_OK):
    path = tmp_path / "fake_cli.py"
    path.write_text(textwrap.dedent(body))
    return [sys.executable, str(path)]


def _client(tmp_path, body=_OK, *, clock=None, **settings):
    app = svc.create_app(
        Settings(**settings),
        extract_cmd=_cmd(tmp_path, body),
        ops_cmd=_cmd(tmp_path, body),
        **({"clock": clock} if clock else {}),
    )
    return TestClient(app)


def _post(client, path="/extract", files=_FILE, **headers):
    return client.post(path, files=files, headers=headers)


# ── CORS ───────────────────────────────────────────────────────────────


def test_allowed_origin_gets_cors_header(tmp_path):
    c = _client(tmp_path, allowed_origins=(ORIGIN,))
    r = _post(c, Origin=ORIGIN)
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == ORIGIN


def test_other_origin_gets_none(tmp_path):
    c = _client(tmp_path, allowed_origins=(ORIGIN,))
    r = _post(c, Origin="https://evil.example")
    assert "access-control-allow-origin" not in r.headers


def test_no_configured_origins_means_no_cors_header(tmp_path):
    r = _post(_client(tmp_path), Origin=ORIGIN)
    assert "access-control-allow-origin" not in r.headers


def test_preflight_succeeds_and_does_not_count(tmp_path):
    c = _client(tmp_path, allowed_origins=(ORIGIN,), rate_limit_per_hour=1)
    pre = c.options(
        "/extract",
        headers={
            "Origin": ORIGIN,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "x-step2forge-token",
        },
    )
    assert pre.status_code == 200
    assert pre.headers["access-control-allow-origin"] == ORIGIN
    assert _post(c, Origin=ORIGIN).status_code == 200, "the preflight was not a hit"


def test_error_responses_still_carry_the_cors_header(tmp_path):
    c = _client(
        tmp_path,
        allowed_origins=(ORIGIN,),
        rate_limit_per_hour=2,
        max_upload_bytes=1024,
    )
    big = {"file": ("x.stp", b"x" * 4096, "application/step")}
    too_big = _post(c, files=big, Origin=ORIGIN)
    assert too_big.status_code == 413
    assert too_big.headers["access-control-allow-origin"] == ORIGIN
    assert _post(c, Origin=ORIGIN).status_code == 200
    limited = _post(c, Origin=ORIGIN)
    assert limited.status_code == 429
    assert limited.headers["access-control-allow-origin"] == ORIGIN


# ── size cap ───────────────────────────────────────────────────────────


def test_oversize_upload_is_413(tmp_path):
    c = _client(tmp_path, max_upload_bytes=1024)
    r = _post(c, files={"file": ("x.stp", b"x" * 4096, "application/step")})
    assert r.status_code == 413
    detail = r.json()["detail"]
    assert detail["reason"] == "file_too_large"
    assert detail["max_mb"] == 0  # 1024 bytes is below a whole megabyte...
    assert "1 KB" in detail["detail"]  # ...and the sentence does not say "0 MB"
    assert detail["detail"]


def test_the_413_names_the_configured_megabytes(tmp_path):
    c = _client(tmp_path, max_upload_bytes=2 * 1024 * 1024)
    body = b"x" * (3 * 1024 * 1024)
    r = _post(c, files={"file": ("x.stp", body, "application/step")})
    assert r.status_code == 413 and r.json()["detail"]["max_mb"] == 2


def test_oversize_stream_without_content_length_is_413(tmp_path):
    c = _client(tmp_path, max_upload_bytes=1024)

    def chunks():
        yield b"--b\r\nContent-Disposition: form-data; name=file; filename=x.stp\r\n\r\n"
        for _ in range(8):
            yield b"x" * 1024
        yield b"\r\n--b--\r\n"

    r = c.post(
        "/extract",
        content=chunks(),
        headers={"Content-Type": "multipart/form-data; boundary=b"},
    )
    assert r.status_code == 413
    assert r.json()["detail"]["reason"] == "file_too_large"


def test_an_upload_under_the_cap_goes_through(tmp_path):
    assert _post(_client(tmp_path, max_upload_bytes=1024 * 1024)).status_code == 200


def test_no_cap_means_no_limit(tmp_path):
    big = {"file": ("x.stp", b"x" * (3 * 1024 * 1024), "application/step")}
    assert _post(_client(tmp_path), files=big).status_code == 200


def test_the_cap_applies_to_every_upload_endpoint(tmp_path):
    c = _client(tmp_path, max_upload_bytes=1024)
    big = {"file": ("x.stp", b"x" * 4096, "application/step")}
    for path in ("/extract", "/features", "/heal"):
        assert _post(c, path, files=big).status_code == 413


# ── rate limit ─────────────────────────────────────────────────────────


def test_third_request_is_429_with_retry_after(tmp_path):
    now = [0.0]
    c = _client(tmp_path, rate_limit_per_hour=2, clock=lambda: now[0])
    assert _post(c).status_code == 200
    now[0] = 10
    assert _post(c, "/features").status_code in (200, 422)
    r = _post(c, "/heal")
    assert r.status_code == 429, "the three endpoints share one count"
    detail = r.json()["detail"]
    assert detail["reason"] == "rate_limited"
    assert detail["retry_after_s"] == 3590
    assert r.headers["retry-after"] == "3590"
    assert c.get("/health").status_code == 200


def test_the_window_passes_and_the_visitor_is_served_again(tmp_path):
    now = [0.0]
    c = _client(tmp_path, rate_limit_per_hour=1, clock=lambda: now[0])
    assert _post(c).status_code == 200
    assert _post(c).status_code == 429
    now[0] = 3601
    assert _post(c).status_code == 200


def test_health_is_never_limited(tmp_path):
    c = _client(tmp_path, rate_limit_per_hour=1, max_upload_bytes=1)
    assert all(c.get("/health").status_code == 200 for _ in range(5))


def test_forged_forwarded_for_shares_the_count(tmp_path):
    c = _client(tmp_path, rate_limit_per_hour=1, trusted_proxy_hops=1)
    first = _post(c, **{"X-Forwarded-For": "9.9.9.1, 203.0.113.9"})
    second = _post(c, **{"X-Forwarded-For": "9.9.9.2, 203.0.113.9"})
    other = _post(c, **{"X-Forwarded-For": "9.9.9.1, 203.0.113.10"})
    assert (first.status_code, second.status_code, other.status_code) == (200, 429, 200)


def test_without_trusted_hops_the_header_is_not_a_way_to_dodge_the_limit(tmp_path):
    c = _client(tmp_path, rate_limit_per_hour=1)
    assert _post(c, **{"X-Forwarded-For": "1.1.1.1"}).status_code == 200
    assert _post(c, **{"X-Forwarded-For": "2.2.2.2"}).status_code == 429


def test_an_oversize_upload_still_counts_as_a_hit(tmp_path):
    """Rate limiting comes before the cap: a visitor who keeps sending oversize
    files is still counted and eventually told to wait."""
    c = _client(tmp_path, rate_limit_per_hour=2, max_upload_bytes=1024)
    big = {"file": ("x.stp", b"x" * 4096, "application/step")}
    codes = [_post(c, files=big).status_code for _ in range(3)]
    assert codes == [413, 413, 429]


# ── trusted callers ────────────────────────────────────────────────────


def test_trusted_token_skips_cap_and_rate(tmp_path):
    c = _client(tmp_path, rate_limit_per_hour=1, max_upload_bytes=1024, trusted_token=TOKEN)
    big = {"file": ("x.stp", b"x" * 4096, "application/step")}
    for _ in range(3):
        r = _post(c, files=big, **{"X-Step2forge-Token": TOKEN})
        assert r.status_code == 200
    assert _post(c, files=big, **{"X-Step2forge-Token": "wrong"}).status_code in (
        413,
        429,
    )


def test_an_empty_token_header_is_not_trusted_even_with_no_token_configured(tmp_path):
    c = _client(tmp_path, max_upload_bytes=1024)
    big = {"file": ("x.stp", b"x" * 4096, "application/step")}
    assert _post(c, files=big, **{"X-Step2forge-Token": ""}).status_code == 413


# ── time limit ─────────────────────────────────────────────────────────

_SLOW_THEN_OK = """
    import json, sys, time
    time.sleep(1.5)
    out = sys.argv[sys.argv.index("--json") + 1]
    json.dump({"schema": 1, "unit": "mm"}, open(out, "w"))
"""


def test_an_untrusted_request_uses_the_shorter_time_limit(tmp_path):
    c = _client(tmp_path, _SLOW, public_timeout_s=1, extract_timeout_s=30)
    r = _post(c, Origin=ORIGIN)
    assert r.status_code == 504
    assert r.json()["detail"]["reason"] == "extraction_timeout"
    assert "1s" in r.json()["detail"]["detail"]


def test_an_untrusted_request_without_origin_gets_the_short_limit_too(tmp_path):
    """A script just leaves the Origin header out; it must not buy a longer limit."""
    c = _client(
        tmp_path,
        _SLOW_THEN_OK,
        public_timeout_s=1,
        extract_timeout_s=30,
        trusted_token=TOKEN,
    )
    assert _post(c).status_code == 504


def test_a_trusted_request_keeps_the_long_limit(tmp_path):
    c = _client(
        tmp_path,
        _SLOW_THEN_OK,
        public_timeout_s=1,
        extract_timeout_s=30,
        trusted_token=TOKEN,
    )
    assert _post(c, **{"X-Step2forge-Token": TOKEN}).status_code == 200
    assert _post(c, Origin=ORIGIN, **{"X-Step2forge-Token": TOKEN}).status_code == 200


def test_without_a_public_limit_nobody_is_cut_short(tmp_path):
    c = _client(tmp_path, _SLOW_THEN_OK, extract_timeout_s=30)
    assert _post(c).status_code == 200


# ── enforced before the body is read ───────────────────────────────────


def _drive(app, headers, body_chunks):
    """Call the ASGI app directly; return (status, reads of the body)."""
    reads = []
    sent = []
    chunks = list(body_chunks)

    async def receive():
        reads.append(1)
        if chunks:
            return {
                "type": "http.request",
                "body": chunks.pop(0),
                "more_body": bool(chunks),
            }
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/extract",
        "raw_path": b"/extract",
        "query_string": b"",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers],
        "client": ("198.51.100.7", 1234),
        "server": ("testserver", 80),
    }
    asyncio.run(app(scope, receive, send))
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    return status, len(reads)


def test_a_declared_oversize_body_is_refused_without_reading_it(tmp_path):
    app = svc.create_app(
        Settings(max_upload_bytes=1024),
        extract_cmd=_cmd(tmp_path),
        ops_cmd=_cmd(tmp_path),
    )
    headers = [
        ("content-type", "multipart/form-data; boundary=b"),
        ("content-length", "999999"),
    ]
    assert _drive(app, headers, [b"x" * 10]) == (413, 0)


def test_a_rate_limited_request_is_refused_without_reading_the_body(tmp_path):
    app = svc.create_app(
        Settings(rate_limit_per_hour=1),
        extract_cmd=_cmd(tmp_path),
        ops_cmd=_cmd(tmp_path),
    )
    headers = [
        ("content-type", "multipart/form-data; boundary=b"),
        ("content-length", "5"),
    ]
    _drive(app, headers, [b"12345"])
    assert _drive(app, headers, [b"12345"]) == (429, 0)


# ── root path ──────────────────────────────────────────────────────────


def test_limits_still_apply_when_the_app_is_mounted_under_a_root_path(tmp_path):
    app = svc.create_app(
        Settings(max_upload_bytes=1024, rate_limit_per_hour=2),
        extract_cmd=_cmd(tmp_path),
        ops_cmd=_cmd(tmp_path),
    )
    c = TestClient(app, root_path="/api")
    big = {"file": ("x.stp", b"x" * 4096, "application/step")}
    assert _post(c, files=big).status_code == 413
    assert _post(c).status_code == 200
    assert _post(c).status_code == 429


def test_the_route_path_strips_the_mount_prefix_only_at_a_boundary():
    from step2forge.guard import route_path

    assert route_path({"path": "/api/extract", "root_path": "/api"}) == "/extract"
    assert route_path({"path": "/apix/extract", "root_path": "/api"}) == "/apix/extract"
    assert route_path({"path": "/extract", "root_path": ""}) == "/extract"
    assert route_path({"path": "/extract"}) == "/extract"


# ── forwarded-for lines ────────────────────────────────────────────────


def test_several_forwarded_for_lines_are_joined_in_order(tmp_path):
    """Proxies may add a header line instead of extending one: with one hop the
    last entry of the last line is the trusted proxy's, whatever the client
    put on earlier lines."""
    c = _client(tmp_path, rate_limit_per_hour=1, trusted_proxy_hops=1)
    headers = [("x-forwarded-for", "9.9.9.1"), ("x-forwarded-for", "203.0.113.9")]
    first = c.post("/extract", files=_FILE, headers=headers)
    headers = [("x-forwarded-for", "9.9.9.2"), ("x-forwarded-for", "203.0.113.9")]
    second = c.post("/extract", files=_FILE, headers=headers)
    assert (first.status_code, second.status_code) == (200, 429)


def test_visitors_in_one_ipv6_prefix_share_a_count(tmp_path):
    c = _client(tmp_path, rate_limit_per_hour=1, trusted_proxy_hops=1)
    one = c.post("/extract", files=_FILE, headers={"X-Forwarded-For": "2001:db8:1:2::1"})
    two = c.post("/extract", files=_FILE, headers={"X-Forwarded-For": "2001:db8:1:2::ffff"})
    assert (one.status_code, two.status_code) == (200, 429)


# ── work in flight ─────────────────────────────────────────────────────

_HOLDS = """
    import json, os, sys, time
    where, release = sys.argv[1], sys.argv[2]
    open(os.path.join(where, f"started-{os.getpid()}"), "w").close()
    deadline = time.time() + 60
    while not os.path.exists(release) and time.time() < deadline:
        time.sleep(0.02)
    out = sys.argv[sys.argv.index("--json") + 1]
    json.dump({"schema": 1, "unit": "mm", "unit_source": "declared"}, open(out, "w"))
"""
_FAILS = """
    import sys
    sys.exit(3)
"""


def _holding(tmp_path):
    where = tmp_path / "started"
    where.mkdir()
    release = tmp_path / "release"
    return [*_cmd(tmp_path, _HOLDS), str(where), str(release)], where, release


async def _until(predicate, what):
    for _ in range(1500):
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


def _scenario(app, body):
    """Run ``body(client)`` on one event loop, as under uvicorn."""
    import httpx

    async def run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            return await body(c)

    return asyncio.run(run())


def _held_app(tmp_path, **settings):
    cmd, where, release = _holding(tmp_path)
    app = svc.create_app(Settings(**settings), extract_cmd=cmd, ops_cmd=cmd)
    return app, where, release


def test_a_full_queue_answers_503_busy_before_reading_the_body(tmp_path):
    app, where, release = _held_app(tmp_path, max_concurrent=1, max_queued=1)

    async def body(c):
        held = [asyncio.create_task(c.post("/extract", files=_FILE)) for _ in range(2)]
        await _until(lambda: app.state.service.inflight.total == 2, "two in flight")
        await _until(lambda: len(list(where.iterdir())) == 1, "one running")
        refused = await c.post("/extract", files=_FILE, headers={"Origin": ORIGIN})
        health = await c.get("/health")
        release.write_text("go")
        return refused, health, [r.status_code for r in await asyncio.gather(*held)]

    refused, health, finished = _scenario(app, body)
    assert refused.status_code == 503
    assert refused.json()["detail"] == {
        "reason": "busy",
        "detail": refused.json()["detail"]["detail"],
        "retry_after_s": 15,
    }
    assert refused.headers["retry-after"] == "15"
    assert health.status_code == 200
    assert finished == [200, 200], "the queued request was served in the end"
    assert app.state.service.inflight.total == 0


def test_a_trusted_request_is_never_refused_as_busy(tmp_path):
    app, _where, release = _held_app(tmp_path, max_concurrent=1, max_queued=1, trusted_token=TOKEN)

    async def body(c):
        held = [asyncio.create_task(c.post("/extract", files=_FILE)) for _ in range(2)]
        await _until(lambda: app.state.service.inflight.total == 2, "two in flight")
        trusted = asyncio.create_task(
            c.post("/extract", files=_FILE, headers={"X-Step2forge-Token": TOKEN})
        )
        await _until(lambda: app.state.service.inflight.total == 3, "trusted admitted")
        release.write_text("go")
        return [r.status_code for r in await asyncio.gather(*held, trusted)]

    assert _scenario(app, body) == [200, 200, 200]
    assert app.state.service.inflight.total == 0


def test_one_client_cannot_hold_more_than_its_share(tmp_path):
    app, _where, release = _held_app(
        tmp_path,
        max_concurrent=2,
        max_concurrent_per_client=1,
        trusted_proxy_hops=1,
        rate_limit_per_hour=3,
        allowed_origins=(ORIGIN,),
    )

    def post(c, who):
        return c.post(
            "/extract",
            files=_FILE,
            headers={"X-Forwarded-For": f"203.0.113.{who}", "Origin": ORIGIN},
        )

    async def body(c):
        first = asyncio.create_task(post(c, 1))
        await _until(lambda: app.state.service.inflight.of("203.0.113.1") == 1, "held")
        same = await post(c, 1)
        other = asyncio.create_task(post(c, 2))
        await _until(lambda: app.state.service.inflight.total == 2, "other admitted")
        release.write_text("go")
        done = await asyncio.gather(first, other)
        again = await post(c, 1)
        return same, [r.status_code for r in done], again

    same, done, again = _scenario(app, body)
    assert same.status_code == 429
    assert same.json()["detail"]["reason"] == "too_many_concurrent"
    assert same.json()["detail"]["retry_after_s"] == 15
    assert same.headers["retry-after"] == "15"
    assert same.headers["access-control-allow-origin"] == ORIGIN
    assert done == [200, 200]
    # three allowed hits: first, other, and this one. The refusal was no hit.
    assert again.status_code == 200
    assert app.state.service.inflight.total == 0


def test_a_busy_refusal_does_not_use_up_the_rate_limit(tmp_path):
    app, _where, release = _held_app(
        tmp_path, max_concurrent=1, max_queued=1, rate_limit_per_hour=3
    )

    async def body(c):
        held = [asyncio.create_task(c.post("/extract", files=_FILE)) for _ in range(2)]
        await _until(lambda: app.state.service.inflight.total == 2, "full")
        refused = await c.post("/extract", files=_FILE)
        release.write_text("go")
        await asyncio.gather(*held)
        third = await c.post("/extract", files=_FILE)
        fourth = await c.post("/extract", files=_FILE)
        return refused.status_code, third.status_code, fourth.status_code

    # Two admitted hits, the 503 not a hit, so the third request is the third
    # hit and is served; a fourth is over the limit.
    assert _scenario(app, body) == (503, 200, 429)


def test_counts_return_to_zero_after_a_failed_request(tmp_path):
    app = svc.create_app(
        Settings(max_concurrent_per_client=1),
        extract_cmd=_cmd(tmp_path, _FAILS),
        ops_cmd=_cmd(tmp_path, _FAILS),
    )
    inflight = app.state.service.inflight
    c = TestClient(app)
    assert _post(c).status_code == 422
    assert (inflight.total, inflight.of("testclient")) == (0, 0)
    assert _post(c).status_code == 422, "the failed request left no count behind"


def test_counts_return_to_zero_after_a_cancelled_request(tmp_path):
    app, where, release = _held_app(tmp_path, max_concurrent_per_client=1)
    inflight = app.state.service.inflight

    async def body(c):
        task = asyncio.create_task(c.post("/extract", files=_FILE))
        await _until(lambda: len(list(where.iterdir())) == 1, "child started")
        assert inflight.total == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await _until(lambda: inflight.total == 0, "count released")
        release.write_text("go")

    _scenario(app, body)
    assert inflight.total == 0


def test_counts_return_to_zero_after_an_oversize_refusal(tmp_path):
    app = svc.create_app(
        Settings(max_upload_bytes=1024),
        extract_cmd=_cmd(tmp_path),
        ops_cmd=_cmd(tmp_path),
    )
    c = TestClient(app)
    big = {"file": ("x.stp", b"x" * 4096, "application/step")}
    assert _post(c, files=big).status_code == 413
    assert app.state.service.inflight.total == 0


# ── one time limit per request ─────────────────────────────────────────

_DECLARES_MM = (
    b"ISO-10303-21;\nDATA;\n"
    b"#1=(LENGTH_UNIT()NAMED_UNIT(*)SI_UNIT(.MILLI.,.METRE.));\n"
    b"ENDSEC;\nEND-ISO-10303-21;\n"
)


def test_a_size_is_described_in_a_sensible_unit():
    from step2forge.guard import describe_bytes

    assert describe_bytes(100 * 1024 * 1024) == "100 MB"
    assert describe_bytes(1536 * 1024) == "1.5 MB"
    assert describe_bytes(512 * 1024) == "512 KB"
    assert describe_bytes(10) == "1 KB"


def test_time_left_is_what_the_limit_has_not_used():
    assert svc.time_left(100.0, 10, "extraction", now=103.0) == pytest.approx(7.0)
    assert svc.time_left(100.0, 10, "extraction", now=109.99) == svc.MIN_CHILD_S


def test_nothing_left_is_the_endpoints_504():
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as err:
        svc.time_left(100.0, 10, "features", now=110.0)
    assert err.value.status_code == 504
    assert err.value.detail["reason"] == "features_timeout"
    assert "10s" in err.value.detail["detail"]


def test_with_no_time_left_no_child_is_started(tmp_path):
    marker = tmp_path / "ran"
    body = f"""
        import json, sys
        open({str(marker)!r}, "w").close()
        out = sys.argv[sys.argv.index("--json") + 1]
        json.dump({{"schema": 1}}, open(out, "w"))
    """
    state = svc.ServiceState(Settings(), ops_cmd=_cmd(tmp_path, body))
    import io

    from fastapi import HTTPException, UploadFile

    with pytest.raises(HTTPException) as err:
        asyncio.run(
            svc.run_op(
                "features",
                UploadFile(file=io.BytesIO(b"ISO-"), filename="x.stp"),
                unit="auto",
                basis="",
                extra=[],
                state=state,
                timeout_s=0,
            )
        )
    assert err.value.status_code == 504
    assert not marker.exists()


def test_the_declared_unit_is_read_under_the_scan_budget(tmp_path, monkeypatch):
    c = _client(tmp_path)
    files = {"file": ("x.stp", _DECLARES_MM, "application/step")}
    assert c.post("/extract", files=files).json()["declared_unit"] == "mm"
    monkeypatch.setattr(svc, "SCAN_BUDGET_S", 0.0)
    r = c.post("/extract", files=files)
    assert r.status_code == 200, "a scan that ran out of budget still answers"
    assert r.json()["declared_unit"] is None


def test_the_scan_and_the_child_share_one_time_limit(tmp_path):
    """The scan of a statement-heavy upload takes a good part of a 2 s limit;
    the child then gets only what is left, so the request ends near the limit,
    not at scan time plus the full limit."""
    import time

    heavy = b"LENGTH_UNIT;" * (3 * 1024 * 1024 // 12)
    c = _client(tmp_path, _SLOW, public_timeout_s=2, extract_timeout_s=30)
    start = time.monotonic()
    r = c.post("/extract", files={"file": ("x.stp", heavy, "application/step")})
    took = time.monotonic() - start
    assert r.status_code == 504
    assert "2s" in r.json()["detail"]["detail"]
    assert took < 2 + 1.5, f"the request took {took:.1f}s against a 2 s limit"
