#!/usr/bin/env python3
"""Materialise the sample models this repo generates rather than acquires.

Most of ``models/`` is somebody else's CAD (the NIST test models). A few files
are ours, built here with OCCT because no clean-licence source for them exists.
The inch plate is written through ``write.step.unit`` set to INCH.

Generating needs the OpenCASCADE kernel (pythonocc-core, conda only).

**``--ensure`` only ever creates what is missing.** A generated fixture becomes
an ordinary committed file the moment it lands, so it is not rewritten on every
run. The written bytes are normalised (below) so a deliberate regeneration is
byte-identical, but that is a property to rely on when checking, not a licence
to rewrite.

Usage:
    python -m step2forge.samples.make_generated_fixtures --ensure [--dir models]
    python -m step2forge.samples.make_generated_fixtures --force --dir /tmp/scratch
"""

from __future__ import annotations

import argparse
import math
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

DEFAULT_DIR = Path("models")

# The write statics and the timestamp normaliser live in step_write, shared by
# every generator; it is pure at import.
from ..step_write import FIXED_TIMESTAMP as _FIXED_TIMESTAMP  # noqa: E402, F401
from ..step_write import _get_cval, normalise_timestamps  # noqa: E402, F401
from ..step_write import step_write_settings as _step_write_settings  # noqa: E402

# STEP write unit -> millimetres. The generator scales into this itself,
# because `write.step.unit` labels the file without converting it.
_UNIT_TO_MM = {"MM": 1.0, "INCH": 25.4}

# What step2forge.step_units.detect_step_unit must report for a file written
# in each unit. The fixture has to DECLARE the unit, not merely measure right:
# an inch fixture whose header says mm exercises nothing a millimetre file does not.
_UNIT_DECLARES = {"MM": "mm", "INCH": "in"}


@dataclass(frozen=True)
class GeneratedFixture:
    """One repo-native sample model: how to build it, and what it must weigh."""

    ref: str
    unit: str  # STEP write unit: "MM" or "INCH"
    build: Callable[[], object]
    expected_volume_mm3: float
    description: str

    @property
    def filename(self) -> str:
        return f"{self.ref}.step"


# ── shapes ──────────────────────────────────────────────────────────────
#
# Built in millimetres, always — every builder below returns a mm shape, and
# `expected_volume_mm3` is the physical truth. write_fixture converts into the
# file's unit on the way out and then checks what it actually produced.
#
# It checks rather than assumes because `write.step.unit` has not behaved
# consistently across attempts here: the same call has produced a file declaring
# inches with millimetre coordinates (reading back 25.4**3 = 16387x large) and,
# later, a file declaring millimetres outright. Rather than keep inferring the
# rule one CI round-trip at a time, write_fixture tries the candidate scales and
# accepts only a file that declares the intended unit AND measures the closed
# form. Both halves matter: correct millimetres are not an inch fixture.


def _flat_blank_plate_in():
    """A 4 x 3 x 0.125 inch plate with one 0.5 inch through hole.

    Chosen so the closed form is exact: a hand-computed volume is only worth
    trusting on a shape with no cones and no tori, and a box minus a cylinder
    has neither. A metric spacer with eight chamfer faces puts a naive annulus
    calculation 1.00 % out, which is why that screening rule exists.

    Modelled in millimetres (101.6 x 76.2 x 3.175) and converted on write.

    The dimensions are not arbitrary. At 0.125 in the wall is 3.175 mm, inside
    the 0.4-6.0 mm sheet gauge; read as millimetres by mistake it becomes
    0.125 mm, BELOW the gauge floor. So the declared unit decides the process
    family, and a unit regression shows up as a routing change rather than as a
    number nobody checks.
    """
    from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pnt

    inch = 25.4
    w, d, t = 4.0 * inch, 3.0 * inch, 0.125 * inch
    r = 0.25 * inch

    plate = BRepPrimAPI_MakeBox(gp_Pnt(0.0, 0.0, 0.0), w, d, t).Shape()
    # Through-drilled, and over-long on both ends so the cut leaves no slivers.
    axis = gp_Ax2(gp_Pnt(w / 2.0, d / 2.0, -t), gp_Dir(0.0, 0.0, 1.0))
    drill = BRepPrimAPI_MakeCylinder(axis, r, 3.0 * t).Shape()
    return BRepAlgoAPI_Cut(plate, drill).Shape()


_INCH = 25.4
_PLATE_VOLUME_MM3 = ((4.0 * _INCH) * (3.0 * _INCH) - math.pi * (0.25 * _INCH) ** 2) * (
    0.125 * _INCH
)


FIXTURES: tuple[GeneratedFixture, ...] = (
    GeneratedFixture(
        ref="flat_blank_plate_in",
        unit="INCH",
        build=_flat_blank_plate_in,
        expected_volume_mm3=_PLATE_VOLUME_MM3,
        description="4 x 3 x 0.125 inch plate, one 0.5 inch through hole",
    ),
)

FIXTURES_BY_REF = {f.ref: f for f in FIXTURES}


# ── writing ─────────────────────────────────────────────────────────────


def _normalise(path: Path, ref: str) -> None:
    """Make the written bytes a function of the geometry and nothing else.

    Two changes, both learned the hard way on earlier fixtures:

    1. ``PRODUCT(id, name, description, frame_of_reference)`` — the extractor
       reads argument TWO, the name, and OCCT leaves it as
       ``Open CASCADE STEP translator <version> N``. Anything keyed on the part
       name would silently orphan on a kernel bump. Both slots get the ref.
    2. The FILE_NAME timestamp, so regenerating is byte-identical and the
       recorded sha256 means something.
    """
    text = path.read_text(encoding="latin-1")

    product = re.compile(
        r"PRODUCT\(\s*'[^']*'\s*,\s*'[^']*'\s*,\s*'([^']*)'\s*,\s*\(([^)]*)\)\s*\)",
        re.S,
    )
    text, n = product.subn(rf"PRODUCT('{ref}','{ref}','\1',(\2))", text)
    if n != 1:
        raise SystemExit(f"{path.name}: expected exactly 1 PRODUCT entity, found {n}")

    text, n = normalise_timestamps(text)
    if n != 1:
        raise SystemExit(f"{path.name}: could not normalise the FILE_NAME timestamp")

    path.write_text(text, encoding="latin-1")


def _volume_properties(shape, props) -> None:
    """brepgprop_VolumeProperties (old) -> brepgprop.VolumeProperties (7.7+).

    The same shim step_bom carries, for the same reason: the
    two bindings this repo runs against spell it differently.
    """
    try:
        from OCC.Core.BRepGProp import brepgprop

        brepgprop.VolumeProperties(shape, props)
    except (ImportError, AttributeError):
        from OCC.Core.BRepGProp import brepgprop_VolumeProperties

        brepgprop_VolumeProperties(shape, props)


def _scaled(shape, factor: float):
    """Scale a shape about the origin, for writing into a non-millimetre unit."""
    from OCC.Core.BRepBuilderAPI import BRepBuilderAPI_Transform
    from OCC.Core.gp import gp_Trsf

    if factor == 1.0:
        return shape
    trsf = gp_Trsf()
    trsf.SetScaleFactor(factor)
    return BRepBuilderAPI_Transform(shape, trsf, True).Shape()


def _measured_volume_mm3(path: Path) -> float:
    """Read the written file back the way the extractor does, in millimetres.

    Imported lazily: step_bom imports OCC at module level, and the pure tests in
    this module's suite must not need a kernel.
    """
    from .. import step_bom  # noqa: PLC0415

    rows, _rollup, _table = step_bom.extract_bom(str(path), unit="mm")
    leaves = [r.net_volume_cm3 for r in rows if getattr(r, "net_volume_cm3", None)]
    if not leaves:
        raise SystemExit(f"{path.name}: read back with no solid volume at all")
    return sum(leaves) * 1000.0


def _write_once(shape, fixture: GeneratedFixture, path: Path, scale: float) -> None:
    from OCC.Core.IFSelect import IFSelect_RetDone
    from OCC.Core.STEPControl import STEPControl_AsIs, STEPControl_Writer

    with _step_write_settings(fixture.unit, "AP214IS"):
        writer = STEPControl_Writer()
        writer.Transfer(_scaled(shape, scale), STEPControl_AsIs)
        status = writer.Write(str(path))
    # RetDone is 1, not 0 — IFSelect_ReturnStatus starts at RetVoid. Compared
    # against the enum rather than a literal, because getting that backwards
    # rejects every successful write.
    if status != IFSelect_RetDone:
        raise SystemExit(f"{path.name}: STEP writer returned {status}")
    _normalise(path, fixture.ref)


def _declared_unit(path: Path) -> str | None:
    """What the written file says it is, read with the repo's own parser."""
    from ..step_units import detect_step_unit  # noqa: PLC0415

    return detect_step_unit(str(path))


def write_fixture(fixture: GeneratedFixture, path: Path) -> float:
    """Build, write, normalise and VERIFY one fixture. Returns its volume in mm3.

    **The candidate scales are tried, not assumed, and the file's own read-back
    decides.** Whether `write.step.unit` rescales the coordinates or merely
    labels the header is a property of the OCCT build, and two experiments on
    this kernel gave contradictory answers — writing a millimetre shape as INCH
    and writing that same shape pre-divided by 25.4 both read back 25.4**3 too
    large, byte for byte the same number. Rather than keep inferring the rule
    one CI round-trip at a time, the generator writes at each candidate scale
    and keeps the one whose file measures the closed-form volume.

    That is safe precisely because the acceptance test is arithmetic, not a
    recording: a fixture only survives if the package's own extractor reads the
    volume its dimensions say it has. If neither candidate passes, nothing is
    written and the ratio is reported, because a fixture that disagrees with its
    own closed form would be committed as ground truth and be wrong.
    """
    from OCC.Core.GProp import GProp_GProps

    shape = fixture.build()  # always millimetres

    props = GProp_GProps()
    _volume_properties(shape, props)
    volume = props.Mass()  # Mass() of VolumeProperties is the volume

    # 1.0  — the writer converts mm into the declared unit for us.
    # 1/to_mm — it does not, so the shape must go out already in that unit.
    to_mm = _UNIT_TO_MM[fixture.unit]
    wanted_unit = _UNIT_DECLARES[fixture.unit]
    attempts: list[tuple[float, float, str | None]] = []
    for scale in (1.0, 1.0 / to_mm, to_mm):
        _write_once(shape, fixture, path, scale)
        declared = _declared_unit(path)
        measured = _measured_volume_mm3(path)
        attempts.append((scale, measured, declared))
        volume_ok = (
            abs(measured - fixture.expected_volume_mm3) <= 1e-6 * fixture.expected_volume_mm3
        )
        # BOTH, and the unit is the half that was missing: the first version of
        # this check accepted a scale of 1.0 because the volume came back exact
        # — from a file whose header said mm. Correct millimetres are not an
        # inch fixture, and there are millimetre parts already.
        if volume_ok and declared == wanted_unit:
            return volume
        if to_mm == 1.0:
            break  # a millimetre fixture has only one candidate

    path.unlink(missing_ok=True)
    tried = "; ".join(
        f"scale {s:.6g} -> {m:.6f} mm3 ({m / fixture.expected_volume_mm3:.4f}x), declares {d!r}"
        for s, m, d in attempts
    )
    raise SystemExit(
        f"{fixture.ref}: no write scale produced a file declaring {wanted_unit!r} whose volume "
        f"is the closed form {fixture.expected_volume_mm3:.6f} mm3. Tried {tried}. Not written."
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dir", type=Path, default=DEFAULT_DIR, help="output directory")
    parser.add_argument(
        "--ensure", action="store_true", help="write only the fixtures that are missing"
    )
    parser.add_argument("--force", action="store_true", help="rewrite even if present")
    parser.add_argument("--ref", action="append", help="limit to these refs")
    args = parser.parse_args(argv)

    if not (args.ensure or args.force):
        parser.error("pass --ensure (create what is missing) or --force (rewrite)")

    args.dir.mkdir(parents=True, exist_ok=True)
    wanted = [f for f in FIXTURES if not args.ref or f.ref in args.ref]

    wrote = 0
    for fixture in wanted:
        path = args.dir / fixture.filename
        if path.exists() and not args.force:
            print(f"  {fixture.ref}: present, left alone")
            continue

        volume = write_fixture(fixture, path)
        expected = fixture.expected_volume_mm3
        drift = abs(volume - expected)
        print(f"  {fixture.ref}: {fixture.description}")
        print(f"    closed form {expected:.6f} mm3 | OCCT {volume:.6f} mm3 | delta {drift:.9f}")
        # A fixture whose volume does not match its own arithmetic is worse than
        # no fixture: it would be committed as ground truth and be wrong.
        if drift > 1e-6 * max(expected, 1.0):
            raise SystemExit(f"{fixture.ref}: volume disagrees with the closed form, not written")
        wrote += 1

    print(f"generated {wrote} fixture(s) into {args.dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
