"""The text scans run in the service process on a stranger's upload, so no
file may make them slow. The time bound is the behaviour under test here:
a generous 2 s, where the quadratic scans took 15 s on 80 KB."""

import time

import pytest

from step2forge import step_units
from step2forge.step_products import scan_products
from step2forge.step_units import MAX_STATEMENT_CHARS, detect_step_unit

BOUND_S = 2.0
MB = 1024 * 1024
_MM = b"#1=(LENGTH_UNIT()NAMED_UNIT(*)SI_UNIT(.MILLI.,.METRE.));\n"
_CONTEXT = b"#2=(GEOMETRIC_REPRESENTATION_CONTEXT(3)GLOBAL_UNIT_ASSIGNED_CONTEXT((#1))REPRESENTATION_CONTEXT('',''));\n"  # noqa: E501 - one STEP record, kept whole
_REP = b"#3=ADVANCED_BREP_SHAPE_REPRESENTATION('',(#9),#2);\n"


def _write(tmp_path, data: bytes, name="x.stp"):
    path = tmp_path / name
    path.write_bytes(data)
    return str(path)


def _timed(fn, path):
    start = time.perf_counter()
    result = fn(path)
    return result, time.perf_counter() - start


ADVERSARIAL = {
    "capitals_no_semicolon": b"A" * MB,
    "shape_rep_prefixes_one_statement": b"SHAPE_REPRESENTATION" * (MB // 20),
    "shape_rep_calls_in_many_statements": (b"SHAPE_REPRESENTATION('',(" * 2500 + b";") * 17,
    "equals_then_spaces": b"=" + b" " * MB,
    "equals_then_spaces_statements": (b"=" + b" " * 60000 + b";") * 17,
    "only_quotes": b"'" * MB,
    "unclosed_context_calls": (b"GLOBAL_UNIT_ASSIGNED_CONTEXT((" * 2000 + b";") * 17,
    "unclosed_product_calls": (b"=PRODUCT('" * 5000 + b";") * 20,
    "unclosed_conversion_calls": (b"LENGTH_UNIT CONVERSION_BASED_UNIT('" * 1500 + b";") * 20,
    "many_unit_prefixes": (b"LENGTH_UNIT SI_UNIT( " * 3000 + b";") * 20,
}


@pytest.mark.parametrize("name", ADVERSARIAL)
def test_unit_detection_stays_fast_on_hostile_text(tmp_path, name):
    result, took = _timed(detect_step_unit, _write(tmp_path, ADVERSARIAL[name]))
    assert result is None
    assert took < BOUND_S


@pytest.mark.parametrize("name", ADVERSARIAL)
def test_product_scan_stays_fast_on_hostile_text(tmp_path, name):
    scan, took = _timed(scan_products, _write(tmp_path, ADVERSARIAL[name]))
    assert scan.products == ()
    assert took < BOUND_S


def test_statements_after_an_overlong_one_are_still_read(tmp_path):
    junk = b"A" * (MAX_STATEMENT_CHARS + 10) + b";\n"
    path = _write(tmp_path, b"DATA;\n" + junk + _MM + _CONTEXT + _REP + b"ENDSEC;\n")
    assert detect_step_unit(path) == "mm"


def test_an_overlong_statement_spanning_several_slices_is_skipped_then_resumes(
    tmp_path,
):
    junk = b"B" * (step_units._CHUNK_BYTES * 3)
    path = _write(tmp_path, junk + b";" + _MM + _CONTEXT + _REP)
    assert detect_step_unit(path) == "mm"


def test_a_unit_statement_inside_the_budget_is_found_whatever_the_slicing(tmp_path):
    for pad in (0, 1, step_units._CHUNK_BYTES - 20, step_units._CHUNK_BYTES - 1):
        path = _write(tmp_path, b";" * pad + _MM + _CONTEXT + _REP)
        assert detect_step_unit(path) == "mm", pad


def test_products_after_an_overlong_statement_are_still_read(tmp_path):
    junk = b"'" + b"A" * (MAX_STATEMENT_CHARS + 10) + b"';\n"
    path = _write(tmp_path, junk + b"#5=PRODUCT('P-1','Plate','',(#6));\n")
    assert scan_products(path).products == (("P-1", "Plate"),)


def test_a_semicolon_inside_a_product_name_still_does_not_split_it(tmp_path):
    path = _write(tmp_path, b"#5=PRODUCT('P-1','Bracket; rev B','',(#6));\n")
    assert scan_products(path).products == (("P-1", "Bracket; rev B"),)


def test_the_scan_stops_at_its_time_limit_and_says_not_detected(tmp_path):
    path = _write(tmp_path, _MM + _CONTEXT + _REP)
    assert detect_step_unit(path, time_limit_s=10) == "mm"
    assert detect_step_unit(path, time_limit_s=-1) is None


# ── cheap statements ───────────────────────────────────────────────────

TINY_STATEMENTS = {
    "semicolons": b";" * (4 * MB),
    "quote_semicolon": b"';" * (2 * MB),
    "entity_stubs": b"#1=X;" * (4 * MB // 5),
}


@pytest.mark.parametrize("name", TINY_STATEMENTS)
def test_millions_of_tiny_statements_are_cheap_for_both_scans(tmp_path, name):
    path = _write(tmp_path, TINY_STATEMENTS[name])
    unit, took_unit = _timed(detect_step_unit, path)
    scan, took_products = _timed(scan_products, path)
    assert unit is None and scan.products == ()
    assert took_unit < BOUND_S and took_products < BOUND_S


def _reference(text, keywords, quote_aware, limit):
    """The statements with a keyword, by the plainest possible reading."""
    statements, current, in_string = [], [], False
    for ch in text:
        if quote_aware and ch == "'":
            in_string = not in_string
        if ch == ";" and not in_string:
            statements.append("".join(current))
            current = []
        else:
            current.append(ch)
    statements.append("".join(current))
    return [s for s in statements if len(s) <= limit and any(k in s for k in keywords)]


@pytest.mark.parametrize("quote_aware", [False, True])
def test_the_fast_path_reads_exactly_what_the_plain_reading_does(
    tmp_path, monkeypatch, quote_aware
):
    """Random text from the pieces that matter, cut into tiny slices with a
    tiny statement budget so every boundary case (a keyword split across
    slices, a quote opened in one slice and closed in another, an over-long
    statement) turns up many times."""
    import random

    monkeypatch.setattr(step_units, "_CHUNK_BYTES", 7)
    monkeypatch.setattr(step_units, "MAX_STATEMENT_CHARS", 40)
    monkeypatch.setattr(step_units, "_BOUNDARY_TRIES", 3)
    keywords = ("KEY", "ab")
    pieces = [
        ";",
        ";",
        "'",
        "'",
        "''",
        "K",
        "E",
        "Y",
        "KEY",
        "ab",
        "a",
        "b",
        "x",
        " ",
        "\n",
    ]
    rng = random.Random(7)
    for _ in range(600):
        text = "".join(rng.choice(pieces) for _ in range(rng.randrange(0, 120)))
        path = tmp_path / "t.txt"
        path.write_text(text, encoding="utf-8")
        got = list(step_units.iter_statements(str(path), keywords, quote_aware=quote_aware))
        assert got == _reference(text, keywords, quote_aware, 40), text


def test_a_scan_budget_larger_than_the_work_changes_nothing(tmp_path):
    path = _write(tmp_path, _MM + _CONTEXT + _REP)
    assert detect_step_unit(path, time_limit_s=60) == "mm"
