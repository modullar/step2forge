"""Which sides of a part a tool can reach each hole from (``geometry.hole_groups``).

The extraction carried holes only as a count (``hole_count``). A process plan
needs to know where they open: a part drilled from one side is one setup, a part with
blind holes from two sides is two. This module answers that per hole and groups
the answers for the extraction's per-row ``geometry`` dict.

Two layers, like ``features``:

* **Pure** — ``direction_label``, ``hole_entry`` and ``merge_groups`` turn one
  hole's axis, diameter, depth and open ends into the payload, testable without
  a kernel.
* **Kernel** — ``measure`` finds the holes with ``features.hole_groups`` (full
  turns only, the same holes ``features`` lists) and decides each end with
  ``open_ends``.

Rules (v1, "open ends only"):

* **An end is open when a tool of the hole's own diameter can leave through
  it.** ``open_ends`` probes a disc just past each end of the hole's feature
  (its cylinder faces plus the cones and floors ``features`` attached to it):
  the centre and eight points at 0.8 r, all of which must lie outside the solid.
  A flat floor, a drill point or the step under a counterbore closes the end;
  the open top of a counterbore opens the smaller hole below it.
* **A direction names the side the tool comes from**: an open end at the high
  end of the axis is reached from that side, so it is labelled with ``+axis``.
  An axis within 1e-6 of X, Y or Z gets ``+X`` … ``-Z``; any other is
  ``"other"``, and ``direction_vectors`` keeps the vector so it stays countable.
* **Through = both ends open.** That can differ from the ``through`` of the
  feature listing (which means "no floor or drill point found"): a counterbore
  is blind here, through there. The listing is unchanged.
* **Not checked**: whether anything else on the part blocks the straight path
  to an open end (an overhang, a wall, a cross bore the end opens into). A hole
  that ends in another hole's void reads as open at that end.
* **Not capped.** The ``MAX_FEATURES_PER_PART`` limit applies to the feature
  listing only; every full-turn hole is classified here.

Lengths in the payload are mm whatever the file declares; the axis is a unit
vector in the part's own frame (``step_bom`` measures the XCAF prototype).
"""

from __future__ import annotations

import math

from . import brep, features
from . import step_bom as sb

# |component| at least this close to 1 makes an axis X, Y or Z.
AXIS_ALIGNED_TOLERANCE = 1e-6
# The probe disc: its radius as a share of the hole's, and how many rim points.
PROBE_RADIUS_FRACTION = 0.8
PROBE_RIM_POINTS = 8
# How far past an end the disc sits: a share of the radius, never under ten
# kernel tolerances, so the probe clears the end face without reaching far.
PROBE_OFFSET_FRACTION = 0.02
# Points sampled per edge when measuring a face's axial extent.
_EDGE_SAMPLES = 17
# Payload rounding: lengths to 1e-3 mm (the feature-id grid), vectors to 1e-6.
_MM_DECIMALS = 3
_VECTOR_DECIMALS = 6

_AXIS_NAMES = ("X", "Y", "Z")


# ── pure ────────────────────────────────────────────────────────────────


def _clean(x: float, digits: int) -> float:
    value = round(x, digits)
    return 0.0 if value == 0 else value  # no "-0.0" in the payload


def direction_label(vector) -> str:
    """``+X`` … ``-Z`` for a vector along a world axis, else ``"other"``."""
    for name, component in zip(_AXIS_NAMES, vector, strict=True):
        if abs(component) >= 1.0 - AXIS_ALIGNED_TOLERANCE:
            return ("+" if component > 0 else "-") + name
    return "other"


def hole_entry(
    diameter_mm: float,
    axis: tuple[float, float, float],
    lo_open: bool,
    hi_open: bool,
    depth_mm: float,
) -> dict:
    """One hole's payload entry (``quantity`` 1).

    ``axis`` is the canonical direction (first non-zero component positive);
    ``hi_open`` is the end toward ``+axis``. The ``+axis`` direction comes
    first, so a Z through hole reads ``["+Z", "-Z"]``. A hole with no open end
    (an internal void) has no direction and counts as blind.
    """
    unit_axis = [_clean(c, _VECTOR_DECIMALS) for c in axis]
    signs = [sign for sign, is_open in ((1.0, hi_open), (-1.0, lo_open)) if is_open]
    vectors = [[_clean(sign * c, _VECTOR_DECIMALS) for c in unit_axis] for sign in signs]
    through = lo_open and hi_open
    return {
        "diameter_mm": _clean(diameter_mm, _MM_DECIMALS),
        "axis": unit_axis,
        "directions": [direction_label(v) for v in vectors],
        "direction_vectors": vectors,
        "quantity": 1,
        "through": through,
        "depth_mm": None if through else _clean(depth_mm, _MM_DECIMALS),
    }


def _group_key(entry: dict) -> tuple:
    depth = entry["depth_mm"]
    return (
        tuple(entry["axis"]),
        entry["diameter_mm"],
        tuple(entry["directions"]),
        tuple(tuple(v) for v in entry["direction_vectors"]),
        entry["through"],
        -1.0 if depth is None else depth,
    )


def merge_groups(entries: list[dict]) -> list[dict]:
    """Holes with every field equal but ``quantity`` become one group.

    Sorted by axis, then diameter, directions and depth, so the same part
    always serialises the same way.
    """
    groups: dict[tuple, dict] = {}
    for entry in entries:
        key = _group_key(entry)
        if key in groups:
            groups[key]["quantity"] += entry["quantity"]
        else:
            groups[key] = {**entry}
    return [groups[key] for key in sorted(groups)]


# ── kernel adapter ──────────────────────────────────────────────────────


def _dot(a, b) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


def _normalised(v) -> tuple[float, float, float]:
    n = math.sqrt(_dot(v, v))
    return (v[0] / n, v[1] / n, v[2] / n)


def _perpendicular_frame(a) -> tuple[tuple, tuple]:
    """Two unit vectors perpendicular to ``a`` and to each other."""
    helper = (1.0, 0.0, 0.0) if abs(a[0]) < 0.9 else (0.0, 1.0, 0.0)
    e1 = _normalised(
        (
            a[1] * helper[2] - a[2] * helper[1],
            a[2] * helper[0] - a[0] * helper[2],
            a[0] * helper[1] - a[1] * helper[0],
        )
    )
    e2 = (
        a[1] * e1[2] - a[2] * e1[1],
        a[2] * e1[0] - a[0] * e1[2],
        a[0] * e1[1] - a[1] * e1[0],
    )
    return e1, e2


def _face_points(face) -> list[tuple[float, float, float]]:
    """The face's vertices and points along its non-degenerate edges.

    ``features.boundary_points`` samples every edge; a drill point's apex is a
    degenerate edge, so this skips those and keeps the vertex instead.
    """
    from OCC.Core.BRep import BRep_Tool
    from OCC.Core.BRepAdaptor import BRepAdaptor_Curve
    from OCC.Core.TopAbs import TopAbs_EDGE, TopAbs_VERTEX
    from OCC.Core.TopExp import TopExp_Explorer
    from OCC.Core.TopoDS import topods

    points = []
    ex = TopExp_Explorer(face, TopAbs_VERTEX)
    while ex.More():
        p = BRep_Tool.Pnt(topods.Vertex(ex.Current()))
        points.append((p.X(), p.Y(), p.Z()))
        ex.Next()
    ex = TopExp_Explorer(face, TopAbs_EDGE)
    while ex.More():
        edge = topods.Edge(ex.Current())
        if not BRep_Tool.Degenerated(edge):
            curve = BRepAdaptor_Curve(edge)
            a, b = curve.FirstParameter(), curve.LastParameter()
            for k in range(_EDGE_SAMPLES):
                p = curve.Value(a + (b - a) * k / (_EDGE_SAMPLES - 1))
                points.append((p.X(), p.Y(), p.Z()))
        ex.Next()
    return points


def _disc_is_clear(classifier, centre, a, radius: float, tol: float) -> bool:
    """Whether the probe disc around ``centre`` (normal ``a``) is outside the solid."""
    from OCC.Core.gp import gp_Pnt
    from OCC.Core.TopAbs import TopAbs_OUT

    e1, e2 = _perpendicular_frame(a)
    rim = PROBE_RADIUS_FRACTION * radius
    probes = [centre]
    for k in range(PROBE_RIM_POINTS):
        angle = 2.0 * math.pi * k / PROBE_RIM_POINTS
        c, s = math.cos(angle), math.sin(angle)
        probes.append(tuple(centre[i] + rim * (c * e1[i] + s * e2[i]) for i in range(3)))
    for p in probes:
        classifier.Perform(gp_Pnt(*p), tol)
        if classifier.State() != TopAbs_OUT:
            return False
    return True


def open_ends(hole: features.Hole, faces: list, classifier, tol: float) -> tuple[bool, bool]:
    """(low end open, high end open) along the hole's canonical axis.

    The hole's feature runs from its lowest to its highest face point along
    the axis; a disc is probed just past each end (module docstring).
    """
    canonical = _normalised(hole.axis6[:3])
    a = _normalised(hole.axis_dir)
    if _dot(a, canonical) < 0:
        a = (-a[0], -a[1], -a[2])
    members = [*hole.cyl_faces, *hole.cone_faces, *hole.floor_faces]
    ts = [_dot(p, a) for i in members for p in _face_points(faces[i])]
    lo, hi = min(ts), max(ts)
    offset = max(10.0 * tol, PROBE_OFFSET_FRACTION * hole.radius)
    p0 = hole.axis_point
    base = _dot(p0, a)

    def centre(t: float) -> tuple[float, float, float]:
        return tuple(p0[i] + (t - base) * a[i] for i in range(3))

    return (
        _disc_is_clear(classifier, centre(lo - offset), a, hole.radius, tol),
        _disc_is_clear(classifier, centre(hi + offset), a, hole.radius, tol),
    )


def _solid_entries(solid, unit_cm: float) -> list[dict]:
    from OCC.Core.BRepClass3d import BRepClass3d_SolidClassifier

    faces, records = features.face_records(solid, unit_cm)
    holes = features.hole_groups(records, unit_cm)
    if not holes:
        return []
    tol = max(1e-7, 1e-6 * max(sb._raw_bbox_extents(solid)))
    # Built once per solid: Perform reuses its acceleration structure
    # (features.plane_pair_check measured 35 ms per construction).
    classifier = BRepClass3d_SolidClassifier(solid)
    unit_mm = unit_cm * 10.0
    entries = []
    for hole in holes:
        lo_open, hi_open = open_ends(hole, faces, classifier, tol)
        entries.append(
            hole_entry(
                2.0 * hole.radius * unit_mm,
                hole.axis6[:3],
                lo_open,
                hi_open,
                hole.length * unit_mm,
            )
        )
    return entries


def measure(shape, unit_cm: float) -> list[dict]:
    """``geometry.hole_groups`` for one leaf shape (raw units, ``unit_cm`` cm each).

    Every distinct solid of the leaf is classified on its own and the results
    grouped together; a leaf with no solid has no hole to classify and gives
    ``[]``. Raises on a kernel failure — ``measure_geometry`` turns that into a
    null signal and a note.
    """
    entries: list[dict] = []
    for solid in brep.unique_solids_of(shape):
        entries.extend(_solid_entries(solid, unit_cm))
    return merge_groups(entries)
