"""Check that the extractor still reproduces a reference set of extractions.

Not shipped in the package. Run it where the real kernel is available (see
tools/kernel-test.sh)::

    python tools/compare_extractions.py \\
        --models <dir of STEP files> --expected <dir of <stem>.json> \\
        [--extract-arg=ARG ...] [--also nodes,csv,rollup] [--float-rel-tol X]

For every ``*.step`` / ``*.stp`` in ``--models`` it runs
``python -m step2forge.step_bom <model> --json <tmp> --quiet`` plus the
``--extract-arg`` values (write ``--extract-arg=--unit --extract-arg=mm``), and
compares the result with ``<expected>/<stem>.json`` as parsed JSON,
**object key order included**. It prints ``identical`` per model,
or the first differing JSON path with both values. A model without an expected
file, or an expected file without a model, is reported and counts as a failure.
The exit status is 0 only when every model matches.

``--also`` compares the extractor's other outputs against the reference files
with the same stem:

``nodes``    ``<stem>.nodes.json`` (the glTF node names; ordered JSON compare);
             needs the 3D export, which the tool switches on for it.
``csv``      ``<stem>.bom.csv``, compared as text.
``rollup``   ``<stem>.bom.rollup.csv``, compared as text.

Text is compared after normalising line endings (CRLF/CR to LF) and nothing else.

Run-dependent fields
--------------------
None are ignored. The extraction records only the base name of the input
(``source_file``), a unit and how it was found, so it carries no absolute path,
timestamp or tool version, and the tool compares every field exactly. Every
output (JSON, both CSVs and, for ``nodes``, the GLB) is written to a fresh
temporary directory, never beside the models, so what is compared depends on
the arguments and the kernel alone: pass the same ``--extract-arg`` values that
produced the reference set.

``--float-rel-tol`` applies to JSON floats only: CSV sidecars are always compared
exactly, as text. GLB bytes are never compared (only the node names, via ``nodes``).

Floating point: by default every number must match exactly. Results can differ
in the last digits between CPU architectures, so ``--float-rel-tol X`` accepts
two floats whose relative difference is at most X. It is off by default, and
it never excuses a NaN, a float against an int, a string, the structure or the
key order.
"""

from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

MODEL_SUFFIXES = (".step", ".stp")
# The command that extracts one model; its arguments follow.
EXTRACTOR = (sys.executable, "-m", "step2forge.step_bom")
ALSO_CHOICES = ("nodes", "csv", "rollup")


def load_ordered(text: str) -> Any:
    """Parse JSON keeping each object's key order (as a list of pairs)."""
    return json.loads(text, object_pairs_hook=_Obj)


class _Obj(list):
    """An object as an ordered list of (key, value) pairs; distinct from an array."""


def _floats_close(a: float, b: float, rel_tol: float) -> bool:
    if a == b:
        return a != 0 or math.copysign(1.0, a) == math.copysign(1.0, b)  # -0.0 is not 0.0
    if rel_tol <= 0 or math.isnan(a) or math.isnan(b) or math.isinf(a) or math.isinf(b):
        return False
    return abs(a - b) <= rel_tol * max(abs(a), abs(b))


def first_difference(
    expected: Any, actual: Any, path: str = "$", float_rel_tol: float = 0.0
) -> tuple[str, Any, Any] | None:
    """The first place two ordered-JSON values differ, or None when they match.

    Returns ``(path, expected_value, actual_value)``. Objects must hold the same
    keys in the same order; arrays the same length; numbers the same value (and
    the same kind: ``1`` is not ``1.0``); everything else is compared by ``==``.
    """
    if isinstance(expected, _Obj) or isinstance(actual, _Obj):
        if not (isinstance(expected, _Obj) and isinstance(actual, _Obj)):
            return path, _plain(expected), _plain(actual)
        exp_keys = [k for k, _ in expected]
        act_keys = [k for k, _ in actual]
        if exp_keys != act_keys:
            return _key_difference(path, exp_keys, act_keys)
        for (key, exp_val), (_, act_val) in zip(expected, actual, strict=True):
            found = first_difference(exp_val, act_val, f"{path}.{key}", float_rel_tol)
            if found:
                return found
        return None
    if isinstance(expected, list) or isinstance(actual, list):
        if not (isinstance(expected, list) and isinstance(actual, list)):
            return path, _plain(expected), _plain(actual)
        for i, (exp_val, act_val) in enumerate(zip(expected, actual, strict=False)):
            found = first_difference(exp_val, act_val, f"{path}[{i}]", float_rel_tol)
            if found:
                return found
        if len(expected) != len(actual):
            return f"{path}.length", len(expected), len(actual)
        return None
    if isinstance(expected, bool) or isinstance(actual, bool):
        same = type(expected) is type(actual) and expected == actual
        return None if same else (path, expected, actual)
    if isinstance(expected, float) and isinstance(actual, float):
        return None if _floats_close(expected, actual, float_rel_tol) else (path, expected, actual)
    same = type(expected) is type(actual) and expected == actual
    return None if same else (path, expected, actual)


def _key_difference(path: str, exp_keys: list, act_keys: list) -> tuple[str, Any, Any]:
    missing = [k for k in exp_keys if k not in act_keys]
    extra = [k for k in act_keys if k not in exp_keys]
    if missing or extra:
        return f"{path} (keys)", {"missing": missing}, {"extra": extra}
    return f"{path} (key order)", exp_keys, act_keys


def _plain(value: Any) -> Any:
    """Render a tagged value as ordinary JSON-like data for a message."""
    if isinstance(value, _Obj):
        return {k: _plain(v) for k, v in value}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


def compare_json_text(
    expected_text: str, actual_text: str, float_rel_tol: float = 0.0
) -> tuple[str, Any, Any] | None:
    return first_difference(
        load_ordered(expected_text), load_ordered(actual_text), float_rel_tol=float_rel_tol
    )


def _normalise_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def compare_text(expected: str, actual: str) -> tuple[str, Any, Any] | None:
    """First differing line of two texts (line endings normalised), or None."""
    exp_lines = _normalise_newlines(expected).split("\n")
    act_lines = _normalise_newlines(actual).split("\n")
    for i, (e, a) in enumerate(zip(exp_lines, act_lines, strict=False), start=1):
        if e != a:
            return f"line {i}", e, a
    if len(exp_lines) != len(act_lines):
        return "line count", len(exp_lines), len(act_lines)
    return None


def list_models(models_dir: Path) -> dict[str, Path]:
    return {p.stem: p for p in sorted(models_dir.iterdir()) if p.suffix.lower() in MODEL_SUFFIXES}


def run_extractor(
    model: Path, out_dir: Path, extra_args: Sequence[str], also: set[str]
) -> subprocess.CompletedProcess:
    # -o always: without it the extractor writes its CSVs beside the model.
    cmd = [
        *EXTRACTOR,
        str(model),
        "--json",
        str(out_dir / f"{model.stem}.json"),
        "-o",
        str(out_dir / f"{model.stem}.bom.csv"),
        "--quiet",
        *extra_args,
    ]
    if "nodes" in also:
        cmd += ["--glb", str(out_dir / f"{model.stem}.glb")]
        cmd += ["--nodes", str(out_dir / f"{model.stem}.nodes.json")]
    return subprocess.run(cmd, capture_output=True, text=True)


def _compare_file(kind: str, expected: Path, actual: Path, tol: float):
    if not expected.exists():
        return f"{kind}: no expected file {expected.name}"
    if not actual.exists():
        return f"{kind}: the extractor wrote no {actual.name}"
    exp_text, act_text = expected.read_text(), actual.read_text()
    diff = (
        compare_json_text(exp_text, act_text, tol)
        if expected.suffix == ".json"
        else compare_text(exp_text, act_text)
    )
    if diff:
        where, exp_val, act_val = diff
        return f"{kind}: differs at {where}: expected {exp_val!r}, got {act_val!r}"
    return None


OUTPUTS = {
    "json": ".json",
    "nodes": ".nodes.json",
    "csv": ".bom.csv",
    "rollup": ".bom.rollup.csv",
}


def check_model(
    model: Path, expected_dir: Path, extra_args: Sequence[str], also: set[str], tol: float
) -> list[str]:
    """Problems found for one model (empty when everything matches)."""
    stem = model.stem
    with tempfile.TemporaryDirectory() as tmp:
        out_dir = Path(tmp)
        result = run_extractor(model, out_dir, extra_args, also)
        problems = []
        if result.returncode != 0:
            tail = "\n".join(result.stderr.strip().splitlines()[-20:])
            problems.append(f"the extractor exited with status {result.returncode}:\n{tail}")
        for kind in ("json", *sorted(also)):
            suffix = OUTPUTS[kind]
            problem = _compare_file(
                kind, expected_dir / f"{stem}{suffix}", out_dir / f"{stem}{suffix}", tol
            )
            if problem:
                problems.append(problem)
        return problems


def run(
    models_dir: Path,
    expected_dir: Path,
    extra_args: Sequence[str],
    also: set[str],
    tol: float,
    out=print,
) -> int:
    for label, directory in (("--models", models_dir), ("--expected", expected_dir)):
        if not directory.is_dir():
            out(f"FAIL — {label} {directory} is not a directory")
            return 1
    models = list_models(models_dir)
    if not models:
        out(f"FAIL — no STEP files (*.step, *.stp) in {models_dir}")
        return 1
    expected = {p.name[: -len(".json")] for p in expected_dir.glob("*.json")}
    expected = {s for s in expected if not s.endswith(".nodes")}
    failures = 0
    for stem in sorted(set(models) | expected):
        if stem not in models:
            out(f"{stem}: FAIL — an expected file with no model")
            failures += 1
        elif stem not in expected:
            out(f"{stem}: FAIL — a model with no expected file")
            failures += 1
        else:
            problems = check_model(models[stem], expected_dir, extra_args, also, tol)
            if problems:
                failures += 1
                out(f"{stem}: FAIL")
                for problem in problems:
                    out(f"    {problem}")
            else:
                out(f"{stem}: identical")
    out(f"{len(set(models) | expected) - failures} identical, {failures} not")
    return 0 if failures == 0 else 1


def parse_also(value: str) -> set[str]:
    chosen = {v.strip() for v in value.split(",") if v.strip()}
    unknown = chosen - set(ALSO_CHOICES)
    if unknown:
        raise argparse.ArgumentTypeError(f"unknown --also value(s): {', '.join(sorted(unknown))}")
    return chosen


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--models", type=Path, required=True)
    p.add_argument("--expected", type=Path, required=True)
    p.add_argument("--extract-arg", action="append", default=[], metavar="ARG")
    p.add_argument("--also", type=parse_also, default=set())
    p.add_argument("--float-rel-tol", type=float, default=0.0)
    args = p.parse_args(argv)
    return run(args.models, args.expected, args.extract_arg, args.also, args.float_rel_tol)


if __name__ == "__main__":
    sys.exit(main())
