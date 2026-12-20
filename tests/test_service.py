"""HTTP contract of the service, with the reading commands stubbed out.

These run on a plain runner: ``service.py`` never imports pythonocc, it runs the
commands as child processes, so swapping a throwaway script in for that child
exercises the real handlers, the real multipart parsing and the real timeout
reaping without OCCT. The service is told to run the script through the
command prefix it is created with, so every assertion is on an HTTP response.
The ``needs_occt`` tests at the end run the real commands on real models.
"""

import base64
import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from marks import MODELS, needs_model, needs_occt

import step2forge
from step2forge import service as svc

PLATE = MODELS / "flat_blank_plate_in.step"


@pytest.fixture()
def client():
    return TestClient(svc.create_app())


def _stub(tmp_path, body: str) -> list[str]:
    """A command prefix that runs a throwaway script in place of the command."""
    path = tmp_path / "fake_cli.py"
    path.write_text(textwrap.dedent(body))
    return [sys.executable, str(path)]


def _stub_client(tmp_path, body, *, ops=False, settings=None):
    cmd = _stub(tmp_path, body)
    kwargs = {"ops_cmd": cmd} if ops else {"extract_cmd": cmd}
    return TestClient(svc.create_app(settings, **kwargs))


# A stub that honours the extraction contract: `--json <path>` is where the
# payload goes, and it echoes its argv so a test sees what was forwarded.
_WRITES_JSON = """
    import json, sys
    out = sys.argv[sys.argv.index("--json") + 1]
    unit = sys.argv[sys.argv.index("--unit") + 1]
    basis = sys.argv[sys.argv.index("--basis") + 1] if "--basis" in sys.argv else None
    json.dump(
        {
            "schema": 1,
            "source_file": "x.stp",
            "unit": basis or "mm",
            "unit_source": (
                "override" if basis else "declared" if unit == "auto" else "explicit"
            ),
            "argv": sys.argv[1:],
            "rows": [{"level": 0, "component": "Asm", "parent": "", "quantity": 1}],
            "rollup": [{"component": "Asm", "kind": "assembly", "total_qty": 1}],
        },
        open(out, "w"),
    )
    if "--glb" in sys.argv:
        open(sys.argv[sys.argv.index("--glb") + 1], "wb").write(b"glb-bytes")
"""

_STEP = {"file": ("x.stp", b"ISO-10303-21;", "application/step")}
# The smallest STEP text that declares a length unit.
_DECLARES_MM = (
    b"ISO-10303-21;\nDATA;\n"
    b"#1=(LENGTH_UNIT()NAMED_UNIT(*)SI_UNIT(.MILLI.,.METRE.));\n"
    b"ENDSEC;\nEND-ISO-10303-21;\n"
)


def test_health_reports_status_and_version_only(client):
    assert client.get("/health").json() == {"status": "ok", "version": "0.1.0"}
    assert step2forge.__version__ == "0.1.0"


# A command that announces itself, then blocks until released.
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


def _wait_for(predicate, what, seconds=30):
    import time

    deadline = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.02)


def _holding_command(tmp_path):
    where = tmp_path / "started"
    where.mkdir()
    release = tmp_path / "release"
    return [*_stub(tmp_path, _HOLDS), str(where), str(release)], where, release


def test_health_answers_while_every_slot_is_taken(tmp_path):
    """The liveness probe must not queue behind extractions.

    One event loop serves every request here, as under uvicorn: the slots are
    shared between requests, so separate TestClient threads would not do.
    """
    import asyncio

    import httpx

    cmd, where, release = _holding_command(tmp_path)
    app = svc.create_app(svc.Settings(max_concurrent=2, extract_timeout_s=120), extract_cmd=cmd)

    async def scenario():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            posts = [
                asyncio.create_task(c.post("/extract", files=_STEP))
                for _ in range(3)  # one more than there are slots
            ]
            try:
                for _ in range(1500):
                    if len(list(where.iterdir())) == 2:
                        break
                    await asyncio.sleep(0.02)
                assert len(list(where.iterdir())) == 2, "both slots should be held"
                health = await c.get("/health")
                assert health.status_code == 200
                assert len(list(where.iterdir())) == 2, "the third is still queued"
            finally:
                release.write_text("go")
            return [r.status_code for r in await asyncio.gather(*posts)]

    assert asyncio.run(scenario()) == [200, 200, 200]


def test_a_cancelled_request_kills_its_child(tmp_path):
    """A client that disconnects must not leave a kernel process running."""
    import asyncio
    import os

    cmd, where, release = _holding_command(tmp_path)

    async def scenario():
        task = asyncio.create_task(
            svc._spawn(
                cmd + ["--json", str(tmp_path / "o")],
                timeout_s=120,
                stderr_path=tmp_path / "stderr.txt",
            )
        )
        for _ in range(1500):
            if list(where.iterdir()):
                break
            await asyncio.sleep(0.02)
        (sentinel,) = where.iterdir()
        pid = int(sentinel.name.split("-")[1])
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return pid

    pid = asyncio.run(scenario())
    try:
        os.kill(pid, 0)
        alive = True
    except ProcessLookupError:
        alive = False
    release.write_text("go")
    assert not alive, "the child was still running after the request was cancelled"


# The framework's own API description routes are served too, as FastAPI does
# by default; nothing else is.
FRAMEWORK_ROUTES = {"/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"}
SERVICE_ROUTES = {"/health", "/extract", "/features", "/heal"}


def test_the_service_serves_exactly_its_four_endpoints(client):
    paths = {route.path for route in client.app.routes}
    assert paths - FRAMEWORK_ROUTES == SERVICE_ROUTES
    assert set(client.get("/openapi.json").json()["paths"]) == SERVICE_ROUTES


# A command that fails, naming the file it was given the way a reader does.
_FAILS_NAMING_ITS_INPUT = """
    import sys
    given = next(a for a in sys.argv if a.endswith(".step"))
    sys.stderr.write(f"ERROR: STEP read failed (status=3) for: {given}\\n")
    sys.exit(1)
"""


@pytest.mark.parametrize("path", ["/extract", "/features"])
def test_a_failure_names_the_file_but_not_the_servers_directory(tmp_path, path):
    client = _stub_client(tmp_path, _FAILS_NAMING_ITS_INPUT, ops=path != "/extract")
    resp = client.post(path, files={"file": ("bracket.step", b"ISO-10303-21;")})
    assert resp.status_code == 422
    detail = resp.json()["detail"]["detail"]
    assert detail.endswith("for: bracket.step")
    assert tempfile.gettempdir() not in detail and "step-" not in detail


def test_empty_upload_is_a_named_422(client):
    resp = client.post("/extract", files={"file": ("x.stp", b"", "application/step")})
    assert resp.status_code == 422
    assert resp.json()["detail"]["reason"] == "extraction_failed"


def test_successful_extraction_returns_the_payload(tmp_path):
    c = _stub_client(tmp_path, _WRITES_JSON)
    resp = c.post("/extract", files=_STEP)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["schema"] == 1
    assert body["unit"] == "mm"
    assert body["unit_source"] == "declared"
    assert body["extraction"]["rows"]
    assert "glb_b64" not in body, "not requested, so not paid for"


def test_glb_is_returned_base64_when_asked(tmp_path):
    c = _stub_client(tmp_path, _WRITES_JSON)
    resp = c.post("/extract", files=_STEP, data={"glb": "true"})
    assert base64.b64decode(resp.json()["glb_b64"]) == b"glb-bytes"


def test_explicit_unit_is_passed_through(tmp_path):
    c = _stub_client(tmp_path, _WRITES_JSON)
    assert c.post("/extract", files=_STEP, data={"unit": "in"}).json()["unit_source"] == "explicit"


def test_a_basis_is_forwarded_and_reported_as_an_override(tmp_path):
    """The form field becomes ``--basis``, and the payload says both what the
    file was read as and what it declares."""
    c = _stub_client(tmp_path, _WRITES_JSON)
    resp = c.post(
        "/extract",
        files={"file": ("x.stp", _DECLARES_MM, "application/step")},
        data={"basis": "cm"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["unit"], body["unit_source"]) == ("cm", "override")
    assert body["declared_unit"] == "mm"


def test_an_empty_basis_is_no_basis(tmp_path):
    """A client may always send the field; empty means "read on the
    declaration", with no ``--basis`` on the command line at all."""
    c = _stub_client(tmp_path, _WRITES_JSON)
    resp = c.post(
        "/extract",
        files={"file": ("x.stp", _DECLARES_MM, "application/step")},
        data={"basis": ""},
    )
    assert resp.status_code == 200, resp.text
    assert "--basis" not in resp.json()["extraction"]["argv"]
    assert resp.json()["unit_source"] == "declared"


def test_the_declared_unit_is_null_for_a_file_declaring_nothing(tmp_path):
    c = _stub_client(tmp_path, _WRITES_JSON)
    resp = c.post("/extract", files=_STEP)
    assert resp.status_code == 200, resp.text
    assert resp.json()["declared_unit"] is None


def test_a_crashing_extractor_is_a_422_not_a_500(tmp_path):
    """The isolation contract: the kernel aborting the child must never take
    the service down, and the caller gets a typed reason."""
    c = _stub_client(
        tmp_path,
        """
        import sys
        sys.stderr.write("Segmentation fault in RWGltf\\n")
        sys.exit(-11)
        """,
    )
    resp = c.post("/extract", files=_STEP)
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert detail["reason"] == "extraction_failed"
    assert "Segmentation fault" in detail["detail"]


def test_a_nonzero_exit_without_json_is_a_422_with_the_stderr(tmp_path):
    c = _stub_client(
        tmp_path,
        """
        import sys
        sys.stderr.write("ERROR: no STEP data\\n")
        sys.exit(2)
        """,
    )
    resp = c.post("/extract", files=_STEP)
    assert resp.status_code == 422
    assert resp.json()["detail"]["reason"] == "extraction_failed"
    assert "rc=2" in resp.json()["detail"]["detail"]


def test_invalid_json_from_the_extractor_is_a_422(tmp_path):
    c = _stub_client(
        tmp_path,
        """
        import sys
        open(sys.argv[sys.argv.index("--json") + 1], "w").write("{not json")
        """,
    )
    resp = c.post("/extract", files=_STEP)
    assert resp.status_code == 422
    assert "invalid JSON" in resp.json()["detail"]["detail"]


def test_json_that_is_not_an_object_is_a_422(tmp_path):
    c = _stub_client(
        tmp_path,
        """
        import sys
        open(sys.argv[sys.argv.index("--json") + 1], "w").write("[]")
        """,
    )
    resp = c.post("/extract", files=_STEP)
    assert resp.status_code == 422
    assert resp.json()["detail"]["reason"] == "extraction_failed"


def test_a_hanging_extractor_is_reaped_and_reported_504(tmp_path):
    c = _stub_client(
        tmp_path,
        "import time\ntime.sleep(30)\n",
        settings=svc.Settings(extract_timeout_s=1),
    )
    resp = c.post("/extract", files=_STEP)
    assert resp.status_code == 504
    assert resp.json()["detail"]["reason"] == "extraction_timeout"


def test_a_traversal_filename_cannot_escape_the_workdir(tmp_path):
    """Filenames are client-supplied; only a plain name may reach the disk."""
    c = _stub_client(tmp_path, _WRITES_JSON)
    resp = c.post(
        "/extract",
        files={"file": ("../../etc/passwd.stp", b"ISO-", "application/step")},
    )
    assert resp.status_code == 200
    step = Path(resp.json()["extraction"]["argv"][0])
    assert step.name == "passwd.stp"
    assert step.parent.name == "upload"
    request_dir = step.parent.parent
    assert request_dir.name.startswith("step-extract-")
    assert request_dir.parent == Path(tempfile.gettempdir()).resolve() or (
        request_dir.parent == Path(tempfile.gettempdir())
    )


@pytest.mark.parametrize(
    "name", ["..", "a/..", ".", "x" * 300 + ".stp", "bad\x00name.step", "/etc/passwd"]
)
@pytest.mark.parametrize("path", ["/extract", "/features"])
def test_awkward_filenames_never_give_a_500(tmp_path, monkeypatch, name, path):
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    monkeypatch.setenv("TMPDIR", str(sandbox))
    monkeypatch.setattr(tempfile, "tempdir", None)
    c = _stub_client(
        tmp_path,
        _WRITES_JSON if path == "/extract" else _OPS_OK,
        ops=path != "/extract",
    )
    resp = c.post(path, files={"file": (name, b"ISO-", "application/step")})
    assert resp.status_code < 500, resp.text
    assert resp.status_code == 200, resp.text
    assert list(sandbox.iterdir()) == [], "nothing is kept after the response"
    assert not (tmp_path / "etc").exists()


# ── the file name rule ─────────────────────────────────────────────────


@pytest.mark.parametrize("name", [None, "", ".", "..", "a/..", "a\\..", "bad\x00.step"])
def test_safe_upload_name_falls_back_for_unusable_names(name):
    assert svc.safe_upload_name(name) == "upload.step"


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("../../x.step", "x.step"),
        ("/etc/passwd", "passwd"),
        ("C:\\dir\\part.stp", "part.stp"),
        ("Bracket v2.STEP", "Bracket v2.STEP"),
    ],
)
def test_safe_upload_name_keeps_the_basename(name, expected):
    assert svc.safe_upload_name(name) == expected


def test_safe_upload_name_caps_length_and_keeps_the_suffix():
    out = svc.safe_upload_name("n" * 300 + ".stp")
    assert len(out.encode()) <= svc.MAX_NAME_BYTES and out.endswith(".stp")
    assert svc.safe_upload_name("n" * 300).startswith("nnn")


def test_a_long_non_ascii_name_is_cut_in_bytes_not_characters():
    """A filesystem allows 255 bytes, so 150 three-byte characters must be cut
    too, on a character boundary, with the suffix kept."""
    out = svc.safe_upload_name("零" * 150 + ".step")
    assert len(out.encode("utf-8")) <= svc.MAX_NAME_BYTES
    assert out.endswith(".step") and set(out[: -len(".step")]) == {"零"}


@pytest.mark.parametrize("path", ["/extract", "/features"])
def test_a_long_non_ascii_name_is_accepted(tmp_path, path):
    c = _stub_client(
        tmp_path, _WRITES_JSON if path == "/extract" else _OPS_OK, ops=path != "/extract"
    )
    resp = c.post(path, files={"file": ("零" * 150 + ".step", b"ISO-", "application/step")})
    assert resp.status_code == 200, resp.text


def test_the_default_commands_are_module_invocations():
    state = svc.create_app().state.service
    assert state.extract_cmd == [sys.executable, "-m", "step2forge.step_bom"]
    assert state.ops_cmd is None


def test_settings_default_and_read_the_environment(monkeypatch):
    assert svc.Settings() == svc.Settings(extract_timeout_s=240, max_concurrent=2)
    monkeypatch.setenv("EXTRACT_TIMEOUT_S", "7")
    monkeypatch.setenv("MAX_CONCURRENT_EXTRACTIONS", "3")
    assert svc.Settings.from_env() == svc.Settings(7, 3)


def test_concurrency_is_bounded_and_not_shared_between_apps():
    """Each request forks a kernel read; unbounded concurrency is an
    out-of-memory kill that drops every in-flight upload, not just the greedy
    one. Two apps in one process each have their own slots."""
    a = svc.create_app(svc.Settings(max_concurrent=1)).state.service
    b = svc.create_app().state.service
    assert (a.slots._value, b.slots._value) == (1, 2)
    assert a.slots is not b.slots


# ── /features and /heal ────────────────────────────────────────────────

# A stand-in for the ops command: echoes its argv into the payload.
_OPS_OK = """
    import json, sys
    out = sys.argv[sys.argv.index("--json") + 1]
    json.dump({"schema": 1, "unit": "mm", "unit_source": "declared",
               "command": sys.argv[1], "argv": sys.argv[2:]}, open(out, "w"))
"""
_OPS_REFUSES = """
    import json, sys
    out = sys.argv[sys.argv.index("--json") + 1]
    json.dump({"refusal": {"code": "multi_solid_leaf", "detail": "the part holds 2 solids"}},
              open(out, "w"))
    sys.exit(3)
"""
_OPS_CRASHES = """
    import os, sys
    # os._exit skips the interpreter's flush, and a piped stderr is buffered
    # on some Pythons: flush, or the message the service relays never arrives.
    sys.stderr.write("Segmentation fault in BRepOffset")
    sys.stderr.flush()
    os._exit(139)
"""
_ENDPOINTS = ["/features", "/heal"]


@pytest.mark.parametrize("path", _ENDPOINTS)
def test_an_op_returns_the_command_payload_with_the_declared_unit(tmp_path, path):
    c = _stub_client(tmp_path, _OPS_OK, ops=True)
    resp = c.post(path, files=_STEP)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["command"] == path.strip("/")
    assert body["unit"] == "mm"
    assert "declared_unit" in body


def test_features_for_one_part_forwards_it_and_none_means_every_part(tmp_path):
    c = _stub_client(tmp_path, _OPS_OK, ops=True)
    one = c.post("/features", files=_STEP, data={"part": "Tail Cap"}).json()["argv"]
    every = c.post("/features", files=_STEP, data={"basis": "in"}).json()["argv"]
    assert one[one.index("--part") + 1] == "Tail Cap"
    assert "--part" not in every
    assert every[every.index("--basis") + 1] == "in"


@pytest.mark.parametrize("path", _ENDPOINTS)
def test_a_refusal_is_the_failed_reason_with_the_refusal(tmp_path, path):
    c = _stub_client(tmp_path, _OPS_REFUSES, ops=True)
    resp = c.post(path, files=_STEP, data={"part": "Nope"})
    assert resp.status_code == 422
    assert resp.json()["detail"] == {
        "reason": f"{path.strip('/')}_failed",
        "detail": "multi_solid_leaf: the part holds 2 solids",
        "refusal": {"code": "multi_solid_leaf", "detail": "the part holds 2 solids"},
    }


@pytest.mark.parametrize("path", _ENDPOINTS)
def test_a_crashing_op_is_a_422_naming_the_op(tmp_path, path):
    c = _stub_client(tmp_path, _OPS_CRASHES, ops=True)
    resp = c.post(path, files=_STEP)
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert detail["reason"] == f"{path.strip('/')}_failed"
    assert "Segmentation fault" in detail["detail"]


@pytest.mark.parametrize("path", _ENDPOINTS)
def test_a_hanging_op_is_reaped_and_reported_504(tmp_path, path):
    c = _stub_client(
        tmp_path,
        "import time\ntime.sleep(30)\n",
        ops=True,
        settings=svc.Settings(extract_timeout_s=1),
    )
    resp = c.post(path, files=_STEP)
    assert resp.status_code == 504
    assert resp.json()["detail"]["reason"] == f"{path.strip('/')}_timeout"


@pytest.mark.parametrize("path", _ENDPOINTS)
def test_an_empty_upload_is_a_named_422_on_every_op(client, path):
    resp = client.post(path, files={"file": ("x.stp", b"", "application/step")})
    assert resp.status_code == 422
    assert resp.json()["detail"]["reason"] == f"{path.strip('/')}_failed"


# ── run_op, the entry point for a caller's own commands ────────────────────


def _run(coro):
    import asyncio

    return asyncio.run(coro)


def _upload(content: bytes = b"ISO-", filename: str = "x.stp"):
    import io

    from fastapi import UploadFile

    return UploadFile(file=io.BytesIO(content), filename=filename)


def _state(tmp_path, body):
    return svc.ServiceState(svc.Settings(), ops_cmd=_stub(tmp_path, body))


def test_run_op_answers_a_refusal_under_the_reason_it_is_given(tmp_path):
    from fastapi import HTTPException

    state = _state(tmp_path, _OPS_REFUSES)
    with pytest.raises(HTTPException) as err:
        _run(
            svc.run_op(
                "mine",
                _upload(),
                unit="auto",
                basis="",
                extra=[],
                state=state,
                refused_reason="mine_refused",
            )
        )
    assert err.value.status_code == 422
    assert err.value.detail == {
        "reason": "mine_refused",
        "refusal": {"code": "multi_solid_leaf", "detail": "the part holds 2 solids"},
    }


def test_run_op_can_hand_the_command_a_workdir(tmp_path):
    state = _state(tmp_path, _OPS_OK)
    kwargs = {
        "unit": "auto",
        "basis": "",
        "extra": [],
        "state": state,
    }
    plain = _run(svc.run_op("mine", _upload(), **kwargs))["argv"]
    with_dir = _run(svc.run_op("mine", _upload(), workdir_arg=True, **kwargs))["argv"]
    assert "--workdir" not in plain
    assert with_dir[with_dir.index("--workdir") + 1].endswith("out")


def test_run_op_streams_the_upload_and_refuses_an_empty_one(tmp_path):
    from fastapi import HTTPException

    state = _state(tmp_path, _OPS_OK)
    with pytest.raises(HTTPException) as err:
        _run(svc.run_op("mine", _upload(b""), unit="auto", basis="", extra=[], state=state))
    assert err.value.status_code == 422
    assert err.value.detail["reason"] == "mine_failed"


def test_an_explicit_zero_time_limit_is_not_treated_as_unset(tmp_path):
    from fastapi import HTTPException

    state = svc.ServiceState(
        svc.Settings(extract_timeout_s=30),
        ops_cmd=_stub(tmp_path, "import time\ntime.sleep(5)\n"),
    )
    with pytest.raises(HTTPException) as err:
        _run(
            svc.run_op(
                "mine",
                _upload(),
                unit="auto",
                basis="",
                extra=[],
                state=state,
                timeout_s=0,
            )
        )
    assert err.value.status_code == 504


# ── the real kernel ────────────────────────────────────────────────────


@needs_occt
def test_a_file_that_is_not_step_is_a_named_422(client):
    r = client.post("/extract", files={"file": ("photo.step", b"\x89PNG\r\n\x1a\n" + b"0" * 64)})
    assert r.status_code == 422 and r.json()["detail"]["reason"] == "extraction_failed"
    assert r.json()["detail"]["detail"].strip()
    assert "photo.step" in r.text and tempfile.gettempdir() not in r.text


@needs_occt
@needs_model(PLATE)
def test_client_filename_cannot_leave_the_workdir(client, tmp_path, monkeypatch):
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(tempfile, "tempdir", None)  # re-read TMPDIR
    data = PLATE.read_bytes()
    r = client.post("/extract", files={"file": ("../../escaped.step", data)})
    assert r.status_code == 200
    assert not (tmp_path.parent / "escaped.step").exists()
    assert list(tmp_path.iterdir()) == [], "nothing is kept after the response"


@needs_occt
@needs_model(PLATE)
def test_extract_returns_the_cli_extraction_and_a_glb(client):
    data = PLATE.read_bytes()
    body = client.post(
        "/extract", files={"file": ("plate.step", data)}, data={"glb": "true"}
    ).json()
    assert body["schema"] == 1 and body["unit"] == "in" and body["extraction"]["rows"]
    assert base64.b64decode(body["glb_b64"])[:4] == b"glTF"
    # The upload is stored in a subdirectory of its own; the file is still
    # reported under the name the client gave it.
    assert body["extraction"]["source_file"] == "plate.step"


@needs_occt
@needs_model(PLATE)
@pytest.mark.parametrize("path", _ENDPOINTS)
def test_the_real_ops_answer_over_http(client, path):
    body = client.post(path, files={"file": ("plate.step", PLATE.read_bytes())}).json()
    assert body["schema"] == 1 and body["unit"] == "in" and body["parts"]
    assert body["declared_unit"] == "in"


# The reader's worst case found so far: 249 KB of unterminated statements
# drove an unbounded child past 3 GB in under 4 s.
def _malformed_step(lines: int) -> bytes:
    head = (
        "ISO-10303-21;\nHEADER;\nFILE_DESCRIPTION((''),'2;1');\n"
        "FILE_NAME('x','',(''),(''),'','','');\nFILE_SCHEMA(('AUTOMOTIVE_DESIGN'));\n"
        "ENDSEC;\nDATA;\n"
    )
    body = "".join(f"#{i}=FOO(;\n" for i in range(1, lines + 1))
    return (head + body + "ENDSEC;\nEND-ISO-10303-21;\n").encode()


LARGEST_MODEL = max(MODELS.glob("*.st*p"), key=lambda p: p.stat().st_size)


@needs_occt
def test_a_file_that_explodes_in_memory_is_refused_quickly_under_the_ceiling():
    import time

    c = TestClient(svc.create_app(svc.Settings(child_memory_mb=1536)))
    started = time.monotonic()
    r = c.post("/extract", files={"file": ("bomb.step", _malformed_step(20_000))})
    assert r.status_code == 422, r.text
    assert "out of memory (limit 1536 MB)" in r.json()["detail"]["detail"]
    assert time.monotonic() - started < 30
    assert c.get("/health").status_code == 200


@needs_occt
def test_the_largest_sample_model_extracts_with_a_glb_under_the_ceiling():
    c = TestClient(svc.create_app(svc.Settings(child_memory_mb=1536)))
    r = c.post(
        "/extract",
        files={"file": (LARGEST_MODEL.name, LARGEST_MODEL.read_bytes())},
        data={"glb": "true"},
    )
    assert r.status_code == 200, r.text
    assert base64.b64decode(r.json()["glb_b64"])[:4] == b"glTF"


def test_the_server_entry_point_builds_from_the_environment_and_logs_to_stderr():
    """``uvicorn step2forge.service:app`` looks ``app`` up once; importing the
    module never builds it, so a bad variable fails only at that lookup."""
    script = (
        "import logging, step2forge.service as s\n"
        "assert s._app is None\n"
        "app = s.app\n"
        "assert s.app is app and app.state.service.settings.max_concurrent == 3\n"
        "logging.getLogger('step2forge.service').info('extract status=200')\n"
    )
    env = {**os.environ, "MAX_CONCURRENT_EXTRACTIONS": "3"}
    done = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert "step2forge.service extract status=200" in done.stderr
    bad = {**os.environ, "STEP2FORGE_MAX_QUEUED": "many"}
    imported = subprocess.run(
        [sys.executable, "-c", "import step2forge.service"], env=bad, capture_output=True
    )
    assert imported.returncode == 0
    looked_up = subprocess.run(
        [sys.executable, "-c", "import step2forge.service as s; s.app"],
        env=bad,
        capture_output=True,
        text=True,
    )
    assert looked_up.returncode != 0 and "STEP2FORGE_MAX_QUEUED" in looked_up.stderr
