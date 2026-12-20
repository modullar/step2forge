"""B-rep measurement helpers shared by the geometry modules.

Each was measured on real parts and on the NIST samples. Everything here is in the shape's
own (raw) coordinates; callers convert with the unit they loaded at.

OCC symbols beyond the ones ``conftest.py`` stubs are imported inside the
functions, so a stub-lane module may import this one.
"""

from __future__ import annotations

import math

from . import step_bom as sb

# Two faces meeting along an edge are one tangent chain when their outward
# normals at the edge's midpoint agree to within this cosine (~1.1 degrees).
TANGENT_COS = 0.9998


def raw_volume(shape) -> float:
    props = sb.GProp_GProps()
    sb._volume_properties(shape, props)
    return props.Mass()


def raw_area(shape) -> float:
    props = sb.GProp_GProps()
    sb._surface_properties(shape, props)
    return props.Mass()


def faces_of(shape) -> list:
    """Distinct faces in OCCT's indexed order — the one numbering every
    detection step shares, and the one ``face_edges`` is keyed by."""
    from OCC.Core.TopAbs import TopAbs_FACE
    from OCC.Core.TopExp import topexp
    from OCC.Core.TopoDS import topods
    from OCC.Core.TopTools import TopTools_IndexedMapOfShape

    fmap = TopTools_IndexedMapOfShape()
    topexp.MapShapes(shape, TopAbs_FACE, fmap)
    return [topods.Face(fmap.FindKey(i)) for i in range(1, fmap.Size() + 1)]


def edge_faces(shape) -> tuple[list[set[int]], list[tuple[object, list[int]]]]:
    """(edge indices bounding each face, [(edge, face indices)] per edge).

    Built once from OCCT's edge->face ancestor map, so adjacency is a set
    intersection rather than a pairwise IsSame scan (which dominated op time on
    the NIST parts).
    """
    from OCC.Core.TopAbs import TopAbs_EDGE, TopAbs_FACE
    from OCC.Core.TopExp import topexp
    from OCC.Core.TopTools import (
        TopTools_IndexedDataMapOfShapeListOfShape,
        TopTools_IndexedMapOfShape,
        TopTools_ListIteratorOfListOfShape,
    )

    fmap = TopTools_IndexedMapOfShape()
    topexp.MapShapes(shape, TopAbs_FACE, fmap)
    emap = TopTools_IndexedDataMapOfShapeListOfShape()
    topexp.MapShapesAndAncestors(shape, TopAbs_EDGE, TopAbs_FACE, emap)
    bounds: list[set[int]] = [set() for _ in range(fmap.Size())]
    edges: list[tuple[object, list[int]]] = []
    for ei in range(1, emap.Size() + 1):
        owners: list[int] = []
        it = TopTools_ListIteratorOfListOfShape(emap.FindFromIndex(ei))
        while it.More():
            fi = fmap.FindIndex(it.Value()) - 1
            if fi not in owners:
                owners.append(fi)
            bounds[fi].add(ei)
            it.Next()
        edges.append((emap.FindKey(ei), owners))
    return bounds, edges


def _normal_on_edge(edge, face):
    """Outward unit normal of ``face`` at the midpoint of ``edge``, or None."""
    from OCC.Core.BRep import BRep_Tool
    from OCC.Core.BRepLProp import BRepLProp_SLProps
    from OCC.Core.TopoDS import topods

    edge = topods.Edge(edge)
    curve2d, first, last = BRep_Tool.CurveOnSurface(edge, face)
    if curve2d is None:
        return None
    uv = curve2d.Value((first + last) / 2.0)
    props = BRepLProp_SLProps(sb.BRepAdaptor_Surface(face), uv.X(), uv.Y(), 1, 1e-9)
    if not props.IsNormalDefined():
        return None
    d = props.Normal()
    n = (d.X(), d.Y(), d.Z())
    if face.Orientation() == sb.TopAbs_REVERSED:
        n = (-n[0], -n[1], -n[2])
    return n


def tangent_neighbours(faces: list, edges: list[tuple[object, list[int]]]) -> list[set[int]]:
    """For each face, the faces it meets tangentially (G1) along some edge.

    Measured, not read from the edge's regularity flag: imported shapes rarely
    carry one. A face whose normal cannot be evaluated simply has no tangent
    neighbour across that edge — the conservative answer, since a shorter chain
    only makes the ΔV guard stricter.
    """
    out: list[set[int]] = [set() for _ in faces]
    for edge, owners in edges:
        if len(owners) != 2:
            continue  # a seam (one face twice) or a non-manifold edge
        a, b = owners
        try:
            na = _normal_on_edge(edge, faces[a])
            nb = _normal_on_edge(edge, faces[b])
        except Exception:  # noqa: BLE001 — an unreadable edge is no tangency
            continue
        if na is None or nb is None:
            continue
        if na[0] * nb[0] + na[1] * nb[1] + na[2] * nb[2] >= TANGENT_COS:
            out[a].add(b)
            out[b].add(a)
    return out


def is_valid(shape) -> bool:
    from OCC.Core.BRepCheck import BRepCheck_Analyzer

    return bool(BRepCheck_Analyzer(shape).IsValid())


def unique_solids_of(shape) -> list:
    return sb.unique_solids(sb._solids_of(shape), [])[0]


def _bnd_add_optimal(shape, box) -> None:
    """The geometry's own box: ``brepbndlib.Add`` (``step_bom._bnd_add``)
    inflates it by the shape tolerance and B-spline pole hulls."""
    try:
        from OCC.Core.BRepBndLib import brepbndlib

        brepbndlib.AddOptimal(shape, box, False, False)
    except (ImportError, AttributeError, TypeError):
        from OCC.Core.BRepBndLib import brepbndlib_AddOptimal

        brepbndlib_AddOptimal(shape, box, False, False)


def raw_bbox(shape) -> tuple[float, float, float, float, float, float] | None:
    """(xmin, ymin, zmin, xmax, ymax, zmax) of the geometry, untolerated.

    The box of the geometry itself: edge and vertex tolerances can be far
    larger than the model's precision (a healed solid, an exported file
    written with loose tolerances), and a tolerance-inflated box puts the
    corners of two identical shapes apart by more than the 1e-5 x extent a
    comparison allows. Not ``_bnd_add``, which stays as it is:
    ``measure_geometry``'s ``bbox_cm`` goes through it, and changing that
    would change every extraction's bounding box.
    """
    box = sb.Bnd_Box()
    _bnd_add_optimal(shape, box)
    if box.IsVoid():
        return None
    return box.Get()


def describe(shape) -> dict:
    """Volume, area, bbox extents and corners (raw model units), validity,
    solids, faces. ``corners`` is (xmin, ymin, zmin, xmax, ymax, zmax): the
    extents alone cannot see a shape that moved without changing size."""
    try:
        bbox = list(sb._raw_bbox_extents(shape))
        corners = list(raw_bbox(shape))
    except Exception:  # noqa: BLE001 — a void box is reported, not raised
        bbox = corners = None
    return {
        "volume": raw_volume(shape),
        "area": raw_area(shape),
        "bbox": bbox,
        "corners": corners,
        "valid": is_valid(shape),
        "n_solids": len(unique_solids_of(shape)),
        "n_faces": len(faces_of(shape)),
    }


def rel(a: float, b: float) -> float:
    return abs(a - b) / abs(b) if b else (0.0 if a == b else math.inf)


def drift(before: dict, after: dict) -> dict:
    """Relative change of volume, area and the largest bbox-extent change."""
    bb = math.inf
    if before["bbox"] and after["bbox"]:
        bb = max(rel(x, y) for x, y in zip(after["bbox"], before["bbox"], strict=True))
    return {
        "volume": rel(after["volume"], before["volume"]),
        "area": rel(after["area"], before["area"]),
        "bbox": bb,
    }
