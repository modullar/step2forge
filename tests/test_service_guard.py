"""The guard's newer duties: trusted-only paths, the upload deadline, the error
shapes the framework's own errors take, and one log line per request.

Driven at the ASGI level where what matters is what is read and sent (bytes
read from the body, the exact response messages), and over HTTP otherwise.
The reading command is a throwaway script, as in test_service.py.
"""

import asyncio
import logging
import sys
import textwrap

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from test_service_limits import TOKEN  # the one made-up token the tests configure

from step2forge import service as svc
from step2forge.limits import Settings

ORIGIN = "https://example.com"
_OK = """
    import json, sys
    out = sys.argv[sys.argv.index("--json") + 1]
    json.dump({"schema": 1, "unit": "mm", "unit_source": "declared", "parts": []}, open(out, "w"))
"""
_FILE = {"file": ("bracket.step", b"ISO-10303-21;", "application/step")}


def _cmd(tmp_path, body=_OK):
    path = tmp_path / "fake_cli.py"
    path.write_text(textwrap.dedent(body))
    return [sys.executable, str(path)]


def _app(tmp_path, *, trusted_only_paths=(), guarded_paths=(), **settings):
    cmd = _cmd(tmp_path)
    app = svc.create_app(
        Settings(**settings),
        extract_cmd=cmd,
        ops_cmd=cmd,
        trusted_only_paths=trusted_only_paths,
        guarded_paths=guarded_paths,
    )

    @app.api_route("/internal/ping", methods=["GET", "POST"])
    async def ping(request: Request) -> dict:
        body = await request.body()
        return {"in_flight": request.app.state.service.inflight.total, "bytes": len(body)}

    return app


def _drive(app, method, path, headers=(), chunks=(b"",), *, stall=False):
    """Call the ASGI app once; return (messages sent, receive calls made).

    With ``stall`` the body never finishes: after the chunks, ``receive``
    waits for ever, as a client that stopped sending would leave it.
    """
    sent, reads = [], []
    pending = list(chunks)

    async def receive():
        reads.append(1)
        if pending:
            chunk = pending.pop(0)
            return {"type": "http.request", "body": chunk, "more_body": bool(pending) or stall}
        if stall:
            await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers],
        "client": ("198.51.100.7", 1234),
        "server": ("testserver", 80),
    }
    asyncio.run(app(scope, receive, send))
    return sent, len(reads)


# ── trusted-only paths ─────────────────────────────────────────────────


@pytest.mark.parametrize("method", ["GET", "POST", "OPTIONS", "HEAD"])
@pytest.mark.parametrize("origins", [(), (ORIGIN,)])
def test_an_untrusted_request_to_a_trusted_only_path_is_exactly_not_found(
    tmp_path, method, origins
):
    app = _app(
        tmp_path,
        trusted_only_paths=("/internal/ping",),
        trusted_token=TOKEN,
        allowed_origins=origins,
    )
    headers = [("origin", ORIGIN), ("content-length", "5")]
    hidden, reads = _drive(app, method, "/internal/ping", headers, [b"hello"])
    missing, _ = _drive(app, method, "/no/such/path", headers, [b"hello"])
    assert hidden == missing
    assert hidden[0]["status"] == 404
    assert reads == 0, "the body of a hidden path is never read"


@pytest.mark.parametrize("path", ["/internal/ping/", "/internal/ping"])
def test_a_trailing_slash_does_not_reveal_a_trusted_only_path(tmp_path, path):
    app = _app(tmp_path, trusted_only_paths=("/internal/ping",), trusted_token=TOKEN)
    hidden, _ = _drive(app, "GET", path)
    missing, _ = _drive(app, "GET", "/no/such/path")
    assert hidden == missing


def test_a_trusted_request_reaches_the_route_counted_in_flight(tmp_path):
    app = _app(tmp_path, trusted_only_paths=("/internal/ping",), trusted_token=TOKEN)
    c = TestClient(app)
    resp = c.post("/internal/ping", content=b"x" * 10, headers={"X-Step2forge-Token": TOKEN})
    assert resp.status_code == 200
    assert resp.json() == {"in_flight": 1, "bytes": 10}
    assert app.state.service.inflight.total == 0


def test_a_trusted_request_skips_the_public_limits_on_a_trusted_only_path(tmp_path):
    app = _app(
        tmp_path,
        trusted_only_paths=("/internal/ping",),
        trusted_token=TOKEN,
        max_upload_bytes=4,
        rate_limit_per_hour=1,
    )
    c = TestClient(app)
    for _ in range(3):
        resp = c.post("/internal/ping", content=b"x" * 100, headers={"X-Step2forge-Token": TOKEN})
        assert resp.status_code == 200


def test_with_no_token_configured_a_trusted_only_path_is_not_found_for_everyone(tmp_path):
    c = TestClient(_app(tmp_path, trusted_only_paths=("/internal/ping",)))
    for headers in ({}, {"X-Step2forge-Token": ""}, {"X-Step2forge-Token": "guess"}):
        resp = c.get("/internal/ping", headers=headers)
        assert (resp.status_code, resp.json()) == (404, {"detail": "Not Found"})


def test_a_path_without_the_seam_is_served_to_anyone(tmp_path):
    """The route exists and nobody named it trusted-only: it is public."""
    c = TestClient(_app(tmp_path, trusted_token=TOKEN))
    assert c.get("/internal/ping").status_code == 200


def test_a_trusted_only_prefix_hides_every_path_under_it(tmp_path):
    app = _app(tmp_path, trusted_only_paths=("/internal/",), trusted_token=TOKEN)
    hidden, _ = _drive(app, "GET", "/internal/ping")
    missing, _ = _drive(app, "GET", "/no/such/path")
    assert hidden == missing
    c = TestClient(app)
    assert c.get("/internal/ping", headers={"X-Step2forge-Token": TOKEN}).status_code == 200


def test_an_added_guarded_path_gets_the_public_limits(tmp_path):
    c = TestClient(_app(tmp_path, guarded_paths=("/internal/ping",), max_upload_bytes=4))
    resp = c.post("/internal/ping", content=b"x" * 100)
    assert resp.status_code == 413
    assert resp.json()["detail"]["reason"] == "file_too_large"


# ── the upload deadline ────────────────────────────────────────────────


def _multipart(name="x.step", data=b"ISO-10303-21;"):
    boundary = "b0undary"
    body = (
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
            f"Content-Type: application/step\r\n\r\n"
        ).encode()
        + data
        + f"\r\n--{boundary}--\r\n".encode()
    )
    return [("content-type", f"multipart/form-data; boundary={boundary}")], body


def test_an_upload_that_stops_arriving_is_408_and_releases_its_place(tmp_path):
    app = _app(tmp_path, body_timeout_s=1)
    headers, body = _multipart()
    sent, _ = _drive(app, "POST", "/extract", headers, [body[:20]], stall=True)
    starts = [m for m in sent if m["type"] == "http.response.start"]
    assert [m["status"] for m in starts] == [408], "exactly one response"
    payload = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    assert b'"reason":"upload_too_slow"' in payload
    assert app.state.service.inflight.total == 0


def test_an_upload_inside_the_deadline_is_served(tmp_path):
    app = _app(tmp_path, body_timeout_s=60)
    headers, body = _multipart()
    sent, _ = _drive(
        app, "POST", "/extract", [*headers, ("content-length", str(len(body)))], [body]
    )
    assert sent[0]["status"] == 200


def test_a_trusted_upload_has_no_deadline(tmp_path):
    """The deadline is a public limit: a trusted caller's slow link is its own."""
    app = _app(tmp_path, body_timeout_s=60, trusted_token=TOKEN)
    headers, body = _multipart()
    half = len(body) // 2
    sent, _ = _drive(
        app,
        "POST",
        "/extract",
        [*headers, ("x-step2forge-token", TOKEN)],
        [body[:half], body[half:]],
    )
    assert sent[0]["status"] == 200


# ── a Content-Length in other scripts' digits ──────────────────────────


def test_a_content_length_of_non_ascii_digits_is_not_taken_as_a_size(tmp_path):
    """``"١٠٠".isdigit()`` is true; it must not reach ``int`` as a length."""
    app = _app(tmp_path, max_upload_bytes=1024)
    headers, body = _multipart()
    sent, _ = _drive(app, "POST", "/extract", [*headers, ("content-length", "١٠٠٠٠")], [body])
    assert sent[0]["status"] == 200, "read as no declared length, not as 10000 bytes"


# ── error shapes ───────────────────────────────────────────────────────


def test_a_missing_file_field_is_a_422_in_the_services_shape(tmp_path):
    c = TestClient(_app(tmp_path))
    resp = c.post("/extract", data={"unit": "mm"})
    assert resp.status_code == 422
    assert resp.json() == {
        "detail": {"reason": "invalid_request", "detail": "file: Field required"}
    }


def test_a_bad_form_value_is_a_422_in_the_services_shape(tmp_path):
    c = TestClient(_app(tmp_path))
    resp = c.post("/extract", files=_FILE, data={"glb": "perhaps"})
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert detail["reason"] == "invalid_request"
    assert detail["detail"].startswith("glb: ")


def test_too_many_form_fields_is_a_400_in_the_services_shape(tmp_path):
    c = TestClient(_app(tmp_path))
    resp = c.post("/extract", files=_FILE, data={f"f{i}": "x" for i in range(1001)})
    assert resp.status_code == 400
    assert resp.json() == {
        "detail": {
            "reason": "invalid_request",
            "detail": "Too many fields. Maximum number of fields is 1000.",
        }
    }


def test_a_missing_path_and_a_wrong_method_keep_the_frameworks_shape(tmp_path):
    c = TestClient(_app(tmp_path))
    assert (c.get("/nope").status_code, c.get("/nope").json()) == (404, {"detail": "Not Found"})
    resp = c.get("/extract")
    assert (resp.status_code, resp.json()) == (405, {"detail": "Method Not Allowed"})


# ── one log line per request ───────────────────────────────────────────


def _lines(caplog):
    return [r.getMessage() for r in caplog.records if r.name == "step2forge.service"]


def test_each_guarded_request_is_logged_once_without_name_or_address(tmp_path, caplog):
    c = TestClient(_app(tmp_path, rate_limit_per_hour=1))
    with caplog.at_level(logging.INFO, logger="step2forge.service"):
        assert c.post("/features", files=_FILE).status_code == 200
        assert c.post("/features", files=_FILE).status_code == 429
        c.get("/health")
    served, refused = _lines(caplog)
    assert served.startswith("features status=200 bytes=") and " seconds=" in served
    assert refused.startswith("features status=429 bytes=0 ") and "reason=rate_limited" in refused
    for line in (served, refused):
        assert "bracket" not in line and "testclient" not in line
        assert " client=" in line
    assert served.split(" client=")[1] == refused.split(" client=")[1], "one visitor, one key"


def test_a_failed_request_logs_its_reason(tmp_path, caplog):
    c = TestClient(_app(tmp_path))
    with caplog.at_level(logging.INFO, logger="step2forge.service"):
        c.post("/extract", files={"file": ("x.step", b"")})
    (line,) = _lines(caplog)
    assert line.startswith("extract status=422 ") and "reason=extraction_failed" in line


def test_a_trusted_request_is_logged_as_trusted(tmp_path, caplog):
    c = TestClient(_app(tmp_path, trusted_token=TOKEN))
    with caplog.at_level(logging.INFO, logger="step2forge.service"):
        c.post("/heal", files=_FILE, headers={"X-Step2forge-Token": TOKEN})
    (line,) = _lines(caplog)
    assert line.startswith("heal status=200 ") and line.endswith(" trusted")


# ── the size cap counts the multipart framing ──────────────────────────

_MB = 1024 * 1024


def test_a_cap_one_megabyte_over_a_file_admits_it_framing_included(tmp_path):
    """The README's deployment advice: ``STEP2FORGE_MAX_UPLOAD_MB=101`` for a
    100 MB file. The framing is a few hundred bytes whatever the file's size,
    so one megabyte of headroom is enough, and none is not."""
    c = TestClient(_app(tmp_path, max_upload_bytes=2 * _MB))
    ok = c.post("/extract", files={"file": ("x.step", b"0" * _MB)})
    assert ok.status_code == 200, ok.text
    over = c.post("/extract", files={"file": ("x.step", b"0" * (2 * _MB))})
    assert over.status_code == 413
