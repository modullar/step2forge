#!/usr/bin/env python3
"""make_sample_step.py — build a small XCAF STEP assembly for self-testing.

Produces a 2-level assembly exercising every edge case step_bom must handle:

  Widget (top assembly)
   +-- Bracket (sub-assembly, instantiated 2x)
   |     +-- Plate (1x)            solid -> has volume
   |     +-- Bolt  (4x)            solid, repeated instance -> qty=4
   +-- Cover (1x)                  solid
   +-- Gasket_Skin (1x)            SHELL only -> no volume, flagged

No materials are attached, as in the NIST test models, so material + mass
come out blank-and-flagged (the case the tests check).

Requires pythonocc-core. Run:
    python -m step2forge.samples.make_sample_step sample_widget.step

``make_hero_assembly`` below builds a second, more product-like assembly (a small
bearing block) that ships in ``models/`` as ``hero_assembly_mm.step``.
"""

import sys

from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Cut
from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pnt, gp_Trsf, gp_Vec
from OCC.Core.Interface import Interface_Static
from OCC.Core.STEPCAFControl import STEPCAFControl_Writer
from OCC.Core.STEPControl import STEPControl_AsIs
from OCC.Core.TDataStd import TDataStd_Name
from OCC.Core.TDocStd import TDocStd_Document
from OCC.Core.TopAbs import TopAbs_FACE
from OCC.Core.TopExp import TopExp_Explorer
from OCC.Core.TopLoc import TopLoc_Location
from OCC.Core.TopoDS import topods
from OCC.Core.XCAFDoc import XCAFDoc_DocumentTool

from .hero_spec import (
    BRACKET_BORE_D,
    BRACKET_SIZE,
    BRACKET_Z_HOLE_D,
    COLLAR_ID,
    COLLAR_OD,
    COLLAR_WIDTH,
    COVER_HOLE_D,
    COVER_SIZE,
    PLATE_CORNER_HOLE_D,
    PLATE_CORNER_HOLES,
    PLATE_CROSS_HOLE_D,
    PLATE_SIZE,
    SHAFT_D,
    SHAFT_LENGTH,
)


def _shape_tool(doc):
    return XCAFDoc_DocumentTool.ShapeTool(doc.Main())


def set_name(label, name):
    # pythonocc-core wants a plain Python str here (a TCollection_ExtendedString
    # wrapper does not match the binding overload).
    TDataStd_Name.Set(label, name)


def loc(dx=0.0, dy=0.0, dz=0.0):
    t = gp_Trsf()
    t.SetTranslation(gp_Vec(dx, dy, dz))
    return TopLoc_Location(t)


def first_face_shell(box_shape):
    """Return a single TopoDS_Face from a box — a non-solid (surface) part."""
    exp = TopExp_Explorer(box_shape, TopAbs_FACE)
    return topods.Face(exp.Current())


def build(path: str):
    Interface_Static.SetCVal("xstep.cascade.unit", "MM")
    doc = TDocStd_Document("sample-xcaf")  # plain string; no Application needed
    st = _shape_tool(doc)

    # --- leaf part definitions (solids) ---
    plate = st.AddShape(BRepPrimAPI_MakeBox(50.0, 30.0, 5.0).Shape(), False)
    set_name(plate, "Plate")
    bolt = st.AddShape(BRepPrimAPI_MakeBox(2.0, 2.0, 10.0).Shape(), False)
    set_name(bolt, "Bolt")
    cover = st.AddShape(BRepPrimAPI_MakeBox(50.0, 30.0, 8.0).Shape(), False)
    set_name(cover, "Cover")

    # --- non-solid (shell/surface) part ---
    skin_face = first_face_shell(BRepPrimAPI_MakeBox(50.0, 30.0, 1.0).Shape())
    skin = st.AddShape(skin_face, False)
    set_name(skin, "Gasket_Skin")

    # --- sub-assembly: Bracket = 1 Plate + 4 Bolts ---
    bracket = st.NewShape()
    set_name(bracket, "Bracket")
    st.AddComponent(bracket, plate, loc(0, 0, 0))
    for i in range(4):
        st.AddComponent(bracket, bolt, loc(5 + i * 10, 5, 5))

    # --- top assembly: Widget = 2 Brackets + 1 Cover + 1 Gasket_Skin ---
    widget = st.NewShape()
    set_name(widget, "Widget")
    st.AddComponent(widget, bracket, loc(0, 0, 0))
    st.AddComponent(widget, bracket, loc(0, 60, 0))
    st.AddComponent(widget, cover, loc(0, 0, 40))
    st.AddComponent(widget, skin, loc(0, 0, 50))

    st.UpdateAssemblies()

    writer = STEPCAFControl_Writer()
    writer.Transfer(doc, STEPControl_AsIs)
    if writer.Write(path) != 1:  # IFSelect_RetDone == 1
        raise RuntimeError(f"failed to write STEP: {path}")
    print(f"Wrote sample assembly: {path}")


# --------------------------------------------------------------------------- #
# Hero assembly: a small bearing block, in millimetres (dimensions: hero_spec)
# --------------------------------------------------------------------------- #


def _drilled(shape, x, y, z, direction, diameter, length):
    """Cut a cylinder starting at (x, y, z) along ``direction``."""
    axis = gp_Ax2(gp_Pnt(x, y, z), gp_Dir(*direction))
    drill = BRepPrimAPI_MakeCylinder(axis, diameter / 2.0, length).Shape()
    return BRepAlgoAPI_Cut(shape, drill).Shape()


def _hero_parts():
    plate = BRepPrimAPI_MakeBox(*PLATE_SIZE).Shape()
    for x, y in PLATE_CORNER_HOLES:
        plate = _drilled(plate, x, y, -1.0, (0, 0, 1), PLATE_CORNER_HOLE_D, PLATE_SIZE[2] + 2)
    plate = _drilled(plate, 60.0, -1.0, 5.0, (0, 1, 0), PLATE_CROSS_HOLE_D, PLATE_SIZE[1] + 2)

    bracket = BRepPrimAPI_MakeBox(*BRACKET_SIZE).Shape()
    bracket = _drilled(bracket, -1.0, 30.0, 25.0, (1, 0, 0), BRACKET_BORE_D, BRACKET_SIZE[0] + 2)
    for y in (8.0, 52.0):
        bracket = _drilled(bracket, 5.0, y, -1.0, (0, 0, 1), BRACKET_Z_HOLE_D, BRACKET_SIZE[2] + 2)

    shaft = BRepPrimAPI_MakeCylinder(
        gp_Ax2(gp_Pnt(0, 0, 0), gp_Dir(1, 0, 0)), SHAFT_D / 2.0, SHAFT_LENGTH
    ).Shape()

    collar = BRepPrimAPI_MakeCylinder(
        gp_Ax2(gp_Pnt(0, 0, 0), gp_Dir(1, 0, 0)), COLLAR_OD / 2.0, COLLAR_WIDTH
    ).Shape()
    collar = _drilled(collar, -1.0, 0.0, 0.0, (1, 0, 0), COLLAR_ID, COLLAR_WIDTH + 2)

    cover = BRepPrimAPI_MakeBox(*COVER_SIZE).Shape()
    for x, y in ((15.0, 8.0), (15.0, 52.0), (85.0, 8.0), (85.0, 52.0)):
        cover = _drilled(cover, x, y, -1.0, (0, 0, 1), COVER_HOLE_D, COVER_SIZE[2] + 2)
    return plate, bracket, shaft, collar, cover


def make_hero_assembly(path: str):
    """Write the bearing-block assembly (millimetres) to ``path``."""
    from pathlib import Path

    from ..step_write import write_step

    doc = TDocStd_Document("hero-assembly")
    st = _shape_tool(doc)
    plate_s, bracket_s, shaft_s, collar_s, cover_s = _hero_parts()

    plate = st.AddShape(plate_s, False)
    set_name(plate, "Base Plate")
    bracket = st.AddShape(bracket_s, False)
    set_name(bracket, "Bracket")
    shaft = st.AddShape(shaft_s, False)
    set_name(shaft, "Shaft")
    collar = st.AddShape(collar_s, False)
    set_name(collar, "Collar")
    cover = st.AddShape(cover_s, False)
    set_name(cover, "Cover")

    # Sub-assembly: the shaft with a retaining collar at each end of its span.
    # Placed in assembly coordinates so the parts sit where they would in use.
    shaft_assembly = st.NewShape()
    set_name(shaft_assembly, "Shaft Assembly")
    st.AddComponent(shaft_assembly, shaft, loc(5, 40, 35))
    st.AddComponent(shaft_assembly, collar, loc(30, 40, 35))
    st.AddComponent(shaft_assembly, collar, loc(82, 40, 35))

    top = st.NewShape()
    set_name(top, "Bearing Block")
    st.AddComponent(top, plate, loc(0, 0, 0))
    st.AddComponent(top, bracket, loc(20, 10, 10))
    st.AddComponent(top, bracket, loc(90, 10, 10))
    st.AddComponent(top, shaft_assembly, loc(0, 0, 0))
    st.AddComponent(top, cover, loc(10, 10, 50))
    st.UpdateAssemblies()

    write_step(doc, Path(path), "MM", "AP214IS")
    print(f"Wrote hero assembly: {path}")


if __name__ == "__main__":
    out = sys.argv[1] if len(sys.argv) > 1 else "sample_widget.step"
    build(out)
