"""The extension seams, used the way an application uses them.

``tests/extension`` holds a third-party command line (``measure_ops``) and
HTTP service (``measure_app``) written only against step2forge's public
names, exactly as docs/extending.md shows them. Driving them end to end on a
real model is the proof that the seams work without patching anything.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from marks import MODELS, needs_model, needs_occt
from test_service_limits import TOKEN  # the one made-up token the tests configure

from step2forge.limits import Settings

EXTENSION = Path(__file__).resolve().parent / "extension"
PLATE = MODELS / "flat_blank_plate_in.step"

TRUSTED = {"X-Step2forge-Token": TOKEN}


@pytest.fixture()
def client(monkeypatch):
    # ``run_op`` runs ``python -m measure_ops`` in the service's directory,
    # as an application's own service would run from its own tree.
    monkeypatch.chdir(EXTENSION)
    monkeypatch.syspath_prepend(str(EXTENSION))
    from measure_app import build_app

    return TestClient(build_app(Settings(trusted_token=TOKEN)))


def _plate():
    return {"file": ("plate.step", PLATE.read_bytes())}


@needs_occt
@needs_model(PLATE)
def test_an_added_command_answers_over_http_for_a_trusted_caller(client):
    resp = client.post("/measure", files=_plate(), headers=TRUSTED)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["declared_unit"] == "in" and body["unit"] == "in"
    (part,) = body["parts"]
    assert part["longest_edge_mm"] > 100.0


@needs_occt
@needs_model(PLATE)
def test_an_added_refusal_code_comes_back_under_the_routes_reason(client):
    resp = client.post("/measure", files=_plate(), data={"min_mm": "10000"}, headers=TRUSTED)
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert detail["reason"] == "measure_refused"
    assert detail["refusal"]["code"] == "edge_too_short"
    assert 100.0 < detail["refusal"]["suggestion"]["min_mm"] < 10000


def test_the_added_route_is_not_found_without_the_token(client):
    resp = client.post("/measure", files={"file": ("x.step", b"ISO-")})
    assert (resp.status_code, resp.json()) == (404, {"detail": "Not Found"})
    assert client.get("/health").status_code == 200


def test_the_added_route_is_not_in_the_api_description(client):
    """Anyone can read the description, so a listed route is not hidden."""
    for headers in ({}, TRUSTED):
        schema = client.get("/openapi.json", headers=headers)
        assert schema.status_code == 200
        assert "measure" not in schema.text.lower()
        assert "/extract" in schema.json()["paths"]


@needs_occt
@needs_model(PLATE)
def test_an_annotated_listing_carries_the_annotators_field(tmp_path):
    out = tmp_path / "features.json"
    subprocess.run(
        [sys.executable, "-m", "measure_ops", "features", str(PLATE), "--json", str(out)],
        cwd=EXTENSION,
        check=True,
        capture_output=True,
    )
    (part,) = json.loads(out.read_text())["parts"]
    assert part["features"]
    assert all(f["faces_in_part"] == part["n_faces"] for f in part["features"])
