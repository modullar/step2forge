import json

from marks import MODELS, needs_occt

from step2forge import ops


@needs_occt
def test_features_command_writes_parts(tmp_path):
    out = tmp_path / "f.json"
    assert ops.main(["features", str(MODELS / "flat_blank_plate_in.step"), "--json", str(out)]) == 0
    payload = json.loads(out.read_text())
    assert payload["schema"] == 1 and payload["unit"] == "in"
    part = payload["parts"][0]
    assert set(part) == {
        "part",
        "readable",
        "reason",
        "n_faces",
        "heal_level",
        "features",
    }
    assert part["readable"] is True


@needs_occt
def test_heal_command_reports_each_level(tmp_path):
    out = tmp_path / "h.json"
    assert ops.main(["heal", str(MODELS / "flat_blank_plate_in.step"), "--json", str(out)]) == 0
    part = json.loads(out.read_text())["parts"][0]
    assert set(part) == {"part", "level", "reports"} and part["reports"]


@needs_occt
def test_unknown_part_is_a_refusal_exit_3(tmp_path):
    out = tmp_path / "f.json"
    rc = ops.main(
        [
            "features",
            str(MODELS / "flat_blank_plate_in.step"),
            "--json",
            str(out),
            "--part",
            "nope",
        ]
    )
    assert rc == ops.EXIT_REFUSED and "refusal" in json.loads(out.read_text())


def test_a_caller_can_add_a_command(tmp_path):
    out = tmp_path / "x.json"
    extra = {**ops.OPS, "echo": lambda args: {"file": args.file}}
    assert (
        ops.main(
            ["echo", "a.step", "--json", str(out)],
            ops=extra,
            parser=ops.build_parser(extra),
        )
        == 0
    )
    assert json.loads(out.read_text()) == {"file": "a.step"}


def test_only_features_and_heal_are_registered():
    assert sorted(ops.OPS) == ["features", "heal"]


@needs_occt
def test_a_caller_can_annotate_features(tmp_path):
    args = ops.build_parser().parse_args(
        [
            "features",
            str(MODELS / "flat_blank_plate_in.step"),
            "--json",
            str(tmp_path / "o.json"),
        ]
    )
    out = ops.run_features(args, annotate=lambda kind, obj, p, n: {**p, "tag": kind})
    feats = [f for part in out["parts"] for f in part["features"]]
    assert feats and all(f["tag"] == f["kind"] for f in feats)


def test_a_caller_can_add_its_own_argument_through_a_custom_parser(tmp_path):
    seen = {}

    def mine(args):
        seen["x"] = args.x
        return {"ok": True}

    ops_map = {"mine": mine}
    p = ops.build_parser(ops_map)
    p.add_argument("--x")
    out = tmp_path / "o.json"
    code = ops.main(["mine", "f.step", "--json", str(out), "--x", "42"], ops=ops_map, parser=p)
    assert code == 0 and seen == {"x": "42"}
    assert json.loads(out.read_text()) == {"ok": True}


def test_a_command_that_raises_writes_no_json_and_the_error_propagates(tmp_path):
    import pytest

    def boom(args):
        raise RuntimeError("kernel exploded")

    out = tmp_path / "o.json"
    with pytest.raises(RuntimeError, match="kernel exploded"):
        ops.main(["boom", "f.step", "--json", str(out)], ops={"boom": boom})
    assert not out.exists()


@needs_occt
def test_run_as_a_process_a_raising_command_exits_nonzero_without_json(tmp_path):
    import subprocess
    import sys

    out = tmp_path / "o.json"
    script = (
        "import sys; from step2forge import ops\n"
        "def boom(a): raise RuntimeError('kernel exploded')\n"
        "sys.exit(ops.main(sys.argv[1:], ops={'boom': boom}))\n"
    )
    run = subprocess.run(
        [sys.executable, "-c", script, "boom", "f.step", "--json", str(out)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode != 0 and not out.exists()
    assert "kernel exploded" in run.stderr
