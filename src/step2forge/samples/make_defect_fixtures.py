"""Broken shapes for the healer's tests, built in memory and never committed.

Real parts are usually valid as exported, so a repair path rarely meets broken
input. Each builder here makes one defect the repair levels exist for, from a
10 mm cube, and states the level that should repair it:

* ``unsewn_box``     — six loose faces, no shell: L2 (sewing).
* ``displaced_face`` — six faces, one lifted by a hair: L2 (sewing tolerance).
* ``reversed_face``  — a closed solid with one face flipped: L1 (ShapeFix).
* ``lone_face``      — one face: nothing to heal into a solid.

Needs the real kernel; OCC is imported inside each builder.
"""

from __future__ import annotations

SIZE = 10.0
# Lifted well inside L2's sewing tolerance (heal.SEW_TOL_FRACTION x the
# diagonal = 1.7e-3 here) and far outside OCCT's default 1e-7 edge tolerance.
DISPLACEMENT = 5e-4


def _box():
    from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox

    return BRepPrimAPI_MakeBox(SIZE, SIZE, SIZE).Shape()


def _faces(shape) -> list:
    from OCC.Core.TopAbs import TopAbs_FACE
    from OCC.Core.TopExp import TopExp_Explorer
    from OCC.Core.TopoDS import topods

    out = []
    exp = TopExp_Explorer(shape, TopAbs_FACE)
    while exp.More():
        out.append(topods.Face(exp.Current()))
        exp.Next()
    return out


def _compound(shapes: list):
    from OCC.Core.BRep import BRep_Builder
    from OCC.Core.TopoDS import TopoDS_Compound

    comp, builder = TopoDS_Compound(), BRep_Builder()
    builder.MakeCompound(comp)
    for s in shapes:
        builder.Add(comp, s)
    return comp


def _copied(face):
    """A face with its own edges, sharing nothing with its old neighbours."""
    from OCC.Core.BRepBuilderAPI import BRepBuilderAPI_Copy

    return BRepBuilderAPI_Copy(face).Shape()


def unsewn_box():
    return _compound([_copied(f) for f in _faces(_box())])


def displaced_face():
    from OCC.Core.BRepBuilderAPI import BRepBuilderAPI_Transform
    from OCC.Core.gp import gp_Trsf, gp_Vec

    faces = [_copied(f) for f in _faces(_box())]
    trsf = gp_Trsf()
    trsf.SetTranslation(gp_Vec(0.0, 0.0, DISPLACEMENT))
    faces[0] = BRepBuilderAPI_Transform(faces[0], trsf, True).Shape()
    return _compound(faces)


def reversed_face():
    from OCC.Core.BRep import BRep_Builder
    from OCC.Core.TopoDS import TopoDS_Shell, TopoDS_Solid

    faces = _faces(_box())
    builder = BRep_Builder()
    shell = TopoDS_Shell()
    builder.MakeShell(shell)
    for i, f in enumerate(faces):
        builder.Add(shell, f.Reversed() if i == 0 else f)
    shell.Closed(True)
    solid = TopoDS_Solid()
    builder.MakeSolid(solid)
    builder.Add(solid, shell)
    return solid


def lone_face():
    return _faces(_box())[0]


# name -> (builder, the level decide() must pick; None for unhealable)
DEFECTS = {
    "unsewn_box": (unsewn_box, "L2"),
    "displaced_face": (displaced_face, "L2"),
    "reversed_face": (reversed_face, "L1"),
    "lone_face": (lone_face, None),
}


def make_products_only_step(directory):
    """Write a STEP assembly whose parts carry no solid, and return its path.

    The product tree is real — one assembly holding two named parts — but each
    part is a single edge, so there is nothing to measure a volume of. A reader
    must report the structure and must not invent a volume for it.
    """
    from pathlib import Path

    from OCC.Core.BRepBuilderAPI import BRepBuilderAPI_MakeEdge
    from OCC.Core.gp import gp_Pnt, gp_Trsf, gp_Vec
    from OCC.Core.TDataStd import TDataStd_Name
    from OCC.Core.TDocStd import TDocStd_Document
    from OCC.Core.TopLoc import TopLoc_Location
    from OCC.Core.XCAFDoc import XCAFDoc_DocumentTool

    from ..step_write import write_step

    doc = TDocStd_Document("products-only")
    tool = XCAFDoc_DocumentTool.ShapeTool(doc.Main())
    root = tool.NewShape()
    TDataStd_Name.Set(root, "Empty Assembly")
    for index, name in enumerate(("Part One", "Part Two")):
        edge = BRepBuilderAPI_MakeEdge(gp_Pnt(0, 0, 0), gp_Pnt(10, 0, 0)).Edge()
        label = tool.AddShape(edge, False)
        TDataStd_Name.Set(label, name)
        placement = gp_Trsf()
        placement.SetTranslation(gp_Vec(0.0, 20.0 * index, 0.0))
        tool.AddComponent(root, label, TopLoc_Location(placement))
    tool.UpdateAssemblies()

    path = Path(directory) / "products_only.step"
    write_step(doc, path, "MM", "AP214IS")
    return path
