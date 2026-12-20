"""docs/output-schema.md names every key the reader really writes."""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from marks import MODELS, needs_model, needs_occt

from step2forge import heal, ops
from step2forge import service as svc
from step2forge.limits import Settings
from step2forge.refusal import Refused

DOC = (Path(__file__).resolve().parents[1] / "docs" / "output-schema.md").read_text("utf-8")
HERO = MODELS / "hero_assembly_mm.step"


def _keys(value, found: set[str]) -> set[str]:
    if isinstance(value, dict):
        for key, inner in value.items():
            found.add(key)
            _keys(inner, found)
    elif isinstance(value, list):
        for inner in value:
            _keys(inner, found)
    return found


@needs_occt
@needs_model(HERO)
@pytest.mark.parametrize(
    ("module", "before", "after"),
    [
        ("step2forge.step_bom", [], ["--quiet", "-o", "bom.csv"]),
        ("step2forge.ops", ["features"], []),
        ("step2forge.ops", ["heal"], []),
    ],
    ids=["extract", "features", "heal"],
)
def test_every_key_in_the_output_is_documented(tmp_path, module, before, after):
    out = tmp_path / "out.json"
    subprocess.run(
        [sys.executable, "-m", module, *before, str(HERO), "--json", str(out), *after],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    keys = _keys(json.loads(out.read_text("utf-8")), set())
    assert len(keys) > 5
    assert sorted(k for k in keys if f"`{k}`" not in DOC) == []


def test_the_service_only_keys_are_documented():
    # The service adds these around the command's payload (service.py).
    for key in ("declared_unit", "extraction", "glb_b64"):
        assert f"`{key}`" in DOC


def _undocumented(keys) -> list[str]:
    return sorted(k for k in keys if f"`{k}`" not in DOC)


def test_a_features_part_entry_is_documented(monkeypatch):
    """The entry of a part whose solid cannot be read, built by the real
    ``part_entry``; the readable entry has the same keys (test_public_schema)."""

    def refuse(_shape):
        raise Refused("not_a_solid", "no solid")

    monkeypatch.setattr(heal, "heal_leaf", refuse)
    model = SimpleNamespace(shape_tool=SimpleNamespace(GetShape=lambda label: None), unit_cm=0.1)
    entry = ops.part_entry(model, SimpleNamespace(name="Plate", label=None))
    assert set(entry) == {"part", "readable", "reason", "n_faces", "heal_level", "features"}
    assert _undocumented(entry) == []


def test_a_heal_report_is_documented():
    report = heal.LevelReport("L0", True, 1, {"volume": 0.0, "area": 0.0, "bbox": 0.0}, None)
    assert _undocumented(_keys(report.to_dict(), set())) == []
    assert _undocumented(["part", "level", "reports"]) == []


_REFUSES = """
    import json, sys
    out = sys.argv[sys.argv.index("--json") + 1]
    json.dump({"refusal": {"code": "part_not_found", "detail": "no part named 'X'"}},
              open(out, "w"))
    sys.exit(3)
"""
_FILE = {"file": ("x.stp", b"ISO-10303-21;", "application/step")}


def _client(tmp_path, body="import sys; sys.exit(1)", **settings):
    script = tmp_path / "fake_cli.py"
    script.write_text(textwrap.dedent(body))
    cmd = [sys.executable, str(script)]
    return TestClient(svc.create_app(Settings(**settings), extract_cmd=cmd, ops_cmd=cmd))


def test_every_error_body_key_is_documented(tmp_path):
    """Each error the service answers, from the service itself: a failed read,
    a refusal, an upload over the cap and a rate limit."""
    bodies = [
        _client(tmp_path).post("/extract", files=_FILE),
        _client(tmp_path, _REFUSES).post("/features", files=_FILE),
        _client(tmp_path, max_upload_bytes=1024).post(
            "/extract", files={"file": ("x.stp", b"0" * 4096)}
        ),
    ]
    limited = _client(tmp_path, rate_limit_per_hour=1)
    limited.post("/extract", files=_FILE)
    bodies.append(limited.post("/extract", files=_FILE))
    assert [r.status_code for r in bodies] == [422, 422, 413, 429]
    keys = set().union(*(_keys(r.json(), set()) for r in bodies))
    assert keys >= {"detail", "reason", "refusal", "code", "max_mb", "retry_after_s"}
    assert _undocumented(keys) == []


def test_the_service_only_glb_key_is_documented():
    assert "`glb_omitted`" in DOC


def test_the_request_error_shapes_are_documented_as_they_are_answered(tmp_path):
    """The framework's own errors: a missing field and an unparsable form
    take the service's shape; a wrong path or method keep the framework's."""
    c = _client(tmp_path)
    missing = c.post("/extract", data={"unit": "mm"})
    too_many = c.post("/extract", files=_FILE, data={f"f{i}": "x" for i in range(1001)})
    for resp, status in ((missing, 422), (too_many, 400)):
        assert resp.status_code == status
        assert resp.json()["detail"]["reason"] == "invalid_request"
        assert f"| {status} | `invalid_request` |" in DOC
        assert resp.json()["detail"]["detail"] in DOC
    not_found, wrong_method = c.get("/nope"), c.get("/extract")
    assert (not_found.status_code, wrong_method.status_code) == (404, 405)
    for resp in (not_found, wrong_method):
        shown = f"{resp.status_code} `{json.dumps(resp.json())}`"
        assert shown in DOC.replace("\n", " ")


def test_the_slow_upload_error_is_documented():
    assert "| 408 | `upload_too_slow` | `timeout_s` |" in DOC
