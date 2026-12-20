"""The generated sample models, on the real kernel and off it.

A generated fixture is committed ground truth, so the generator has to be held
to a higher bar than the thing it generates: if it writes a file whose volume
disagrees with its own arithmetic, that file becomes the repo's idea of a
correct answer.

The tests that need the real kernel use the shared ``needs_occt`` mark; on a
plain install they skip with its reason.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest
from marks import MODELS, needs_model, needs_occt

from step2forge import step_bom as sb
from step2forge.samples import hero_spec
from step2forge.samples import make_generated_fixtures as gen

# --------------------------------------------------------------------------- #
# Pure: no kernel needed
# --------------------------------------------------------------------------- #


def test_every_fixture_states_a_closed_form_volume():
    """The whole reason to generate rather than acquire. A found part's volume
    can only be checked against itself; these are checked against arithmetic."""
    assert gen.FIXTURES, "the registry should not be empty"
    for fixture in gen.FIXTURES:
        assert fixture.expected_volume_mm3 > 0, fixture.ref
        assert fixture.unit in ("MM", "INCH"), fixture.ref
        assert fixture.filename == f"{fixture.ref}.step"


def test_the_inch_plate_is_the_volume_its_dimensions_say():
    """4 x 3 x 0.125 inch less a 0.5 inch bore, computed independently of the
    module so the constant is checked rather than echoed."""
    import math

    inch = 25.4
    expected = ((4.0 * inch) * (3.0 * inch) - math.pi * (0.25 * inch) ** 2) * (0.125 * inch)
    assert gen.FIXTURES_BY_REF["flat_blank_plate_in"].expected_volume_mm3 == pytest.approx(
        expected, rel=1e-12
    )


def test_normalise_replaces_the_kernel_version_in_the_product_name(tmp_path):
    """The defect this repo already shipped once.

    PRODUCT is (id, name, description, frame_of_reference) and the extractor
    reads argument TWO. An earlier fixture had argument one substituted and the
    version string survived in the field that reaches the BOM, where anything
    keyed on the part name would orphan on a kernel bump.
    """
    path = tmp_path / "x.step"
    path.write_text(
        "ISO-10303-21;\n"
        "HEADER;\n"
        "FILE_NAME('Open CASCADE Shape Model','2026-09-06T11:22:33',('Author'),\n"
        "  ('Open CASCADE'),'proc','orig');\n"
        "DATA;\n"
        "#7 = PRODUCT('whatever',\n"
        "  'Open CASCADE STEP translator 7.9 1','',(#8));\n"
        "ENDSEC;\n",
        encoding="latin-1",
    )

    gen._normalise(path, "my_ref")
    out = path.read_text(encoding="latin-1")

    assert "#7 = PRODUCT('my_ref','my_ref','',(#8));" in out
    assert "translator" not in out
    # And the timestamp is pinned, so regenerating is byte-identical and the
    # sha256 recorded in MANIFEST.json means something.
    assert gen._FIXED_TIMESTAMP in out
    assert "2026-09-06T11:22:33" not in out


def test_normalise_refuses_a_file_it_does_not_understand(tmp_path):
    """Better to fail than to write a fixture with the version string still in
    it — that failure is silent for a whole kernel release."""
    path = tmp_path / "x.step"
    path.write_text("DATA;\nENDSEC;\n", encoding="latin-1")
    with pytest.raises(SystemExit):
        gen._normalise(path, "my_ref")


# --------------------------------------------------------------------------- #
# Real kernel
# --------------------------------------------------------------------------- #


@needs_occt
@pytest.mark.parametrize("fixture", gen.FIXTURES, ids=[f.ref for f in gen.FIXTURES])
def test_the_generator_builds_the_volume_it_promises(tmp_path, fixture):
    volume = gen.write_fixture(fixture, tmp_path / fixture.filename)
    assert volume == pytest.approx(fixture.expected_volume_mm3, rel=1e-9)


@needs_occt
def test_the_inch_fixture_declares_inches_and_still_measures_in_millimetres():
    """The round trip the unit-basis gate is about, on a part whose true size
    is known in closed form.

    OCCT's modelling space is unitless and assumed millimetres, so an inch
    fixture is a millimetre shape written through an inch writer. Build it the
    other way — in inch numbers — and the file is self-consistently wrong by
    25.4, which reads as a perfectly ordinary part. The only way to tell is to
    write, re-read, and check the physical volume against arithmetic.
    """
    fixture = gen.FIXTURES_BY_REF["flat_blank_plate_in"]
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, fixture.filename)
        gen.write_fixture(fixture, Path(path))

        assert sb.detect_step_unit(path) == "in", "the fixture must declare inches"

        # `auto` is a CLI-level concept resolved before extract_bom; the
        # function's `unit` is the OCCT import TARGET and must be concrete.
        # Every target has to agree, which is the property the gate is about.
        for target in ("mm", "cm", "m", "in"):
            rows, _rollup, _table = sb.extract_bom(path, unit=target)
            leaves = [r for r in rows if getattr(r, "net_volume_cm3", None)]
            assert leaves, f"the plate should extract as one solid ({target})"
            assert leaves[0].net_volume_cm3 == pytest.approx(
                fixture.expected_volume_mm3 / 1000.0, rel=1e-6
            ), target


@needs_occt
def test_writing_an_inch_fixture_leaves_the_write_unit_alone(tmp_path):
    """The regression this file already caused once, pinned.

    `write.step.unit` is process-global OCCT state, not a writer option. The
    first version of the generator set it to INCH and never put it back, so
    `make_sample_step`, which pins the read target and says nothing about the
    write one — emitted its millimetre sample in inches, and two unrelated
    tests in the same pytest process then read a 50x30x5 mm box as
    [127.0, 76.2, 12.7] and a bolt as 655.48 cm3 against 0.04. That is the
    25.4 and 25.4**3 unit-basis error the real-kernel tests exist for, introduced by
    the tool that writes the fixtures.

    Asserting the value is restored is not enough on its own — it has to be
    restored even when the write fails — so the failure path is checked too.
    """
    before = gen._get_cval("write.step.unit")

    gen.write_fixture(gen.FIXTURES_BY_REF["flat_blank_plate_in"], tmp_path / "ok.step")
    assert gen._get_cval("write.step.unit") == before

    with pytest.raises(RuntimeError), gen._step_write_settings("INCH", "AP214IS"):
        raise RuntimeError("boom")
    assert gen._get_cval("write.step.unit") == before


@needs_occt
def test_regenerating_is_byte_identical(tmp_path):
    """`--ensure` exists so a committed fixture is never rewritten, but the
    bytes are normalised so that a deliberate regeneration can still be
    *checked*. Without this the recorded sha256 would drift on every run and
    stop meaning anything."""
    fixture = gen.FIXTURES[0]
    first = tmp_path / "a.step"
    second = tmp_path / "b.step"
    gen.write_fixture(fixture, first)
    gen.write_fixture(fixture, second)
    assert first.read_bytes() == second.read_bytes()


# --------------------------------------------------------------------------- #
# The hero assembly: a small bearing block, generated and checked against the
# generator's own arithmetic
# --------------------------------------------------------------------------- #
def test_hero_arithmetic_is_what_the_dimensions_say():
    """Computed here from the dimensions, independently of the module's
    constants, for the one part whose volume has several terms."""
    import math

    bracket = 10.0 * 60.0 * 40.0 - math.pi * 9.0**2 * 10.0 - 2 * math.pi * 2.5**2 * 40.0
    assert hero_spec.HERO_VOLUMES_MM3["Bracket"] == pytest.approx(bracket, rel=1e-12)
    total = (
        hero_spec.HERO_VOLUMES_MM3["Base Plate"]
        + 2 * bracket
        + hero_spec.HERO_VOLUMES_MM3["Shaft"]
        + 2 * hero_spec.HERO_VOLUMES_MM3["Collar"]
        + hero_spec.HERO_VOLUMES_MM3["Cover"]
    )
    assert hero_spec.HERO_TOTAL_VOLUME_MM3 == pytest.approx(total, rel=1e-12)


def _check_hero(path):
    rows, rollup, _table = sb.extract_bom(str(path), unit="mm")
    by_name = {r.component: r for r in rows}
    assert set(by_name) == set(hero_spec.HERO_NAMES)

    # Structure: the top assembly, a sub-assembly, and parts at the right level.
    assert by_name["Bearing Block"].level == 0
    assert by_name["Shaft Assembly"].parent == "Bearing Block"
    assert by_name["Shaft"].parent == "Shaft Assembly"
    assert by_name["Collar"].parent == "Shaft Assembly"
    assert by_name["Bracket"].parent == "Bearing Block"

    # Quantities per parent, and totals through the sub-assembly.
    assert by_name["Bracket"].quantity == 2
    assert by_name["Collar"].quantity == 2
    assert by_name["Base Plate"].quantity == 1
    assert {n: rollup[n]["qty"] for n in hero_spec.HERO_QUANTITIES} == (hero_spec.HERO_QUANTITIES)

    # Volumes: each part against its closed form (mm3 -> cm3).
    for name, volume_mm3 in hero_spec.HERO_VOLUMES_MM3.items():
        assert by_name[name].net_volume_cm3 == pytest.approx(volume_mm3 / 1000.0, rel=1e-6), name

    # And the whole: every instance of every part, summed.
    total = sum(by_name[n].net_volume_cm3 * q for n, q in hero_spec.HERO_QUANTITIES.items())
    assert total == pytest.approx(hero_spec.HERO_TOTAL_VOLUME_MM3 / 1000.0, rel=1e-6)
    # Leaves with holes along more than one axis really have them.
    assert by_name["Base Plate"].geometry["hole_count"] == 5  # four along Z, one along Y
    assert by_name["Bracket"].geometry["hole_count"] == 3  # one along X, two along Z


def _generate_hero_in_fresh_process(path):
    """Run the generator in its own interpreter. STEP numbers its assembly usage
    records from a counter that lives as long as the process, so two builds in
    one process differ in those ids; one build per process is the reproducible
    unit, and it is how the committed file was made."""
    import subprocess
    import sys

    code = (
        "import sys; from step2forge.samples import make_sample_step; "
        "make_sample_step.make_hero_assembly(sys.argv[1])"
    )
    subprocess.run([sys.executable, "-c", code, str(path)], check=True, capture_output=True)


@needs_occt
def test_the_generator_builds_the_hero_assembly_it_promises(tmp_path):
    path = tmp_path / "hero_assembly_mm.step"
    _generate_hero_in_fresh_process(path)
    assert sb.detect_step_unit(str(path)) == "mm"
    _check_hero(path)


@needs_occt
def test_regenerating_the_hero_assembly_is_byte_identical(tmp_path):
    first, second = tmp_path / "a.step", tmp_path / "b.step"
    _generate_hero_in_fresh_process(first)
    _generate_hero_in_fresh_process(second)
    assert first.read_bytes() == second.read_bytes()


@needs_occt
@needs_model(MODELS / "hero_assembly_mm.step")
def test_the_committed_hero_assembly_matches_the_generator(tmp_path):
    """The file in models/ is what the generator writes today, and reads back
    as the closed form says it should."""
    committed = MODELS / "hero_assembly_mm.step"
    _check_hero(committed)
    fresh = tmp_path / "fresh.step"
    _generate_hero_in_fresh_process(fresh)
    assert fresh.read_bytes() == committed.read_bytes()
