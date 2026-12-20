"""What a child process can and cannot do to the service, with the commands stubbed.

A child may run out of memory, crash after writing a file, print without end,
or be handed an upload named like one of its outputs; in every case the
request gets the endpoint's 422 and the service goes on serving. Throwaway
scripts stand in for the reading commands, as in test_service.py.
"""

import base64
import sys
import textwrap

import pytest
from fastapi.testclient import TestClient
from test_service_limits import TOKEN  # the one made-up token the tests configure

from step2forge import service as svc
from step2forge.limits import Settings

_LINUX = sys.platform.startswith("linux")
needs_linux = pytest.mark.skipif(not _LINUX, reason="RLIMIT_AS is enforced on Linux only")


def _cmd(tmp_path, body, name="fake_cli.py"):
    path = tmp_path / name
    path.write_text(textwrap.dedent(body))
    return [sys.executable, str(path)]


def _client(tmp_path, body, **settings):
    cmd = _cmd(tmp_path, body)
    app = svc.create_app(Settings(**settings), extract_cmd=cmd, ops_cmd=cmd)
    return TestClient(app)


_OK = """
    import json, sys
    out = sys.argv[sys.argv.index("--json") + 1]
    json.dump({"schema": 1, "unit": "mm", "unit_source": "declared", "parts": []}, open(out, "w"))
"""

# ── the memory ceiling ─────────────────────────────────────────────────

_ALLOCATES = """
    import sys
    if "--json" in sys.argv:
        hog = bytearray(1024 * 1024 * 1024)  # 1 GB, far past the ceiling below
"""


@needs_linux
@pytest.mark.parametrize("path", ["/extract", "/features", "/heal"])
def test_a_child_past_the_memory_ceiling_is_a_422_and_the_service_survives(tmp_path, path):
    c = _client(tmp_path, _ALLOCATES, child_memory_mb=256)
    resp = c.post(path, files={"file": ("x.step", b"ISO-10303-21;")})
    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    assert detail["reason"] == ("extraction_failed" if path == "/extract" else path[1:] + "_failed")
    assert "ran out of memory (limit 256 MB)" in detail["detail"]
    assert c.get("/health").status_code == 200


@needs_linux
def test_the_same_child_under_no_ceiling_is_not_reported_as_memory(tmp_path):
    c = _client(tmp_path, _ALLOCATES + "    sys.exit(4)\n")
    resp = c.post("/extract", files={"file": ("x.step", b"ISO-10303-21;")})
    assert resp.status_code == 422
    assert "memory" not in resp.json()["detail"]["detail"]
    assert "rc=4" in resp.json()["detail"]["detail"]


_SEGFAULTS = """
    import os, signal
    os.kill(os.getpid(), signal.SIGSEGV)
"""


@needs_linux
def test_a_child_stopped_by_a_signal_under_a_ceiling_says_memory_is_the_likely_cause(tmp_path):
    """An allocation the ceiling refuses inside the CAD kernel ends the child
    with a segmentation fault and no message, so the signal is the evidence."""
    c = _client(tmp_path, _SEGFAULTS, child_memory_mb=512)
    resp = c.post("/extract", files={"file": ("x.step", b"ISO-10303-21;")})
    assert resp.status_code == 422
    assert resp.json()["detail"]["detail"] == (
        "extractor failed: stopped by SIGSEGV, most likely out of memory (limit 512 MB)"
    )


@needs_linux
def test_what_the_child_printed_follows_the_memory_wording():
    assert svc.failure_text(-11, "boom", 512) == (
        "stopped by SIGSEGV, most likely out of memory (limit 512 MB): boom"
    )
    assert svc.failure_text(1, "x MemoryError", 512) == (
        "ran out of memory (limit 512 MB): x MemoryError"
    )


@needs_linux
def test_an_abort_under_a_ceiling_is_not_called_out_of_memory():
    """The kernel aborts on some malformed solids; that is a crash, not memory."""
    assert svc.failure_text(-6, "Standard_Failure", 512) == "rc=-6: Standard_Failure"


@needs_linux
def test_a_child_under_the_ceiling_is_served(tmp_path):
    c = _client(tmp_path, _OK, child_memory_mb=256)
    assert c.post("/features", files={"file": ("x.step", b"ISO-")}).status_code == 200


def test_the_ceiling_is_applied_exactly_where_the_platform_enforces_it(caplog):
    """On Linux the child is wrapped; elsewhere the setting is reported once,
    at start-up, as not applied, and the command runs as it is."""
    assert svc.memory_cap_supported() == _LINUX
    wrapped = svc.capped_command(["prog", "arg"], 64)
    assert (wrapped != ["prog", "arg"]) == _LINUX
    assert wrapped[-2:] == ["prog", "arg"]
    assert svc.capped_command(["prog"], 0) == ["prog"]
    with caplog.at_level("WARNING", logger="step2forge.service"):
        svc.create_app(Settings(child_memory_mb=64))
    not_applied = [r for r in caplog.records if "not applied" in r.getMessage()]
    assert len(not_applied) == (0 if _LINUX else 1)


def test_the_failure_text_without_a_ceiling_is_the_exit_code_and_stderr():
    assert svc.failure_text(-11, "boom", 0) == "rc=-11: boom"
    assert svc.failure_text(1, "Traceback ... MemoryError", 0) == "rc=1: Traceback ... MemoryError"


# ── an upload named like an output is never the output ────────────────

_FAILS_QUIETLY = """
    import sys
    sys.exit(1)
"""
_ATTACKER = b'{"rows": "attacker", "parts": "attacker", "schema": 1}'


@pytest.mark.parametrize(
    ("path", "name"),
    [
        ("/extract", "extraction.json"),
        ("/extract", "model.glb"),
        ("/extract", "stderr.txt"),
        ("/features", "features.json"),
        ("/features", "out"),
        ("/heal", "heal.json"),
        ("/heal", "stderr.txt"),
    ],
)
def test_an_upload_named_like_an_output_is_not_returned_as_one(tmp_path, path, name):
    c = _client(tmp_path, _FAILS_QUIETLY)
    resp = c.post(path, files={"file": (name, _ATTACKER)}, data={"glb": "true"})
    assert resp.status_code == 422, resp.text
    assert "attacker" not in resp.text


_WRITES_THEN_CRASHES = """
    import json, sys
    out = sys.argv[sys.argv.index("--json") + 1]
    json.dump({"schema": 1, "unit": "mm", "unit_source": "declared", "parts": []}, open(out, "w"))
    sys.stderr.write("crashed after writing\\n")
    sys.exit(1)
"""


@pytest.mark.parametrize("path", ["/features", "/heal"])
def test_a_nonzero_exit_is_an_op_failure_even_with_an_output_written(tmp_path, path):
    c = _client(tmp_path, _WRITES_THEN_CRASHES)
    resp = c.post(path, files={"file": ("x.step", b"ISO-")})
    assert resp.status_code == 422
    assert resp.json()["detail"]["detail"].endswith("rc=1: crashed after writing")


# ── what the parent holds of a child's output ──────────────────────────

_NOISY = """
    import sys
    sys.stdout.write("o" * (8 * 1024 * 1024))
    sys.stderr.write(("noise " * 20 + "\\n") * 20000)
    sys.stderr.write("ERROR: the reason that matters\\n")
    sys.exit(1)
"""


@pytest.mark.parametrize("path", ["/extract", "/heal"])
def test_only_the_tail_of_a_childs_stderr_reaches_the_client(tmp_path, path):
    c = _client(tmp_path, _NOISY)
    resp = c.post(path, files={"file": ("x.step", b"ISO-")})
    assert resp.status_code == 422
    detail = resp.json()["detail"]["detail"]
    assert detail.endswith("ERROR: the reason that matters")
    assert "ooo" not in detail and len(detail) < 600


def test_a_bare_request_directory_in_stderr_is_hidden_too(tmp_path):
    workdir = tmp_path / "step-extract-abc"
    text = f"cannot write {workdir}\nread {workdir}/upload/part.step and {workdir}/x.json"
    assert svc._client_text(text, workdir) == "cannot write \nread part.step and x.json"


_WRITES_GLB = """
    import json, sys
    out = sys.argv[sys.argv.index("--json") + 1]
    json.dump({"schema": 1, "unit": "mm", "unit_source": "declared"}, open(out, "w"))
    open(sys.argv[sys.argv.index("--glb") + 1], "wb").write(b"g" * (3 * 1024 * 1024 // 2))
"""


def test_a_glb_over_the_cap_is_left_out_and_the_response_says_so(tmp_path):
    c = _client(tmp_path, _WRITES_GLB, max_glb_mb=1, trusted_token=TOKEN)
    body = c.post("/extract", files={"file": ("x.step", b"ISO-")}, data={"glb": "true"}).json()
    assert "glb_b64" not in body
    assert body["glb_omitted"] == "larger than 1 MB"
    assert body["extraction"]["unit"] == "mm"


def test_a_trusted_caller_gets_a_glb_over_the_cap(tmp_path):
    c = _client(tmp_path, _WRITES_GLB, max_glb_mb=1, trusted_token=TOKEN)
    resp = c.post(
        "/extract",
        files={"file": ("x.step", b"ISO-")},
        data={"glb": "true"},
        headers={"X-Step2forge-Token": TOKEN},
    )
    body = resp.json()
    assert base64.b64decode(body["glb_b64"]) == b"g" * (3 * 1024 * 1024 // 2)
    assert "glb_omitted" not in body


def test_a_glb_under_the_cap_is_returned(tmp_path):
    c = _client(tmp_path, _WRITES_GLB, max_glb_mb=2)
    body = c.post("/extract", files={"file": ("x.step", b"ISO-")}, data={"glb": "true"}).json()
    assert "glb_b64" in body and "glb_omitted" not in body


# ── /extract: the bill of materials stands when only the 3D export failed ──


def test_a_json_written_before_a_crash_is_returned_without_a_glb(tmp_path):
    """The extractor writes its JSON before the best-effort GLB, so a child
    that fails after it still answers with the bill of materials."""
    c = _client(tmp_path, _WRITES_THEN_CRASHES)
    resp = c.post("/extract", files={"file": ("x.step", b"ISO-")}, data={"glb": "true"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["extraction"]["unit"] == "mm"
    assert "glb_b64" not in body
    assert body["glb_omitted"] == "3D export failed"


_WRITES_GLB_THEN_CRASHES = """
    import json, sys
    out = sys.argv[sys.argv.index("--json") + 1]
    json.dump({"schema": 1, "unit": "mm", "unit_source": "declared"}, open(out, "w"))
    open(sys.argv[sys.argv.index("--glb") + 1], "wb").write(b"glTF-trunc")
    sys.exit(-11 & 0xFF)
"""


def test_a_glb_left_by_a_failed_child_is_not_returned(tmp_path):
    c = _client(tmp_path, _WRITES_GLB_THEN_CRASHES)
    body = c.post("/extract", files={"file": ("x.step", b"ISO-")}, data={"glb": "true"}).json()
    assert "glb_b64" not in body and body["glb_omitted"] == "3D export failed"


_WRITES_JSON_ONLY = """
    import json, sys
    out = sys.argv[sys.argv.index("--json") + 1]
    json.dump({"schema": 1, "unit": "mm", "unit_source": "declared"}, open(out, "w"))
"""


def test_a_clean_exit_without_a_glb_says_the_export_failed(tmp_path):
    """The extractor catches a GLB failure itself and exits 0 without one."""
    c = _client(tmp_path, _WRITES_JSON_ONLY)
    body = c.post("/extract", files={"file": ("x.step", b"ISO-")}, data={"glb": "true"}).json()
    assert body["glb_omitted"] == "3D export failed"
    plain = c.post("/extract", files={"file": ("x.step", b"ISO-")}).json()
    assert "glb_omitted" not in plain and "glb_b64" not in plain, "not requested"


def test_a_clean_exit_with_a_glb_returns_it(tmp_path):
    c = _client(tmp_path, _WRITES_GLB)
    body = c.post("/extract", files={"file": ("x.step", b"ISO-")}, data={"glb": "true"}).json()
    assert base64.b64decode(body["glb_b64"]) == b"g" * (3 * 1024 * 1024 // 2)
    assert "glb_omitted" not in body


def test_a_child_that_writes_nothing_and_fails_is_a_422(tmp_path):
    c = _client(tmp_path, _FAILS_QUIETLY)
    resp = c.post("/extract", files={"file": ("x.step", b"ISO-")}, data={"glb": "true"})
    assert resp.status_code == 422
    assert resp.json()["detail"]["detail"].startswith("extractor failed: rc=1")


_REFUSES_BADLY = """
    import json, sys
    out = sys.argv[sys.argv.index("--json") + 1]
    json.dump({"refusal": "no"}, open(out, "w"))
    sys.exit(3)
"""


@pytest.mark.parametrize("path", ["/features", "/heal"])
def test_a_refusal_that_is_not_an_object_is_an_op_failure(tmp_path, path):
    c = _client(tmp_path, _REFUSES_BADLY)
    resp = c.post(path, files={"file": ("x.step", b"ISO-")})
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"]["reason"] == path[1:] + "_failed"
