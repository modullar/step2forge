#!/usr/bin/env python3
"""Build the three hole-direction test parts and their extraction.

One STEP assembly, ``HoleAccessParts``, holds three parts, each a block with
holes, in millimetres:

  HA-OneSide           60 x 40 x 10, three blind Ø5 x 6 and one blind Ø8 x 4,
                       all from +Z                       -> one setup
  HA-TwoSideBlind      60 x 40 x 20, two blind Ø6 x 8 from +Z and one from -Z
                                                         -> two setups
  HA-ThroughPlusBlind  40 x 40 x 20, one Ø6 through hole and, on the same
                       axis, a blind Ø12 x 5 counterbore from +Z -> one setup

``write(directory)`` writes ``hole_access_parts.step`` and runs the
``step2forge`` command line over it into ``hole_access_parts.json``, so the JSON
is the real kernel's output, not a hand-written shape.

Requires pythonocc-core. Run from the repo root:

    python -m step2forge.samples.make_hole_access_fixtures tests/fixtures/hole_access
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

STEP_NAME = "hole_access_parts.step"
JSON_NAME = "hole_access_parts.json"
ASSEMBLY = "HoleAccessParts"

# (name, block size, [(diameter, x, y, z_from, z_to)]) — each cut is a cylinder
# along +Z from z_from to z_to, run 1 mm past every face it opens through.
PARTS: list[tuple[str, tuple[float, float, float], list[tuple[float, ...]]]] = [
    (
        "HA-OneSide",
        (60.0, 40.0, 10.0),
        [
            (5.0, 10.0, 10.0, 4.0, 11.0),
            (5.0, 30.0, 10.0, 4.0, 11.0),
            (5.0, 50.0, 10.0, 4.0, 11.0),
            (8.0, 30.0, 28.0, 6.0, 11.0),
        ],
    ),
    (
        "HA-TwoSideBlind",
        (60.0, 40.0, 20.0),
        [
            (6.0, 15.0, 20.0, 12.0, 21.0),
            (6.0, 30.0, 20.0, 12.0, 21.0),
            (6.0, 45.0, 20.0, -1.0, 8.0),
        ],
    ),
    (
        "HA-ThroughPlusBlind",
        (40.0, 40.0, 20.0),
        [
            (6.0, 20.0, 20.0, -1.0, 21.0),
            (12.0, 20.0, 20.0, 15.0, 21.0),
        ],
    ),
]


def block_with_holes(size, cuts):
    """A box at the origin minus one +Z cylinder per cut."""
    from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pnt

    shape = BRepPrimAPI_MakeBox(*size).Shape()
    for diameter, x, y, z_from, z_to in cuts:
        tool = BRepPrimAPI_MakeCylinder(
            gp_Ax2(gp_Pnt(x, y, z_from), gp_Dir(0.0, 0.0, 1.0)), diameter / 2.0, z_to - z_from
        ).Shape()
        shape = BRepAlgoAPI_Cut(shape, tool).Shape()
    return shape


def build_document():
    """The XCAF document: one assembly, the three parts side by side."""
    from OCC.Core.gp import gp_Trsf, gp_Vec
    from OCC.Core.TDataStd import TDataStd_Name
    from OCC.Core.TDocStd import TDocStd_Document
    from OCC.Core.TopLoc import TopLoc_Location
    from OCC.Core.XCAFDoc import XCAFDoc_DocumentTool

    doc = TDocStd_Document("hole-access")
    tool = XCAFDoc_DocumentTool.ShapeTool(doc.Main())
    root = tool.NewShape()
    TDataStd_Name.Set(root, ASSEMBLY)
    x = 0.0
    for name, size, cuts in PARTS:
        label = tool.AddShape(block_with_holes(size, cuts), False)
        TDataStd_Name.Set(label, name)
        placement = gp_Trsf()
        placement.SetTranslation(gp_Vec(x, 0.0, 0.0))
        tool.AddComponent(root, label, TopLoc_Location(placement))
        x += size[0] + 20.0
    tool.UpdateAssemblies()
    return doc


def write(directory: Path) -> tuple[Path, Path]:
    """Write the STEP and its extraction into ``directory``."""
    from ..step_write import write_step  # noqa: PLC0415

    directory.mkdir(parents=True, exist_ok=True)
    step_path, json_path = directory / STEP_NAME, directory / JSON_NAME
    write_step(build_document(), step_path, "MM", "AP214IS")
    subprocess.run(
        [
            sys.executable,
            "-m",
            "step2forge.step_bom",
            str(step_path),
            "--json",
            str(json_path),
            "-o",
            str(directory / "hole_access_parts.bom.csv"),
            "--unit",
            "mm",
            "--quiet",
        ],
        check=True,
    )
    (directory / "hole_access_parts.bom.csv").unlink(missing_ok=True)
    (directory / "hole_access_parts.bom.rollup.csv").unlink(missing_ok=True)
    return step_path, json_path


if __name__ == "__main__":
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("tests/fixtures/hole_access")
    for path in write(out):
        print(f"wrote {path}")
