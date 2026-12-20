"""Features of one solid: full-revolution holes, walls, and its flat faces
and outer cylinders.

Two layers, so the decision logic is testable without a kernel:

* ``face_records`` (OCC) reads a solid into plain ``FaceRecord`` values: type,
  plane or axis geometry, area, bounding edges and tangent neighbours.
* Everything else is pure over those records: ``hole_groups``,
  ``wall_candidates``, ``tangent_chain``, ``feature_id`` and the payload.

Rules:

* **Holes are full turns only.** Concave cylinders group by axis and radius
  (``step_bom._canonical_hole_axis``), and a group is a hole only when its faces
  cover at least ``FULL_REVOLUTION_FRACTION`` of 2π. Partial arcs (bend radii,
  curved clips, fillets) are never reported as holes. Coaxial cones touching
  the group (countersinks, drill points) and planar floors whose every edge
  borders it (a blind hole's bottom) belong to it.
* **A wall's side is a tangent chain.** A wall's side is the chain of faces
  tangent to one another (a bend radius and the flanges either side of it
  form one smooth surface), and its area is the chain's area.
* **Faces carry a u/v frame.** A planar face is reported with axes as close to
  the world's as the face allows (``face_frame``) and its extent along each,
  so "20 mm from the left edge" is a (u, v). The listing has its own cap for
  faces (``MAX_FACES_PER_PART``, largest first) beside the 40 holes and walls,
  but every flat face is detected and can be found by id. An outer cylinder is
  kept too, with no frame.
* **Ids are geometry, not face order:** ``f"{kind}-{sha256(geometry in mm,
  rounded to 1e-3)[:10]}"``, so the same feature gets the same id on every
  read, in every unit, whatever other features the part has.
* **The listing is plain data.** ``Detected.payload`` returns one dict per
  feature. A caller may pass an ``annotate`` callable to add its
  own fields to each one; it receives the feature object and the part's face
  count, so it can decide from the same facts the detection used.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable
from dataclasses import dataclass, field

from . import brep
from . import step_bom as sb
from .contract import (
    FULL_REVOLUTION_FRACTION,
    MAX_FACES_PER_PART,
    MAX_FEATURES_PER_PART,
    MAX_WALL_DEPTH_FRACTION,
)

# Anti-parallel planes: normals within ~0.08 degrees of opposite.
_ANTIPARALLEL_DOT = -0.999999
# Rounding of every length in a feature id: 1e-3 mm.
_ID_DECIMALS = 3
# A cone whose small end is below this fraction of the hole radius is a drill
# point: the hole ends in it, so it is blind.
_DRILL_POINT_FRACTION = 0.05
SIDE_INNER, SIDE_OUTER = "inner", "outer"
SIDE_POS, SIDE_NEG = "pos", "neg"


# ── records ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class FaceRecord:
    """One face, reduced to what detection needs. Lengths are raw model units;
    ``axis6`` is ``_canonical_hole_axis``'s direction + foot (cm), radius
    excluded."""

    index: int
    kind: str  # "plane" | "cylinder" | "cone" | "other"
    area: float
    edges: frozenset[int] = frozenset()
    tangent: frozenset[int] = frozenset()
    # plane: outward unit normal and n·p
    normal: tuple[float, float, float] | None = None
    offset: float | None = None
    # cylinder / cone
    axis6: tuple | None = None
    radius: float | None = None
    concave: bool | None = None
    interval: tuple[float, float] | None = None  # axial extent along axis6's direction
    uspan: float | None = None
    # cylinder: the face's own axis, unrounded (raw units), for any geometry
    # that must sit exactly on the hole: axis6 is a grouping key, rounded.
    axis_dir: tuple[float, float, float] | None = None
    axis_point: tuple[float, float, float] | None = None
    # cone only: radii at the two ends and the axial length
    cone_radii: tuple[float, float] | None = None
    cone_length: float | None = None


@dataclass
class Hole:
    id: str
    axis6: tuple
    radius: float
    envelope_radius: float
    length: float
    through: bool
    cyl_faces: list[int]
    cone_faces: list[int]
    floor_faces: list[int]
    expected_dv: float  # raw units**3, πr²L plus the cones' frusta
    # One member face's unrounded axis (raw units); None on hand-built records.
    axis_dir: tuple[float, float, float] | None = None
    axis_point: tuple[float, float, float] | None = None
    # A face outside the hole is tangent to its cylinder (an edge fillet), so
    # the bore's surface continues smoothly into it.
    blended: bool = False
    # The cylinder faces' total area (raw units**2); 0.0 on hand-built records.
    cyl_area: float = 0.0

    kind = "hole"

    @property
    def mean_length(self) -> float:
        """The bore's mean length along its axis: its wall area over 2πr. An
        exit on a slanted face, or a cross bore, makes the axial extent
        (``length``) overstate the volume; the area does not."""
        if self.cyl_area > 0:
            return self.cyl_area / (2.0 * math.pi * self.radius)
        return self.length

    @property
    def plain(self) -> bool:
        """One cylinder end to end: no countersink, drill point, floor or edge
        blend, so its surface is its cylinder faces alone."""
        return not self.cone_faces and not self.floor_faces and not self.blended


@dataclass
class Wall:
    id: str
    surface: str  # "cylinder" | "plane"
    thickness: float  # raw units
    sides: dict[str, list[int]]  # side id -> the tangent chain that forms that side
    side_areas: dict[str, float]
    default_side: str
    # Each side's surface: ("cylinder", axis6, radius) or ("plane", outward
    # normal, offset), so each side can be compared with other surfaces on
    # its own, apart from the wall's id.
    side_geom: dict[str, tuple] = field(default_factory=dict)
    # Per side, one (area, radius, concave) per face of its chain; radius and
    # concave are None on a face that is not a cylinder. On a curved chain the
    # area alone does not describe the surface; these terms do.
    side_terms: dict[str, list[tuple]] = field(default_factory=dict)

    kind = "wall"


@dataclass
class Face:
    """One flat face with its in-face frame (raw units), or an outer cylinder.

    ``point(u, v)`` is ``origin + u·u_axis + v·v_axis``: the origin is the
    face's min-u/min-v corner, so u and v run from 0 to the extents. A curved
    face has no frame; it is listed by id and area only."""

    id: str
    index: int
    surface: str  # "plane" | "cylinder"
    area: float
    normal: tuple[float, float, float] | None = None  # outward
    origin: tuple[float, float, float] | None = None
    u_axis: tuple[float, float, float] | None = None
    v_axis: tuple[float, float, float] | None = None
    u_extent: float | None = None
    v_extent: float | None = None

    kind = "face"

    def point(self, u: float, v: float) -> tuple[float, float, float]:
        assert self.origin and self.u_axis and self.v_axis
        return tuple(  # type: ignore[return-value]
            o + u * a + v * b for o, a, b in zip(self.origin, self.u_axis, self.v_axis, strict=True)
        )


# ── pure helpers ────────────────────────────────────────────────────────


def merged_length(intervals: list[tuple[float, float]]) -> float:
    """Total length covered by the union of 1-D intervals."""
    total, cur = 0.0, None
    for lo, hi in sorted(intervals):
        if cur is None or lo > cur[1]:
            if cur:
                total += cur[1] - cur[0]
            cur = [lo, hi]
        else:
            cur[1] = max(cur[1], hi)
    if cur:
        total += cur[1] - cur[0]
    return total


def covers_full_turn(arcs: list[tuple[tuple[float, float], float]]) -> bool:
    """True when some axial position is wrapped by ``FULL_REVOLUTION_FRACTION``
    of a turn.

    ``arcs`` holds ((t0, t1) axial interval, angular span) per face. Summing
    every face's span wherever it sits along the axis counted two half arcs at
    different heights (a U-channel's ends, a bore broken by a cross slot on
    alternate sides) as one closed hole. The faces of a valid solid cannot
    overlap angularly at one axial position, so the spans of the faces covering
    one axial slice add up to that slice's coverage.
    """
    cuts = sorted({t for (lo, hi), _ in arcs for t in (lo, hi)})
    for lo, hi in zip(cuts, cuts[1:], strict=False):  # noqa: RUF007
        if hi <= lo:
            continue
        mid = (lo + hi) / 2.0
        if sum(span for (a, b), span in arcs if a <= mid <= b) >= (
            2.0 * math.pi * FULL_REVOLUTION_FRACTION
        ):
            return True
    return False


def tangent_chain(seeds: list[int], faces: list[FaceRecord]) -> list[int]:
    """Every face reachable from ``seeds`` across tangent edges, sorted."""
    seen = set(seeds)
    stack = list(seeds)
    while stack:
        for nb in faces[stack.pop()].tangent:
            if nb not in seen:
                seen.add(nb)
                stack.append(nb)
    return sorted(seen)


def _r(x: float) -> float:
    v = round(x, _ID_DECIMALS)
    return 0.0 if v == 0 else v  # no "-0.0" in an id


def feature_id(kind: str, geometry: list) -> str:
    """``f"{kind}-{sha256(geometry)[:10]}"`` over lengths already in mm."""
    canon = [_r(x) if isinstance(x, float) else x for x in geometry]
    digest = hashlib.sha256(json.dumps([kind, canon]).encode()).hexdigest()
    return f"{kind}-{digest[:10]}"


def _canonical_direction(
    n: tuple[float, float, float],
) -> tuple[tuple[float, ...], float]:
    """(n with its first non-zero component positive, the sign applied)."""
    for comp in n:
        if abs(comp) > 1e-9:
            sign = 1.0 if comp > 0 else -1.0
            return tuple(round(sign * x, 6) + 0.0 for x in n), sign
    return tuple(n), 1.0


def _axis_mm(axis6: tuple) -> list[float]:
    """axis6 (direction, foot in cm) with the foot in mm."""
    return [*axis6[:3], *(c * 10.0 for c in axis6[3:6])]


# ── holes ───────────────────────────────────────────────────────────────


def hole_groups(faces: list[FaceRecord], unit_cm: float) -> list[Hole]:
    """Full-revolution concave cylinder groups, with their cones and floors."""
    unit_mm = unit_cm * 10.0
    groups: dict[tuple, dict] = {}
    for f in faces:
        if f.kind != "cylinder" or not f.concave:
            continue
        key = (*f.axis6, round(f.radius * unit_cm, sb._HOLE_AXIS_DECIMALS))
        g = groups.setdefault(
            key, {"radius": f.radius, "faces": [], "iv": [], "arcs": [], "axis": f}
        )
        g["faces"].append(f.index)
        g["iv"].append(f.interval)
        g["arcs"].append((f.interval, f.uspan))
    out: list[Hole] = []
    for key in sorted(groups):
        g = groups[key]
        if not covers_full_turn(g["arcs"]):
            continue  # an arc, a fillet, a bend, two ends of a slot: not a hole
        axis6 = key[:6]
        members = set(g["faces"])
        member_edges = frozenset().union(*(faces[i].edges for i in members))
        cones, cone_vol, envelope_r, pointed = [], 0.0, g["radius"], False
        for f in faces:
            if f.kind != "cone" or f.axis6 != axis6 or not (f.edges & member_edges):
                continue
            cones.append(f.index)
            r0, r1 = f.cone_radii
            # A face is its own angular share of the frustum: OCCT often splits a
            # countersink into two half cones, which counted it twice.
            share = f.uspan / (2.0 * math.pi) if f.uspan else 1.0
            cone_vol += share * math.pi / 3.0 * f.cone_length * (r0 * r0 + r0 * r1 + r1 * r1)
            envelope_r = max(envelope_r, abs(r0), abs(r1))
            pointed |= min(abs(r0), abs(r1)) <= _DRILL_POINT_FRACTION * g["radius"]
        feature = members | set(cones)
        feature_edges = frozenset().union(*(faces[i].edges for i in feature))
        floors = [
            f.index
            for f in faces
            if f.index not in feature and f.kind == "plane" and f.edges and f.edges <= feature_edges
        ]
        length = merged_length(g["iv"])
        blended = any(faces[i].tangent - members for i in members)
        diameter_mm = 2.0 * g["radius"] * unit_mm
        out.append(
            Hole(
                id=feature_id("hole", [*_axis_mm(axis6), diameter_mm]),
                axis6=axis6,
                radius=g["radius"],
                envelope_radius=envelope_r,
                length=length,
                through=not floors and not pointed,
                cyl_faces=sorted(members),
                cone_faces=sorted(cones),
                floor_faces=sorted(floors),
                expected_dv=math.pi * g["radius"] ** 2 * length + cone_vol,
                axis_dir=g["axis"].axis_dir,
                axis_point=g["axis"].axis_point,
                blended=blended,
                cyl_area=sum(faces[i].area for i in members),
            )
        )
    return out


# ── walls ───────────────────────────────────────────────────────────────

# (face index a, face index b, thickness) -> is there material between them,
# facing each other? Backed by BRepExtrema + BRepClass3d in the kernel.
PlanePairCheck = Callable[[int, int, float], bool]


def _chain_area(chain: list[int], faces: list[FaceRecord]) -> float:
    return sum(faces[i].area for i in chain)


def _chain_terms(chain: list[int], faces: list[FaceRecord]) -> list[tuple]:
    return [
        (faces[i].area, faces[i].radius, faces[i].concave)
        if faces[i].kind == "cylinder"
        else (faces[i].area, None, None)
        for i in chain
    ]


def _cylinder_walls(faces: list[FaceRecord], unit_cm: float, tol: float) -> list[Wall]:
    bins: dict[tuple, dict] = {}
    for f in faces:
        if f.kind != "cylinder":
            continue
        key = (f.axis6, round(f.radius / tol), f.concave)
        b = bins.setdefault(key, {"r": f.radius, "faces": [], "iv": []})
        b["faces"].append(f.index)
        b["iv"].append(f.interval)
    unit_mm = unit_cm * 10.0
    walls = []
    for (axis6, _, concave), inner in sorted(bins.items(), key=lambda kv: repr(kv[0])):
        if not concave:
            continue
        # The NEAREST coaxial outside that faces the bore: on a flanged or
        # stepped part a larger flange is coaxial too, and pairing with it
        # overstated the wall (and every percentage taken of it).
        outer = None
        for (axis6b, _, concave_b), cand in bins.items():
            if concave_b or axis6b != axis6 or cand["r"] <= inner["r"] + tol:
                continue
            lo = max(min(a for a, _ in inner["iv"]), min(a for a, _ in cand["iv"]))
            hi = min(max(b for _, b in inner["iv"]), max(b for _, b in cand["iv"]))
            if hi - lo <= tol:
                continue  # coaxial but never facing the bore
            if outer is None or cand["r"] < outer["r"]:
                outer = cand
        if outer is not None:
            sides = {
                SIDE_INNER: tangent_chain(inner["faces"], faces),
                SIDE_OUTER: tangent_chain(outer["faces"], faces),
            }
            thickness = outer["r"] - inner["r"]
            walls.append(
                Wall(
                    # Both diameters: a part can hold two bores inside one OD.
                    id=feature_id(
                        "wall",
                        [
                            "cylinder",
                            *_axis_mm(axis6),
                            2.0 * inner["r"] * unit_mm,
                            2.0 * outer["r"] * unit_mm,
                        ],
                    ),
                    surface="cylinder",
                    thickness=thickness,
                    sides=sides,
                    side_areas={k: _chain_area(v, faces) for k, v in sides.items()},
                    side_terms={k: _chain_terms(v, faces) for k, v in sides.items()},
                    default_side=SIDE_INNER,  # the bore: the side inside the part
                    side_geom={
                        SIDE_INNER: ("cylinder", axis6, inner["r"]),
                        SIDE_OUTER: ("cylinder", axis6, outer["r"]),
                    },
                )
            )
    return walls


def _plane_walls(
    faces: list[FaceRecord],
    unit_cm: float,
    max_extent: float,
    tol: float,
    material_between: PlanePairCheck,
) -> list[Wall]:
    # Coplanar faces (a face split by a hole, a slot) are one side.
    sets: dict[tuple, dict] = {}
    for f in faces:
        if f.kind != "plane":
            continue
        key = (tuple(round(x, 6) + 0.0 for x in f.normal), round(f.offset / tol))
        s = sets.setdefault(key, {"n": f.normal, "c": f.offset, "faces": [], "area": 0.0})
        s["faces"].append(f.index)
        s["area"] += f.area
    keys = sorted(sets, key=repr)
    unit_mm = unit_cm * 10.0
    walls = []
    for ai, ka in enumerate(keys):
        a = sets[ka]
        for kb in keys[ai + 1 :]:
            b = sets[kb]
            if sum(x * y for x, y in zip(a["n"], b["n"], strict=True)) > _ANTIPARALLEL_DOT:
                continue
            d = a["c"] + b["c"]  # outward normals opposite: the gap between them
            if d <= tol or d > MAX_WALL_DEPTH_FRACTION * max_extent:
                continue
            fa = max(a["faces"], key=lambda i: faces[i].area)
            fb = max(b["faces"], key=lambda i: faces[i].area)
            if not material_between(fa, fb, d):
                continue
            canon, sign = _canonical_direction(a["n"])
            # Offsets of both planes along the canonical normal, sorted: the
            # same physical slab whichever side was found first.
            pos_side, neg_side = (a, b) if sign > 0 else (b, a)
            levels = sorted([sign * a["c"], -sign * b["c"]])
            sides = {
                SIDE_POS: tangent_chain(pos_side["faces"], faces),
                SIDE_NEG: tangent_chain(neg_side["faces"], faces),
            }
            areas = {k: _chain_area(v, faces) for k, v in sides.items()}
            # The smaller side is the default side; the larger face is usually
            # the datum the part is drawn from.
            default = SIDE_NEG if areas[SIDE_NEG] < areas[SIDE_POS] * (1 - 1e-9) else SIDE_POS
            walls.append(
                Wall(
                    id=feature_id("wall", ["plane", *canon, *(lv * unit_mm for lv in levels)]),
                    surface="plane",
                    thickness=d,
                    sides=sides,
                    side_areas=areas,
                    side_terms={k: _chain_terms(v, faces) for k, v in sides.items()},
                    default_side=default,
                    side_geom={
                        SIDE_POS: ("plane", tuple(pos_side["n"]), pos_side["c"]),
                        SIDE_NEG: ("plane", tuple(neg_side["n"]), neg_side["c"]),
                    },
                )
            )
    return walls


def wall_candidates(
    faces: list[FaceRecord],
    unit_cm: float,
    max_extent: float,
    material_between: PlanePairCheck,
) -> list[Wall]:
    """Coaxial cylinder pairs and anti-parallel planar pairs, one per default
    side's chain: a bend radius and the flanges either side of it are one
    tangent chain, so they are one wall, reported once (planes first, the
    thinnest pair on a chain)."""
    tol = max(1e-7, 1e-6 * max_extent)
    # The thinnest plane pair on a chain is its wall: a face can also face a
    # farther parallel face (a step, the far side of a pocket), and that wider
    # pair must not shadow the wall it already had.
    walls = sorted(
        _plane_walls(faces, unit_cm, max_extent, tol, material_between),
        key=lambda w: w.thickness,
    )
    walls += _cylinder_walls(faces, unit_cm, tol)
    seen: set[frozenset[int]] = set()
    out = []
    for w in walls:
        chain = frozenset(w.sides[w.default_side])
        if chain in seen:
            continue
        seen.add(chain)
        out.append(w)
    return out


# ── faces ───────────────────────────────────────────────────────────────

_WORLD = ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))
# Normal components equal to this many decimals tie, and the world order breaks it.
_FRAME_DECIMALS = 9


def _unit(x: tuple[float, ...]) -> tuple[float, float, float]:
    n = math.sqrt(sum(c * c for c in x))
    return tuple(c / n + 0.0 for c in x)  # type: ignore[return-value]


def face_frame(normal) -> tuple[tuple[float, float, float], tuple[float, float, float]]:
    """(u, v) in the face, as close to world axes as it allows.

    u is the world axis most perpendicular to the normal (X before Y before Z
    on a tie), projected into the face; v is the face's other axis, pointing
    the way the next such world axis does. A face normal to Z gets u = +X and
    v = +Y on either side of the part, so "left" and "bottom" read the same on
    the top face and the bottom one; a face normal to X gets u = +Y, v = +Z."""
    n = _unit(normal)
    # Rounded before ranking: a kernel normal carries noise (6e-17 where 0 is
    # meant), and on a tie that noise, not the X-Y-Z order, would pick u — and
    # swap the extents, and so the face's id, from one read to the next.
    ranked = sorted(range(3), key=lambda i: (round(abs(n[i]), _FRAME_DECIMALS), i))
    w = _WORLD[ranked[0]]
    dot = sum(a * b for a, b in zip(w, n, strict=True))
    u = _unit(tuple(a - dot * b for a, b in zip(w, n, strict=True)))
    v = (
        n[1] * u[2] - n[2] * u[1],
        n[2] * u[0] - n[0] * u[2],
        n[0] * u[1] - n[1] * u[0],
    )
    if sum(a * b for a, b in zip(v, _WORLD[ranked[1]], strict=True)) < 0:
        v = (-v[0], -v[1], -v[2])
    return u, _unit(v)


def plane_face(record: FaceRecord, points: list[tuple], unit_cm: float) -> Face:
    """A planar face with its frame, from points along its boundary."""
    assert record.normal is not None and record.offset is not None
    n, c = record.normal, record.offset
    u, v = face_frame(n)
    us = [sum(a * b for a, b in zip(p, u, strict=True)) for p in points]
    vs = [sum(a * b for a, b in zip(p, v, strict=True)) for p in points]
    u0, v0 = min(us), min(vs)
    origin = tuple(c * a + u0 * b + v0 * d for a, b, d in zip(n, u, v, strict=True))
    unit_mm = unit_cm * 10.0
    face = Face(
        id="",
        index=record.index,
        surface="plane",
        area=record.area,
        normal=tuple(n),  # type: ignore[arg-type]
        origin=origin,  # type: ignore[arg-type]
        u_axis=u,
        v_axis=v,
        u_extent=max(us) - u0,
        v_extent=max(vs) - v0,
    )
    face.id = feature_id(
        "face",
        [
            "plane",
            *(round(x, 6) + 0.0 for x in n),
            *(x * unit_mm for x in origin),
            face.u_extent * unit_mm,
            face.v_extent * unit_mm,
        ],
    )
    return face


def curved_face(record: FaceRecord, unit_cm: float) -> Face:
    """A convex cylinder: listed with no frame, by id and area."""
    lo, hi = record.interval or (0.0, 0.0)
    unit_mm = unit_cm * 10.0
    return Face(
        id=feature_id(
            "face",
            [
                "cylinder",
                *_axis_mm(record.axis6),
                2.0 * (record.radius or 0.0) * unit_mm,
                lo * unit_mm,
                hi * unit_mm,
            ],
        ),
        index=record.index,
        surface="cylinder",
        area=record.area,
    )


# (face index) -> points along that face's boundary, raw units.
BoundarySampler = Callable[[int], list[tuple]]


def face_candidates(
    faces: list[FaceRecord], unit_cm: float, boundary: BoundarySampler
) -> list[Face]:
    """Every flat face and outer cylinder (a tube's or a cap's outside),
    largest first. All of them, not only the ``MAX_FACES_PER_PART`` the
    listing shows: every one can be found by id (``Detected.payload`` applies
    the cap)."""
    candidates = sorted(
        (f for f in faces if f.kind == "plane" or (f.kind == "cylinder" and f.concave is False)),
        key=lambda f: (-f.area, f.index),
    )
    out: list[Face] = []
    for f in candidates:
        out.append(
            plane_face(f, boundary(f.index), unit_cm)
            if f.kind == "plane"
            else curved_face(f, unit_cm)
        )
    return out


# ── payload ─────────────────────────────────────────────────────────────

_FACE_FIELDS_NONE = {
    "normal": None,
    "origin_mm": None,
    "u_axis": None,
    "v_axis": None,
    "u_extent_mm": None,
    "v_extent_mm": None,
}


# The hook a caller uses to add fields to each feature:
# (kind, the feature object, the payload, the part's face count) -> the dict
# to emit. The object is the ``Hole``, ``Wall`` or ``Face`` the payload was
# built from, so the caller decides from the same facts the detection used.
Annotator = Callable[[str, object, dict, int], dict]


def hole_payload(h: Hole, unit_cm: float, n_faces: int) -> dict:
    """The listing entry of one hole. ``n_faces`` is the part's face count, which
    the entry itself does not depend on; ``Detected.payload`` hands it to the
    annotator beside the entry."""
    unit_mm = unit_cm * 10.0
    return {
        "id": h.id,
        "kind": "hole",
        "diameter_mm": 2.0 * h.radius * unit_mm,
        "depth_mm": h.length * unit_mm,
        "through": h.through,
        "thickness_mm": None,
        "surface": None,
        "sides": None,
        "default_side": None,
        "area_mm2": None,
        **_FACE_FIELDS_NONE,
    }


def wall_payload(w: Wall, unit_cm: float, n_faces: int) -> dict:
    """The listing entry of one wall (``n_faces`` as in ``hole_payload``)."""
    unit_mm = unit_cm * 10.0
    return {
        "id": w.id,
        "kind": "wall",
        "diameter_mm": None,
        "depth_mm": None,
        "through": None,
        "thickness_mm": w.thickness * unit_mm,
        "surface": w.surface,
        "sides": sorted(w.sides),
        "default_side": w.default_side,
        "area_mm2": w.side_areas[w.default_side] * unit_mm * unit_mm,
        **_FACE_FIELDS_NONE,
    }


def face_payload(f: Face, unit_cm: float, n_faces: int) -> dict:
    """The listing entry of one face (``n_faces`` as in ``hole_payload``)."""
    unit_mm = unit_cm * 10.0
    planar = f.surface == "plane"
    return {
        "id": f.id,
        "kind": "face",
        "diameter_mm": None,
        "depth_mm": None,
        "through": None,
        "thickness_mm": None,
        "surface": f.surface,
        "sides": None,
        "default_side": None,
        "area_mm2": f.area * unit_mm * unit_mm,
        "normal": list(f.normal) if planar and f.normal else None,
        "origin_mm": [x * unit_mm for x in f.origin] if planar and f.origin else None,
        "u_axis": list(f.u_axis) if planar and f.u_axis else None,
        "v_axis": list(f.v_axis) if planar and f.v_axis else None,
        "u_extent_mm": f.u_extent * unit_mm if f.u_extent is not None else None,
        "v_extent_mm": f.v_extent * unit_mm if f.v_extent is not None else None,
    }


@dataclass
class Detected:
    """Every feature of one solid, with the kernel-side detail behind each."""

    n_faces: int
    holes: list[Hole]
    walls: list[Wall]
    faces: list[Face] = field(default_factory=list)

    def by_id(self, feature_id_: str):
        for f in (*self.holes, *self.walls, *self.faces):
            if f.id == feature_id_:
                return f
        return None

    def payload(self, unit_cm: float, annotate: Annotator | None = None) -> list[dict]:
        """Holes and walls (at most ``MAX_FEATURES_PER_PART``), then the
        largest faces (their own cap, ``MAX_FACES_PER_PART``), all sorted by
        id. The faces past the cap are still found by ``by_id``.

        ``annotate``, when given, is called once per listed feature with
        ``(kind, feature object, payload, n_faces)`` and returns the dict to
        emit in its place; the order and the caps are not affected by it."""
        items = [(h, hole_payload(h, unit_cm, self.n_faces)) for h in self.holes]
        items += [(w, wall_payload(w, unit_cm, self.n_faces)) for w in self.walls]
        items.sort(key=lambda it: it[1]["id"])
        items = items[:MAX_FEATURES_PER_PART]
        listed = self.faces[:MAX_FACES_PER_PART]
        items += [(f, face_payload(f, unit_cm, self.n_faces)) for f in listed]
        items.sort(key=lambda it: it[1]["id"])
        if annotate is None:
            return [payload for _obj, payload in items]
        return [annotate(obj.kind, obj, payload, self.n_faces) for obj, payload in items]


def detect_from_records(
    faces: list[FaceRecord],
    unit_cm: float,
    max_extent: float,
    material_between: PlanePairCheck,
    boundary: BoundarySampler | None = None,
) -> Detected:
    return Detected(
        n_faces=len(faces),
        holes=hole_groups(faces, unit_cm),
        walls=wall_candidates(faces, unit_cm, max_extent, material_between),
        faces=face_candidates(faces, unit_cm, boundary) if boundary else [],
    )


# ── kernel adapter ──────────────────────────────────────────────────────


def _outward_plane(face):
    pln = sb.BRepAdaptor_Surface(face).Plane()
    ax = pln.Position()
    d = ax.Direction()
    n = [d.X(), d.Y(), d.Z()]
    if not ax.Direct():
        n = [-x for x in n]
    if face.Orientation() == sb.TopAbs_REVERSED:
        n = [-x for x in n]
    p = ax.Location()
    return tuple(n), n[0] * p.X() + n[1] * p.Y() + n[2] * p.Z()


def _axis_key(axis, unit_cm: float) -> tuple[tuple, float]:
    """(axis6, sign of the axis direction against its canonical direction)."""
    d, p = axis.Direction(), axis.Location()
    key = sb._canonical_hole_axis(
        (d.X(), d.Y(), d.Z()), (p.X() * unit_cm, p.Y() * unit_cm, p.Z() * unit_cm), 0.0
    )
    canon = key[:3]
    sign = 1.0 if (d.X() * canon[0] + d.Y() * canon[1] + d.Z() * canon[2]) >= 0 else -1.0
    return key[:6], sign


def _record(i: int, face, unit_cm: float, edges, tangent) -> FaceRecord:
    from OCC.Core.BRepTools import breptools

    ad = sb.BRepAdaptor_Surface(face)
    kind = ad.GetType()
    area = brep.raw_area(face)
    base = {
        "index": i,
        "area": area,
        "edges": frozenset(edges),
        "tangent": frozenset(tangent),
    }
    if kind == sb.GeomAbs_Plane:
        n, c = _outward_plane(face)
        return FaceRecord(kind="plane", normal=n, offset=c, **base)
    if kind == sb.GeomAbs_Cylinder:
        cyl = ad.Cylinder()
        concave = face.Orientation() == (
            sb.TopAbs_REVERSED if cyl.Position().Direct() else sb.TopAbs_FORWARD
        )
        axis6, sign = _axis_key(cyl.Axis(), unit_cm)
        u0, u1, v0, v1 = breptools.UVBounds(face)
        loc = cyl.Axis().Location()
        a = loc.X() * axis6[0] + loc.Y() * axis6[1] + loc.Z() * axis6[2]
        lo, hi = sorted((a + sign * v0, a + sign * v1))
        return FaceRecord(
            kind="cylinder",
            axis6=axis6,
            radius=cyl.Radius(),
            concave=concave,
            interval=(lo, hi),
            uspan=u1 - u0,
            axis_dir=(
                cyl.Axis().Direction().X(),
                cyl.Axis().Direction().Y(),
                cyl.Axis().Direction().Z(),
            ),
            axis_point=(loc.X(), loc.Y(), loc.Z()),
            **base,
        )
    if kind == sb.GeomAbs_Cone:
        cone = ad.Cone()
        axis6, _ = _axis_key(cone.Axis(), unit_cm)
        u0, u1, v0, v1 = breptools.UVBounds(face)
        sa, ca = math.sin(cone.SemiAngle()), math.cos(cone.SemiAngle())
        r0, r1 = cone.RefRadius() + v0 * sa, cone.RefRadius() + v1 * sa
        return FaceRecord(
            kind="cone",
            axis6=axis6,
            cone_radii=(r0, r1),
            cone_length=abs((v1 - v0) * ca),
            uspan=u1 - u0,
            **base,
        )
    return FaceRecord(kind="other", **base)


def face_records(solid, unit_cm: float) -> tuple[list, list[FaceRecord]]:
    """(OCC faces, their records), both in ``brep.faces_of`` order."""
    faces = brep.faces_of(solid)
    bounds, edges = brep.edge_faces(solid)
    tangent = brep.tangent_neighbours(faces, edges)
    records = []
    for i, f in enumerate(faces):
        try:
            records.append(_record(i, f, unit_cm, bounds[i], tangent[i]))
        except Exception:  # noqa: BLE001 — an unreadable face is "other", not fatal
            records.append(FaceRecord(i, "other", 0.0, frozenset(bounds[i]), frozenset(tangent[i])))
    return faces, records


# Interior points of a face tried per planar pair: a grid of this many per side.
_PAIR_SAMPLES = 7


def plane_pair_check(solid, faces: list, tol: float) -> PlanePairCheck:
    """Material between two faces that face each other across thickness ``d``.

    Sampled from face ``a``'s interior: a point on ``a``, stepped ``d`` along
    its inward normal, must land on face ``b``, with the midpoint inside the
    solid. A closest-point pair is not used: on a holed plate it sits on the
    hole's edge, where the midpoint is ON, not IN.
    """
    from OCC.Core.BRepBuilderAPI import BRepBuilderAPI_MakeVertex
    from OCC.Core.BRepClass import BRepClass_FaceClassifier
    from OCC.Core.BRepClass3d import BRepClass3d_SolidClassifier
    from OCC.Core.BRepExtrema import BRepExtrema_DistShapeShape
    from OCC.Core.BRepTools import breptools
    from OCC.Core.gp import gp_Pnt, gp_Pnt2d
    from OCC.Core.TopAbs import TopAbs_IN

    # Built once: constructing a classifier per point cost 35 ms each and
    # 37 s on a 663-face NIST part; Perform reuses its acceleration structure.
    classifier = BRepClass3d_SolidClassifier(solid)

    def check(a: int, b: int, d: float) -> bool:
        n, _ = _outward_plane(faces[a])
        surf = sb.BRepAdaptor_Surface(faces[a])
        u0, u1, v0, v1 = breptools.UVBounds(faces[a])
        for i in range(_PAIR_SAMPLES):
            for j in range(_PAIR_SAMPLES):
                u = u0 + (u1 - u0) * (i + 0.5) / _PAIR_SAMPLES
                v = v0 + (v1 - v0) * (j + 0.5) / _PAIR_SAMPLES
                if BRepClass_FaceClassifier(faces[a], gp_Pnt2d(u, v), tol).State() != TopAbs_IN:
                    continue
                p = surf.Value(u, v)
                mid = gp_Pnt(p.X() - n[0] * d / 2, p.Y() - n[1] * d / 2, p.Z() - n[2] * d / 2)
                classifier.Perform(mid, tol)
                if classifier.State() != TopAbs_IN:
                    continue
                q = gp_Pnt(p.X() - n[0] * d, p.Y() - n[1] * d, p.Z() - n[2] * d)
                ext = BRepExtrema_DistShapeShape(BRepBuilderAPI_MakeVertex(q).Vertex(), faces[b])
                if ext.IsDone() and ext.Value() <= max(tol, 1e-6 * d) * 10:
                    return True
        return False

    return check


def detect(solid, unit_cm: float) -> tuple[list, Detected]:
    """(OCC faces, every feature) of one valid solid, in raw model units."""
    faces, records = face_records(solid, unit_cm)
    max_extent = max(sb._raw_bbox_extents(solid))
    tol = max(1e-7, 1e-6 * max_extent)
    return faces, detect_from_records(
        records,
        unit_cm,
        max_extent,
        plane_pair_check(solid, faces, tol),
        boundary=lambda i: boundary_points(faces[i]),
    )


# Points sampled per boundary edge for a face's extent: a straight edge needs
# its ends, an arc enough to find its extreme within a fraction of a percent.
_EDGE_SAMPLES = 33


def boundary_points(face) -> list[tuple]:
    """Points along every edge of ``face`` (raw units)."""
    from OCC.Core.BRepAdaptor import BRepAdaptor_Curve
    from OCC.Core.TopAbs import TopAbs_EDGE
    from OCC.Core.TopExp import TopExp_Explorer

    points = []
    ex = TopExp_Explorer(face, TopAbs_EDGE)
    while ex.More():
        curve = BRepAdaptor_Curve(ex.Current())
        a, b = curve.FirstParameter(), curve.LastParameter()
        for k in range(_EDGE_SAMPLES):
            p = curve.Value(a + (b - a) * k / (_EDGE_SAMPLES - 1))
            points.append((p.X(), p.Y(), p.Z()))
        ex.Next()
    return points
