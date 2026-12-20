"""The pure comparison logic of tools/compare_extractions.py (no kernel needed)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[1] / "tools" / "compare_extractions.py"
_spec = importlib.util.spec_from_file_location("compare_extractions", _PATH)
tool = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tool)


def diff(a: str, b: str, tol: float = 0.0):
    return tool.compare_json_text(a, b, tol)


def test_equal_documents_have_no_difference():
    doc = '{"a": 1, "b": [1, 2, {"c": "x"}], "d": null}'
    assert diff(doc, doc) is None


def test_differing_value_names_its_path_and_both_values():
    assert diff('{"a": {"b": 1}}', '{"a": {"b": 2}}') == ("$.a.b", 1, 2)


def test_key_order_is_part_of_equality():
    path, exp, act = diff('{"a": 1, "b": 2}', '{"b": 2, "a": 1}')
    assert path == "$ (key order)"
    assert exp == ["a", "b"] and act == ["b", "a"]


def test_missing_and_extra_keys_are_named():
    path, exp, act = diff('{"a": 1, "b": 2}', '{"a": 1, "c": 2}')
    assert path == "$ (keys)"
    assert exp == {"missing": ["b"]} and act == {"extra": ["c"]}


def test_nested_list_difference_has_an_index_path():
    assert diff('{"rows": [{"v": 1}, {"v": 2}]}', '{"rows": [{"v": 1}, {"v": 3}]}') == (
        "$.rows[1].v",
        2,
        3,
    )


def test_list_length_difference():
    assert diff("[1, 2]", "[1, 2, 3]") == ("$.length", 2, 3)


def test_int_and_float_are_different_and_bool_is_not_an_int():
    assert diff("[1]", "[1.0]") is not None
    assert diff("[true]", "[1]") is not None


def test_object_versus_array_differs():
    assert diff('{"a": []}', '{"a": {}}') is not None


def test_floats_are_exact_by_default_and_tolerance_is_opt_in():
    a, b = '{"v": 1.0}', '{"v": 1.0000000000000002}'
    assert diff(a, b) is not None
    assert diff(a, b, tol=1e-12) is None
    assert diff('{"v": 1.0}', '{"v": 1.1}', tol=1e-12) is not None
    assert diff("[1]", "[2]", tol=0.9) is not None  # ints never get tolerance


def test_text_compare_normalises_only_line_endings():
    assert tool.compare_text("a,b\r\n1,2\r\n", "a,b\n1,2\n") is None
    assert tool.compare_text("a,b\n1,2\n", "a,b\n1,3\n") == ("line 2", "1,2", "1,3")
    assert tool.compare_text("a \n", "a\n") is not None


def test_parse_also_rejects_unknown_values():
    assert tool.parse_also("nodes, csv") == {"nodes", "csv"}
    with pytest.raises(Exception, match="unknown"):
        tool.parse_also("nodes,bogus")


def test_reports_models_and_expected_files_that_do_not_pair_up(tmp_path):
    (tmp_path / "m").mkdir()
    (tmp_path / "e").mkdir()
    (tmp_path / "m" / "only_model.step").write_text("x")
    (tmp_path / "e" / "only_expected.json").write_text("{}")
    lines: list[str] = []
    rc = tool.run(tmp_path / "m", tmp_path / "e", [], set(), 0.0, out=lines.append)
    assert rc == 1
    assert any("only_model: FAIL" in line and "no expected" in line for line in lines)
    assert any("only_expected: FAIL" in line and "no model" in line for line in lines)


def test_nested_key_order_difference_names_the_nested_path():
    path, exp, act = diff('{"a": {"x": 1, "y": 2}}', '{"a": {"y": 2, "x": 1}}')
    assert path == "$.a (key order)" and exp == ["x", "y"] and act == ["y", "x"]


def test_tolerance_does_not_excuse_strings_or_key_order():
    assert diff('{"s": "a"}', '{"s": "b"}', tol=0.5) is not None
    assert diff('{"a": 1, "b": 2}', '{"b": 2, "a": 1}', tol=0.5) is not None


def test_nan_is_always_a_difference():
    assert diff("[NaN]", "[NaN]") is not None
    assert diff("[NaN]", "[NaN]", tol=0.5) is not None


def test_exact_mode_distinguishes_the_sign_of_zero():
    assert diff("[0.0]", "[-0.0]") is not None
    assert diff("[-0.0]", "[-0.0]") is None


def test_empty_or_missing_directories_fail(tmp_path):
    (tmp_path / "m").mkdir()
    (tmp_path / "e").mkdir()
    lines: list[str] = []
    assert tool.run(tmp_path / "m", tmp_path / "e", [], set(), 0.0, out=lines.append) == 1
    assert "no STEP files" in lines[0]
    lines.clear()
    assert tool.run(tmp_path / "nope", tmp_path / "e", [], set(), 0.0, out=lines.append) == 1
    assert "not a directory" in lines[0]


def test_extractor_failure_reports_the_stderr_tail(tmp_path, monkeypatch):
    class Result:
        returncode = 3
        stderr = "\n".join(f"line {i}" for i in range(30))

    monkeypatch.setattr(tool, "run_extractor", lambda *a, **k: Result())
    model = tmp_path / "m.step"
    model.write_text("x")
    problems = tool.check_model(model, tmp_path, [], set(), 0.0)
    assert "status 3" in problems[0] and "line 29" in problems[0] and "line 9\n" not in problems[0]


# Stands in for the extractor with its output rules: the JSON goes to --json,
# and the CSVs go to -o, or beside the model when -o is not given.
_EXTRACTOR = """
import json, os, sys
args = sys.argv[1:]
model = args[0]
json.dump({"schema": 1}, open(args[args.index("--json") + 1], "w"))
csv = args[args.index("-o") + 1] if "-o" in args else os.path.splitext(model)[0] + ".bom.csv"
open(csv, "w").write("Level\\n")
open(csv[: -len(".csv")] + ".rollup.csv", "w").write("Component\\n")
"""


@pytest.mark.parametrize("also", [set(), {"csv", "rollup"}])
def test_a_run_writes_nothing_beside_the_models(tmp_path, monkeypatch, also):
    script = tmp_path / "extractor.py"
    script.write_text(_EXTRACTOR)
    monkeypatch.setattr(tool, "EXTRACTOR", (sys.executable, str(script)))
    models, expected = tmp_path / "models", tmp_path / "expected"
    models.mkdir()
    expected.mkdir()
    (models / "plate.step").write_text("ISO-10303-21;")
    (expected / "plate.json").write_text('{"schema": 1}')
    (expected / "plate.bom.csv").write_text("Level\n")
    (expected / "plate.bom.rollup.csv").write_text("Component\n")
    lines: list[str] = []
    assert tool.run(models, expected, [], also, 0.0, out=lines.append) == 0, lines
    assert sorted(p.name for p in models.iterdir()) == ["plate.step"]
