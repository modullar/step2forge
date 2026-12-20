#!/usr/bin/env python3
"""step_bom.py — Extract a Bill of Materials (BOM) skeleton from a STEP assembly.

The first step of reading CAD into a parts list.

From CAD geometry we can ONLY derive *structure*: the assembly tree, instance
quantities, net volume, mass (when a density resolves) and — sometimes —
a material name. Cost and lifecycle attributes are NOT in the geometry; those
columns are emitted blank for downstream manual/ERP entry.

The loader uses the XDE/XCAF path (STEPCAFControl_Reader -> TDocStd_Document)
so the product structure is preserved. Plain STEPControl_Reader is deliberately
NOT used because it flattens the assembly into one shape.

Output columns, in EXACTLY this order:
    Level | Component | Parent | Quantity | Net volume (cm3) |
    Material (from CAD) | Net mass (kg) | Make/Buy | Material grade |
    Buy-part price | Wear-part flag | Replacement interval | Notes

Columns 1-7 are CAD-derived (populated where possible); 8-12 stay blank
(downstream fields); Notes carries flags.

Requires pythonocc-core (OCCT 7.x). See README.md for the conda install.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import sys
from collections import OrderedDict
from dataclasses import dataclass, field
from importlib.resources import files

# --------------------------------------------------------------------------- #
# pythonocc-core imports, with shims that tolerate naming differences across
# OCCT 7.4 .. 7.8 wheels.
# --------------------------------------------------------------------------- #
try:
    from OCC.Core.Bnd import Bnd_Box
    from OCC.Core.BRepAdaptor import BRepAdaptor_Surface
    from OCC.Core.GeomAbs import (
        GeomAbs_BezierSurface,
        GeomAbs_BSplineSurface,
        GeomAbs_Cone,
        GeomAbs_Cylinder,
        GeomAbs_Plane,
        GeomAbs_Sphere,
        GeomAbs_Torus,
    )
    from OCC.Core.GProp import GProp_GProps
    from OCC.Core.IFSelect import IFSelect_RetDone
    from OCC.Core.Interface import Interface_Static
    from OCC.Core.STEPCAFControl import STEPCAFControl_Reader
    from OCC.Core.TCollection import TCollection_AsciiString
    from OCC.Core.TDataStd import TDataStd_Name  # noqa: F401  (probes OCC completeness)
    from OCC.Core.TDF import TDF_Label, TDF_LabelSequence
    from OCC.Core.TDocStd import TDocStd_Document
    from OCC.Core.TopAbs import (
        TopAbs_FACE,
        TopAbs_FORWARD,
        TopAbs_REVERSED,
        TopAbs_SHELL,
        TopAbs_SOLID,
    )
    from OCC.Core.TopExp import TopExp_Explorer
except ImportError as exc:  # pragma: no cover - exercised only without OCCT
    sys.stderr.write(
        "ERROR: pythonocc-core (OCCT 7.x) is required but could not be imported.\n"
        f"       {exc}\n"
        "       Create the environment with:  conda env create -f environment.yml\n"
    )
    raise SystemExit(2) from exc


def _shape_tool(doc):
    from OCC.Core.XCAFDoc import XCAFDoc_DocumentTool

    return XCAFDoc_DocumentTool.ShapeTool(doc.Main())


def _material_tool(doc):
    from OCC.Core.XCAFDoc import XCAFDoc_DocumentTool

    return XCAFDoc_DocumentTool.MaterialTool(doc.Main())


def _volume_properties(shape, props):
    """brepgprop_VolumeProperties (old) -> brepgprop.VolumeProperties (7.7+)."""
    try:
        from OCC.Core.BRepGProp import brepgprop

        brepgprop.VolumeProperties(shape, props)
    except (ImportError, AttributeError):
        from OCC.Core.BRepGProp import brepgprop_VolumeProperties

        brepgprop_VolumeProperties(shape, props)


def _surface_properties(shape, props):
    """brepgprop_SurfaceProperties (old) -> brepgprop.SurfaceProperties (7.7+)."""
    try:
        from OCC.Core.BRepGProp import brepgprop

        brepgprop.SurfaceProperties(shape, props)
    except (ImportError, AttributeError):
        from OCC.Core.BRepGProp import brepgprop_SurfaceProperties

        brepgprop_SurfaceProperties(shape, props)


def _linear_properties(shape, props):
    """brepgprop_LinearProperties (old) -> brepgprop.LinearProperties (7.7+)."""
    try:
        from OCC.Core.BRepGProp import brepgprop

        brepgprop.LinearProperties(shape, props)
    except (ImportError, AttributeError):
        from OCC.Core.BRepGProp import brepgprop_LinearProperties

        brepgprop_LinearProperties(shape, props)


def _bnd_add(shape, box):
    """brepbndlib_Add (old) -> brepbndlib.Add (7.7+)."""
    try:
        from OCC.Core.BRepBndLib import brepbndlib

        brepbndlib.Add(shape, box)
    except (ImportError, AttributeError, TypeError):
        from OCC.Core.BRepBndLib import brepbndlib_Add

        brepbndlib_Add(shape, box)


def _label_entry(label) -> str:
    """Stable textual id of a label, e.g. '0:1:1:3'. Used for grouping keys."""
    s = TCollection_AsciiString()
    try:
        from OCC.Core.TDF import TDF_Tool

        TDF_Tool.Entry(label, s)
    except (ImportError, AttributeError):
        from OCC.Core.TDF import TDF_Tool_Entry

        TDF_Tool_Entry(label, s)
    return s.ToCString()


# --------------------------------------------------------------------------- #
# Shape identity and class. Each is one line of OCCT behind a name the
# stub lane can replace, so the single-product logic is testable on fakes.
# --------------------------------------------------------------------------- #
def _solids_of(shape) -> list:
    """Every solid occurrence in ``shape``, in explorer order."""
    solids = []
    exp = TopExp_Explorer(shape, TopAbs_SOLID)
    while exp.More():
        solids.append(exp.Current())
        exp.Next()
    return solids


def _same_solid(a, b) -> bool:
    """The same body at the same place: TShape and location both equal.

    ``IsPartner`` (TShape only) would also match an unfused pattern of the
    same body at several locations, which is several bodies to count.
    """
    return bool(a.IsSame(b))


def _solid_bucket(solid):
    """A hash bucket for a located solid, or None if it cannot be hashed.

    Only ever a bucket key — equality stays ``_same_solid``, so a collision
    costs one extra comparison and can never merge two different bodies. A
    binding that refuses to hash a shape (``__eq__`` without ``__hash__``
    makes ``hash`` raise) answers None and the caller falls back.
    """
    try:
        return hash(solid)
    except TypeError:
        return None


def _unique_solids_pairwise(solids: list, seen: list) -> tuple[list, int]:
    """The O(n^2) form, for a binding that will not hash a shape."""
    new: list = []
    skipped = 0
    pool = list(seen)
    for solid in solids:
        if any(_same_solid(solid, kept) for kept in pool):
            skipped += 1
        else:
            new.append(solid)
            pool.append(solid)
    return new, skipped


def unique_solids(solids: list, seen: list) -> tuple[list, int]:
    """Keep-first over ``_same_solid`` against ``seen`` and what is kept here.

    Returns ``(new, n_skipped)``: the solids not already accounted for, and how
    many were. Pure over the identity predicate, so the fakes exercise it.

    Bucketed by hash, because ``net_volume_cm3`` runs this on EVERY leaf of
    every file — not only under the single-product gate where duplicates are
    expected. Compared pairwise, a welded-frame leaf holding a few thousand
    solids cost ~n^2/2 kernel calls and allocated a fresh tuple of everything
    kept so far per solid, where before the single-product pass the explorer simply
    streamed and compared nothing. Bucketing makes it linear in practice while leaving the
    answer identical: the hash only decides who gets compared.
    """
    if not solids:
        return [], 0
    if _solid_bucket(solids[0]) is None:
        return _unique_solids_pairwise(solids, seen)
    buckets: dict[int, list] = {}
    for kept in seen:
        buckets.setdefault(hash(kept), []).append(kept)
    new: list = []
    skipped = 0
    for solid in solids:
        bucket = buckets.setdefault(hash(solid), [])
        if any(_same_solid(solid, kept) for kept in bucket):
            skipped += 1
        else:
            new.append(solid)
            bucket.append(solid)
    return new, skipped


def _free_shape_class(shape) -> str:
    """What a shape IS by content, not by container: ``solid`` when it holds a
    solid (a bare solid, a compsolid, or a compound wrapping one), else
    ``surface`` for a shell or face, ``wireframe`` for edges, ``points`` for a
    vertex, ``empty`` for nothing at all."""
    from OCC.Core.TopAbs import TopAbs_EDGE, TopAbs_VERTEX

    for kind, cls in (
        (TopAbs_SOLID, "solid"),
        (TopAbs_FACE, "surface"),
        (TopAbs_EDGE, "wireframe"),
        (TopAbs_VERTEX, "points"),
    ):
        if TopExp_Explorer(shape, kind).More():
            return cls
    return "empty"


def _set_label_name(label, name: str) -> None:
    # pythonocc-core wants a plain Python str here (see make_sample_step.set_name).
    TDataStd_Name.Set(label, name)


# --------------------------------------------------------------------------- #
# Units
# --------------------------------------------------------------------------- #
# OCCT scales an imported STEP model to a single internal length unit, governed
# by the static parameter "xstep.cascade.unit" (default: MM). So regardless of
# the unit declared in the file, geometry arrives in that target unit. We set it
# explicitly from --unit and convert volume to cm3 accordingly.
#
# Linear factor = (target unit) in centimetres. Volume factor = linear**3.
LINEAR_TO_CM = {
    "mm": 0.1,
    "cm": 1.0,
    "m": 100.0,
    "in": 2.54,
    "ft": 30.48,
}

# OCCT token for "xstep.cascade.unit" (the unit the model is scaled to on import).
# mm/cm/m are the well-tested overrides; in/ft are passed through best-effort.
_OCCT_UNIT_TOKEN = {
    "mm": "MM",
    "cm": "CM",
    "m": "M",
    "in": "INCH",
    "ft": "FT",
}


def volume_to_cm3(raw_volume: float, unit: str) -> float:
    """Convert a volume expressed in `unit`**3 to cm3."""
    linear = LINEAR_TO_CM[unit]
    return raw_volume * (linear**3)


# --------------------------------------------------------------------------- #
# Unit resolution. Detection is a text scan, so it lives in step_units and
# imports with no OCCT; step_bom re-exports it as the single entry point.
# --------------------------------------------------------------------------- #
from .step_products import (  # noqa: E402 - the section header above explains the placement
    ProductScan,
    duplicate_geometry_note,
    reference_geometry_note,
    scan_products,
)
from .step_units import detect_step_unit  # noqa: E402 - same section, same reason

AUTO_UNIT = "auto"
DEFAULT_ASSUMED_UNIT = "mm"

# Flag prefix so downstream can key on it; prose so a human reading the BOM
# notes column understands the assumption without a lookup table.
UNIT_UNDECLARED_NOTE = "unit_undeclared: no length unit declared in the STEP file; assumed mm"


def resolve_unit(step_path: str, requested: str, basis: str | None = None) -> tuple[str, str]:
    """(unit, unit_source) for one extraction run.

    An explicit --unit is obeyed unchanged — that is the contract replayed
    extractions rely on. "auto" reads the unit the file declares; a file declaring
    nothing (or something this extractor cannot convert from) falls back to mm
    and *says so*, so the assumption can be shown to whoever reads the result
    rather than quietly scaling the geometry by up to 16.4x.

    ``basis`` is different in kind from both: it says the numbers IN
    the file are in that unit, whatever the file declares. ``--unit`` cannot
    express that — it is OCCT's import *target*, and OCCT scales from the
    declared unit to it, so every target yields the same volume. A file whose
    declaration is wrong needs the declaration overridden, which is what a
    basis does (see ``extract_bom``).
    """
    if basis is not None:
        return basis, "override"
    if requested != AUTO_UNIT:
        return requested, "explicit"
    declared = detect_step_unit(step_path)
    if declared is not None:
        return declared, "declared"
    return DEFAULT_ASSUMED_UNIT, "assumed_mm"


def _identity_load_unit(step_path: str) -> str:
    """The import target under which OCCT rescales nothing: the file's own
    declared unit (mm when it declares none, which is also OCCT's default)."""
    return detect_step_unit(step_path) or DEFAULT_ASSUMED_UNIT


# --------------------------------------------------------------------------- #
# Density lookup (editable, material/grade -> kg/m3)
# --------------------------------------------------------------------------- #
DEFAULT_DENSITY_FILE = str(files("step2forge") / "data" / "materials_density.csv")


def load_density_table(path: str) -> dict[str, float]:
    """Load a {normalized material/grade name -> density kg/m3} table.

    The CSV has a header `grade,density_kg_m3`. Lookup is case-insensitive and
    ignores surrounding whitespace. Never guesses: an unknown material simply
    isn't in the table and mass is left blank + flagged downstream.
    """
    table: dict[str, float] = {}
    if not os.path.exists(path):
        return table
    with open(path, newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            if not row:
                continue
            grade = (row.get("grade") or "").strip()
            raw = (row.get("density_kg_m3") or "").strip()
            if not grade or grade.startswith("#") or not raw:
                continue
            try:
                table[grade.lower()] = float(raw)
            except ValueError:
                continue
    return table


def resolve_density(material: str | None, table: dict[str, float]) -> float | None:
    if not material:
        return None
    return table.get(material.strip().lower())


# --------------------------------------------------------------------------- #
# XCAF helpers
# --------------------------------------------------------------------------- #
def get_label_name(label) -> str | None:
    """Return the XCAF name of a label (plain str), or None if unnamed.

    OCCT 7.x exposes TDF_Label.GetLabelName(), which returns the TDataStd_Name
    value as a Python string ("" when absent).
    """
    try:
        text = label.GetLabelName()
    except Exception:
        text = None
    text = (text or "").strip()
    return text or None


def resolve_referred(shape_tool, comp_label):
    """Given a component (occurrence) label, return its prototype (definition)
    label. If the component is not a reference, it is its own prototype."""
    if shape_tool.IsReference(comp_label):
        ref = TDF_Label()
        if shape_tool.GetReferredShape(comp_label, ref):
            return ref
    return comp_label


def read_material(shape_tool, material_tool, def_label, occ_label):
    """Best-effort material-name read for a part label.

    Strategy (defensive; never raises):
      1. XCAFDoc_Material attribute directly on the definition or occurrence
         label.
      2. A graph-node link from the label to a material label.
    Returns the material name, or None when the file carries no material.

    NOTE (v1 limitation): some authoring systems attach materials only through
    relationships this simple reader does not chase; such cases fall back to
    "no material in CAD". This is acceptable for v1 — the sample models and the
    NIST test models carry no material at all, so blank+flagged is correct.
    """
    try:
        from OCC.Core.XCAFDoc import XCAFDoc_Material
    except ImportError:
        return None

    for label in (def_label, occ_label):
        if label is None:
            continue
        try:
            mat = XCAFDoc_Material()
            if label.FindAttribute(XCAFDoc_Material.GetID(), mat):
                name = mat.GetName()
                text = name.ToCString() if hasattr(name, "ToCString") else str(name)
                text = (text or "").strip()
                if text:
                    return text
        except Exception:
            continue
    return None


# --------------------------------------------------------------------------- #
# Geometry: net volume of a leaf shape
# --------------------------------------------------------------------------- #
@dataclass
class VolumeResult:
    cm3: float | None  # net volume in cm3, or None if no solid
    n_solids: int  # number of distinct solids summed
    has_surface_only: bool  # shells/faces present with no solid
    # Solid occurrences that were the same located body as one already
    # summed — a compound wrapping the solid beside it — and so not summed again.
    n_duplicates: int = 0


def net_volume_cm3(shape, unit: str, seen: list | None = None) -> VolumeResult:
    """Sum net volume of every distinct solid in `shape`, in cm3, using exact
    B-rep properties (no tessellation). Flags surface/shell-only geometry.

    The same located solid reached twice — CATIA's compound around a body
    that is also present on its own — is counted once and reported in
    ``n_duplicates``; before the single-product pass it was counted twice.

    ``seen`` is the running list of solids already counted by earlier rows of
    the same walk, and it is EXTENDED IN PLACE with the ones this leaf counts.
    Only the single-product path passes it; None means "this leaf stands
    alone": every solid of the leaf is counted, whatever other leaves hold,
    which is what every other caller wants.

    Why it has to exist. ``normalise_single_product`` drops a candidate only
    when EVERY one of its solids is already accounted for, so a candidate that
    merely overlaps — free shape #1 is solid A, free shape #2 is a compound of
    A and B — is kept whole. With no ``seen`` this function then restarted from
    an empty list and counted A a second time, silently: A and B are distinct
    inside #2, so ``n_duplicates`` was 0 and no note fired either. One running
    list, threaded from the pass through the walk to here, is what makes the
    two dedupes one dedupe."""
    total_raw = 0.0
    solids, n_duplicates = unique_solids(_solids_of(shape), seen if seen is not None else [])
    if seen is not None:
        seen.extend(solids)
    n_solids = len(solids)
    for solid in solids:
        props = GProp_GProps()
        _volume_properties(solid, props)
        total_raw += props.Mass()  # Mass() of VolumeProperties == volume

    has_surface_only = False
    if n_solids == 0:
        # No solids: is there at least a shell/face? Then it's surface geometry.
        for kind in (TopAbs_SHELL, TopAbs_FACE):
            ex = TopExp_Explorer(shape, kind)
            if ex.More():
                has_surface_only = True
                break
        return VolumeResult(None, 0, has_surface_only)

    return VolumeResult(volume_to_cm3(total_raw, unit), n_solids, False, n_duplicates)


# --------------------------------------------------------------------------- #
# Geometry: shape signals per part
# --------------------------------------------------------------------------- #
# Cheap, deterministic signals measured in the same OCCT pass that measures
# volume. They aggregate per component exactly as volume does: one measurement
# over the whole leaf shape, spanning every solid/face it contains. Every
# signal is *advisory* — an OCCT hiccup nulls that one signal and records a
# note, it never fails the extraction.

# Fixed key order of the per-row ``geometry`` dict (payload contract).
GEOMETRY_KEYS = (
    "bbox_cm",
    "fill_ratio",
    "surface_area_cm2",
    "sa_to_vol",
    "face_type_histogram",
    "uniform_thickness",
    "est_thickness_cm",
    "hole_count",
    "notes",
    # Total edge length bounding the largest planar face (contour plus
    # holes), cm. Appended after ``notes`` because the key order is the payload
    # contract and a new signal goes last. It is the flat-pattern laser path
    # only when the part is a flat blank — the caller decides that — and null
    # when the shape has no planar face.
    "cut_length_cm",
    # The area of that same largest planar face, cm2, and the wall it
    # implies. ``est_thickness_cm`` above is a slab proxy (2V/A) that under-reads
    # a holed flat part and reports a 4.88 mm "wall" for a 10 mm rod; this pair
    # is a measurement. ``blank_thickness_cm`` = volume / area is exact for
    # anything prismatic through its thickness — a blank, holes and all — and
    # goes large for a rod, a bar, a tube or a drawn cup, whose largest planar
    # face is small against their volume. Which face is the flat pattern stays
    # the caller's decision, as it is for ``cut_length_cm``; both are null when the
    # shape has no planar face.
    "flat_face_area_cm2",
    "blank_thickness_cm",
    # Hole direction: every full-turn hole of the part, grouped by diameter,
    # axis, the sides a tool can reach it from, through/blind and depth, with
    # a quantity (``hole_access``). Appended last for the same reason as the
    # two above. ``hole_count`` stays exactly as it was: it counts every
    # concave cylinder group, these only full turns, so the two can differ.
    # ``[]`` is a measured part with no hole; null is a failed measurement.
    "hole_groups",
)

# Histogram buckets, fixed order. Bezier surfaces count as "bspline" (both are
# freeform); revolution/extrusion/offset/unknown surfaces land in "other".
FACE_TYPE_KEYS = ("plane", "cylinder", "cone", "sphere", "torus", "bspline", "other")

_SURFACE_TYPE_KEYS = {
    GeomAbs_Plane: "plane",
    GeomAbs_Cylinder: "cylinder",
    GeomAbs_Cone: "cone",
    GeomAbs_Sphere: "sphere",
    GeomAbs_Torus: "torus",
    GeomAbs_BezierSurface: "bspline",
    GeomAbs_BSplineSurface: "bspline",
}

# thickness_signal tuning (see its docstring for the honest limits).
_THICKNESS_BBOX_SLACK = 1.05  # slab estimate may exceed the min bbox extent by 5%
_THIN_WALL_MAX_FRACTION = 0.10  # ... and must stay <=10% of the max bbox extent

# Hole-axis grouping resolution: positions/radii round to 1e-4 cm (1 um),
# directions to 1e-6, before two cylindrical faces count as the same bore.
_HOLE_AXIS_DECIMALS = 4
_HOLE_DIR_DECIMALS = 6


def _surface_type_key(surface_type) -> str:
    """GeomAbs surface type -> histogram bucket (unknown types -> "other")."""
    return _SURFACE_TYPE_KEYS.get(surface_type, "other")


def fill_ratio_of(volume_cm3: float | None, bbox_cm: list[float] | None) -> float | None:
    """Net volume / bounding-box volume; None unless both are positive."""
    if volume_cm3 is None or volume_cm3 <= 0 or not bbox_cm:
        return None
    box_volume = bbox_cm[0] * bbox_cm[1] * bbox_cm[2]
    if box_volume <= 0:
        return None
    return volume_cm3 / box_volume


def sa_to_vol_of(surface_area_cm2: float | None, volume_cm3: float | None) -> float | None:
    """Surface area / volume (1/cm); None unless both are positive."""
    if surface_area_cm2 is None or surface_area_cm2 <= 0:
        return None
    if volume_cm3 is None or volume_cm3 <= 0:
        return None
    return surface_area_cm2 / volume_cm3


def blank_thickness_of(volume_cm3: float | None, flat_face_area_cm2: float | None) -> float | None:
    """Volume / largest-planar-face area — the wall, measured rather than modelled.

    Exact for anything prismatic through its thickness, holes and all, because
    volume = face area x thickness. Where ``thickness_signal``'s slab model
    under-reads a holed flat part (it divides by a surface area the bores have
    inflated), this does not: the bore is missing from the face's area and from
    the volume alike, so the quotient is unchanged.

    It is deliberately *not* a general thickness. For a rod, a bar, a tube or a
    drawn cup the largest planar face is an end cap or a rim, tiny against the
    volume, and the quotient goes large — which is the useful answer, because
    such a part is not cut from sheet and the number says so loudly instead of
    landing plausibly inside sheet gauge the way 2V/A does. Whether the quotient
    is this part's wall is for the caller to decide, for example by asking
    whether the bounding box agrees.

    ``None`` unless both inputs are positive.
    """
    if volume_cm3 is None or volume_cm3 <= 0:
        return None
    if flat_face_area_cm2 is None or flat_face_area_cm2 <= 0:
        return None
    return volume_cm3 / flat_face_area_cm2


def thickness_signal(
    volume_cm3: float | None,
    surface_area_cm2: float | None,
    bbox_cm: list[float] | None,
) -> tuple[float | None, bool | None]:
    """(est_thickness_cm, uniform_thickness) — the sheet-metal *signal*.

    Slab model: for a thin sheet almost all surface is the two large sides, so
    volume ~= (surface_area / 2) * thickness, giving t ~= 2V/A. It is exact for
    an unbounded flat sheet, a few percent low on real plates (edge area), and
    close for thin-walled tubes/shells (inner + outer walls dominate). It is
    meaningless for chunky parts — a solid cube "estimates" a/3.

    The flag is a cheap plausibility gate, not a proof of uniform walls:
      * sanity — the estimate may not exceed the smallest bbox extent (with 5%
        slack for the slab model's underestimate on plates);
      * thinness — the estimate must be <=10% of the largest extent, so
        compact solids (cube: a/3 vs a) never flag.
    Known false positive: long slender prisms (a 2x2x10 bar flags). Known false
    negative: thick-walled castings. Treat the flag as a hint, never as a
    measurement.
    """
    if volume_cm3 is None or volume_cm3 <= 0:
        return None, None
    if surface_area_cm2 is None or surface_area_cm2 <= 0:
        return None, None
    est = volume_cm3 / (surface_area_cm2 / 2.0)
    if not bbox_cm or min(bbox_cm) <= 0:
        return est, None  # no sane bbox: estimate stands, flag is unknown
    uniform = (
        est <= min(bbox_cm) * _THICKNESS_BBOX_SLACK
        and est <= max(bbox_cm) * _THIN_WALL_MAX_FRACTION
    )
    return est, uniform


def _canonical_hole_axis(
    direction: tuple[float, float, float],
    location_cm: tuple[float, float, float],
    radius_cm: float,
) -> tuple:
    """Canonical, hashable key for one cylinder axis.

    Sign-normalises the direction (so opposite-pointing axes match), replaces
    the anchor point by the axis point closest to the origin (so faces anchored
    anywhere along one axis match), and rounds — the two half-faces OCCT often
    splits a bore into then group as ONE hole.
    """
    dx, dy, dz = direction
    norm = math.sqrt(dx * dx + dy * dy + dz * dz)
    if norm <= 0:
        raise ValueError("degenerate cylinder axis")
    dx, dy, dz = dx / norm, dy / norm, dz / norm
    for component in (dx, dy, dz):
        if abs(component) > 1e-9:
            if component < 0:
                dx, dy, dz = -dx, -dy, -dz
            break
    px, py, pz = location_cm
    along = px * dx + py * dy + pz * dz
    foot = (px - along * dx, py - along * dy, pz - along * dz)
    return (
        round(dx, _HOLE_DIR_DECIMALS),
        round(dy, _HOLE_DIR_DECIMALS),
        round(dz, _HOLE_DIR_DECIMALS),
        round(foot[0], _HOLE_AXIS_DECIMALS),
        round(foot[1], _HOLE_AXIS_DECIMALS),
        round(foot[2], _HOLE_AXIS_DECIMALS),
        round(radius_cm, _HOLE_AXIS_DECIMALS),
    )


def count_hole_groups(cylinders: list[tuple]) -> int:
    """Distinct (axis, radius) groups among concave cylindrical faces.

    ``cylinders``: (direction_xyz, location_xyz_cm, radius_cm) per face.
    Documented approximations: a counterbore counts once per diameter; a bore
    split into several faces counts once; concave cylindrical fillets can
    inflate the count; threads/freeform holes are invisible. It is a rule-based
    machining signal, not a feature recogniser.
    """
    keys = set()
    for direction, location_cm, radius_cm in cylinders:
        try:
            keys.add(_canonical_hole_axis(direction, location_cm, radius_cm))
        except ValueError:
            continue  # degenerate axis: skip the face, keep the signal
    return len(keys)


def _raw_bbox_extents(shape) -> tuple[float, float, float]:
    """Axis-aligned bounding-box extents in model units (model coordinate axes).

    Bnd_Box inflates by the shape tolerance, so extents can overestimate by a
    hair — fine for a fill-ratio signal. Raises on empty geometry.
    """
    box = Bnd_Box()
    _bnd_add(shape, box)
    if box.IsVoid():
        raise ValueError("empty bounding box (no geometry)")
    xmin, ymin, zmin, xmax, ymax, zmax = box.Get()
    return (xmax - xmin, ymax - ymin, zmax - zmin)


def _bbox_extents_cm(shape, unit: str) -> list[float]:
    linear = LINEAR_TO_CM[unit]
    return [extent * linear for extent in _raw_bbox_extents(shape)]


def _raw_surface_area(shape) -> float:
    """Total surface area in model units**2, via exact B-rep properties."""
    props = GProp_GProps()
    _surface_properties(shape, props)
    return props.Mass()  # Mass() of SurfaceProperties == area


def _surface_area_cm2(shape, unit: str) -> float:
    return _raw_surface_area(shape) * (LINEAR_TO_CM[unit] ** 2)


def _face_type_histogram(shape) -> dict[str, int]:
    """Face counts by GeomAbs surface type; an unreadable face counts "other"."""
    histogram = dict.fromkeys(FACE_TYPE_KEYS, 0)
    exp = TopExp_Explorer(shape, TopAbs_FACE)
    while exp.More():
        try:
            histogram[_surface_type_key(BRepAdaptor_Surface(exp.Current()).GetType())] += 1
        except Exception:  # noqa: BLE001 — one bad face must not null the histogram
            histogram["other"] += 1
        exp.Next()
    return histogram


def _collect_internal_cylinders(shape, unit: str) -> list[tuple]:
    """(direction, location_cm, radius_cm) for every concave cylindrical face.

    Concavity heuristic: a cylinder's natural normal points away from its axis
    (flipped for an indirect axis system), and in a valid B-rep the oriented
    face normal points out of the material — so a REVERSED cylindrical face has
    material *outside* the cylinder: an internal bore, not a boss/shaft.
    """
    linear = LINEAR_TO_CM[unit]
    cylinders: list[tuple] = []
    exp = TopExp_Explorer(shape, TopAbs_FACE)
    while exp.More():
        face = exp.Current()
        try:
            adaptor = BRepAdaptor_Surface(face)
            if adaptor.GetType() == GeomAbs_Cylinder:
                cylinder = adaptor.Cylinder()
                natural_normal_outward = cylinder.Position().Direct()
                concave = TopAbs_REVERSED if natural_normal_outward else TopAbs_FORWARD
                if face.Orientation() == concave:
                    axis = cylinder.Axis()
                    d, p = axis.Direction(), axis.Location()
                    cylinders.append(
                        (
                            (d.X(), d.Y(), d.Z()),
                            (p.X() * linear, p.Y() * linear, p.Z() * linear),
                            cylinder.Radius() * linear,
                        )
                    )
        except Exception:  # noqa: BLE001 — one bad face must not null the count
            pass
        exp.Next()
    return cylinders


def _hole_count(shape, unit: str) -> int:
    return count_hole_groups(_collect_internal_cylinders(shape, unit))


def _largest_planar_face(shape):
    """``(face, area)`` for the planar face of greatest area, in model units.

    ``(None, -1.0)`` when the shape has no planar face — a turned or spherical
    part — which is an absence, not a failure. First maximum wins; symmetric
    ties (a plate's two sides) have equal area and equal perimeter, so the
    choice cannot matter. Which face is the flat pattern is the caller's decision
    (a bent part's largest face is one flange); this reports the measurement
    and nothing more.
    """
    best_face, best_area = None, -1.0
    exp = TopExp_Explorer(shape, TopAbs_FACE)
    while exp.More():
        face = exp.Current()
        try:
            if BRepAdaptor_Surface(face).GetType() == GeomAbs_Plane:
                props = GProp_GProps()
                _surface_properties(face, props)
                if props.Mass() > best_area:
                    best_face, best_area = face, props.Mass()
        except Exception:  # noqa: BLE001 — one bad face must not null the signal
            pass
        exp.Next()
    return best_face, best_area


def _raw_cut_length(shape) -> float | None:
    """Total edge length bounding the largest planar face, in model units.

    Outer contour plus every hole wire: ``LinearProperties`` over a face sums
    each edge of each of its wires, and a planar face carries no seam edge, so
    no wire walk is needed.
    """
    face, _ = _largest_planar_face(shape)
    if face is None:
        return None
    props = GProp_GProps()
    _linear_properties(face, props)
    return props.Mass()  # Mass() of LinearProperties == length


def _cut_length_cm(shape, unit: str) -> float | None:
    raw = _raw_cut_length(shape)
    return None if raw is None else raw * LINEAR_TO_CM[unit]


def _flat_face_area_cm2(shape, unit: str) -> float | None:
    """Area of the largest planar face, cm2. An area takes the square."""
    face, area = _largest_planar_face(shape)
    return None if face is None else area * (LINEAR_TO_CM[unit] ** 2)


def _hole_groups(shape, unit: str) -> list[dict]:
    """Every full-turn hole grouped with the sides a tool reaches it from.

    Imported here, not at module level: ``hole_access`` builds on ``features``,
    which imports this module, and the stub lane must still import this one.
    """
    from . import hole_access

    return hole_access.measure(shape, LINEAR_TO_CM[unit])


def measure_geometry(shape, unit: str, volume_cm3: float | None) -> dict:
    """Geometry signals for one component's shape.

    Returns a dict with exactly ``GEOMETRY_KEYS``. Each OCCT-touching signal is
    measured independently and fail-soft: a failure nulls that one signal and
    appends a note to ``notes`` — never an exception out of this function's
    guarded measurements. Derived signals (fill_ratio, sa_to_vol, thickness)
    null themselves when an input is missing.
    """
    notes: list[str] = []

    def guarded(signal: str, measure):
        try:
            return measure()
        except Exception as exc:  # noqa: BLE001 — per-signal fail-soft by design
            notes.append(f"{signal} unavailable: {type(exc).__name__}: {exc}")
            return None

    bbox_cm = guarded("bbox", lambda: _bbox_extents_cm(shape, unit))
    surface_area = guarded("surface_area", lambda: _surface_area_cm2(shape, unit))
    histogram = guarded("face_type_histogram", lambda: _face_type_histogram(shape))
    hole_count = guarded("hole_count", lambda: _hole_count(shape, unit))
    cut_length = guarded("cut_length", lambda: _cut_length_cm(shape, unit))
    flat_face_area = guarded("flat_face_area", lambda: _flat_face_area_cm2(shape, unit))
    hole_groups = guarded("hole_groups", lambda: _hole_groups(shape, unit))
    est_thickness, uniform = thickness_signal(volume_cm3, surface_area, bbox_cm)
    return {
        "bbox_cm": bbox_cm,
        "fill_ratio": fill_ratio_of(volume_cm3, bbox_cm),
        "surface_area_cm2": surface_area,
        "sa_to_vol": sa_to_vol_of(surface_area, volume_cm3),
        "face_type_histogram": histogram,
        "uniform_thickness": uniform,
        "est_thickness_cm": est_thickness,
        "hole_count": hole_count,
        "notes": notes,
        "cut_length_cm": cut_length,
        "flat_face_area_cm2": flat_face_area,
        "blank_thickness_cm": blank_thickness_of(volume_cm3, flat_face_area),
        "hole_groups": hole_groups,
    }


# --------------------------------------------------------------------------- #
# BOM row model
# --------------------------------------------------------------------------- #
COLUMNS = [
    "Level",
    "Component",
    "Parent",
    "Quantity",
    "Net volume (cm3)",
    "Material (from CAD)",
    "Net mass (kg)",
    "Make/Buy",  # downstream
    "Material grade",  # downstream
    "Buy-part price",  # downstream
    "Wear-part flag",  # downstream
    "Replacement interval",  # downstream
    "Notes",
]


@dataclass
class BomRow:
    level: int
    component: str
    parent: str
    quantity: int
    net_volume_cm3: float | None  # per single instance of this component
    material: str | None
    net_mass_kg: float | None  # per single instance
    notes: list[str] = field(default_factory=list)
    # Geometry signals, keys = GEOMETRY_KEYS. Leaf parts only —
    # assemblies roll volume/mass up but carry no signals of their own. None
    # also when the whole measurement failed (fail-soft).
    geometry: dict | None = None

    def to_record(self) -> list:
        def num(x):
            return "" if x is None else round(x, 6)

        return [
            self.level,
            self.component,
            self.parent,
            self.quantity,
            num(self.net_volume_cm3),
            self.material or "",
            num(self.net_mass_kg),
            "",  # Make/Buy
            "",  # Material grade
            "",  # Buy-part price
            "",  # Wear-part flag
            "",  # Replacement interval
            "; ".join(self.notes),
        ]


# --------------------------------------------------------------------------- #
# Tree walk
# --------------------------------------------------------------------------- #
class Walker:
    """Depth-first, stable-ordered walk of the XCAF product structure.

    Per-parent quantities come from grouping identical occurrences under each
    assembly. A total rollup (counting multiplicities along every path) is
    accumulated in `self.rollup`.
    """

    def __init__(self, shape_tool, material_tool, density_table, unit, counted_solids=None):
        self.shape_tool = shape_tool
        self.material_tool = material_tool
        self.density_table = density_table
        self.unit = unit
        # The running list of solids already counted by earlier leaves, or None
        # for "every leaf stands alone". Only the single-product walk supplies
        # one, because only there can two roots hold the same body — see
        # net_volume_cm3 for the double count it prevents.
        self.counted_solids = counted_solids
        self.rows: list[BomRow] = []
        # name -> {"qty": total occurrences, "unit_vol": cm3, "unit_mass": kg,
        #          "material": str|None, "is_assembly": bool}
        self.rollup: OrderedDict[str, dict] = OrderedDict()
        self._unnamed = 0

    def name_for(self, def_label, occ_label) -> str:
        name = get_label_name(def_label) or (
            get_label_name(occ_label) if occ_label is not None else None
        )
        if name:
            return name
        # Stable generated id from the definition label entry.
        return f"Unnamed_{_label_entry(def_label)}"

    def walk(self, def_label, occ_label, level, parent_name, quantity, path_qty):
        """Recurse one prototype. Returns (unit_volume_cm3, unit_mass_kg) for a
        single instance of this component (including sub-tree), or (None, None).

        path_qty = cumulative quantity from the roots down to this node, used
        for the total rollup.
        """
        name = self.name_for(def_label, occ_label)
        is_assembly = bool(self.shape_tool.IsAssembly(def_label))
        notes: list[str] = []

        material = read_material(self.shape_tool, self.material_tool, def_label, occ_label)

        unit_volume = None
        unit_mass = None

        if is_assembly:
            row = BomRow(level, name, parent_name, quantity, None, material, None, notes)
            self.rows.append(row)

            # Group child occurrences by their prototype, preserving first-seen
            # order for determinism.
            comps = TDF_LabelSequence()
            self.shape_tool.GetComponents(def_label, comps)
            groups: OrderedDict[str, list] = OrderedDict()
            for i in range(1, comps.Length() + 1):
                occ = comps.Value(i)
                proto = resolve_referred(self.shape_tool, occ)
                key = _label_entry(proto)
                if key not in groups:
                    groups[key] = [proto, occ, 0]
                groups[key][2] += 1

            sub_vol_sum = 0.0
            sub_vol_known = True
            sub_mass_sum = 0.0
            sub_mass_known = True
            for proto, occ, count in groups.values():
                cv, cm = self.walk(proto, occ, level + 1, name, count, path_qty * count)
                if cv is None:
                    sub_vol_known = False
                else:
                    sub_vol_sum += cv * count
                if cm is None:
                    sub_mass_known = False
                else:
                    sub_mass_sum += cm * count

            # Roll sub-tree volume/mass up onto the assembly row.
            unit_volume = sub_vol_sum if sub_vol_known else None
            unit_mass = sub_mass_sum if sub_mass_known else None
            row.net_volume_cm3 = unit_volume
            row.net_mass_kg = unit_mass
            if not sub_vol_known:
                notes.append("rolled volume incomplete (a sub-part lacks volume)")
            if not sub_mass_known:
                notes.append("rolled mass incomplete (a sub-part lacks mass/density)")

        else:
            # Leaf part: compute net volume from B-rep properties.
            shape = self.shape_tool.GetShape(def_label)
            vr = net_volume_cm3(shape, self.unit, self.counted_solids)
            unit_volume = vr.cm3
            if vr.cm3 is None:
                if vr.has_surface_only:
                    notes.append("non-solid geometry (shell/surface): no volume")
                else:
                    notes.append("no solid geometry: no volume")
            if vr.n_duplicates:
                notes.append(duplicate_geometry_note(vr.n_duplicates))

            # Geometry signals from the same shape. Advisory by
            # contract: measure_geometry nulls individual signals on failure,
            # and this outer guard makes even a total failure cost only the
            # signals — never the row.
            try:
                geometry = measure_geometry(shape, self.unit, unit_volume)
            except Exception:  # noqa: BLE001 — signals are advisory, never fatal
                geometry = None

            # Material / mass.
            if not material:
                notes.append("no material in CAD")
            density = resolve_density(material, self.density_table)
            if material and density is None:
                notes.append(f"material '{material}' not in density table: no mass")
            if unit_volume is not None and density is not None:
                # cm3 -> m3 (/1e6); kg = m3 * kg/m3
                unit_mass = (unit_volume / 1.0e6) * density
            elif unit_volume is not None and density is None and material:
                pass  # already flagged above
            elif unit_volume is None and density is not None:
                notes.append("mass not computed (no volume)")

            self.rows.append(
                BomRow(
                    level,
                    name,
                    parent_name,
                    quantity,
                    unit_volume,
                    material,
                    unit_mass,
                    notes,
                    geometry=geometry,
                )
            )

        # Total rollup accumulation.
        entry = self.rollup.get(name)
        if entry is None:
            self.rollup[name] = {
                "qty": path_qty,
                "unit_vol": unit_volume,
                "unit_mass": unit_mass,
                "material": material,
                "is_assembly": is_assembly,
            }
        else:
            entry["qty"] += path_qty

        return unit_volume, unit_mass


# --------------------------------------------------------------------------- #
# Top-level extraction
# --------------------------------------------------------------------------- #
class ImportUnitError(RuntimeError):
    """OCCT did not accept the import-unit override, so the geometry would
    arrive in a unit other than the one ``volume_to_cm3`` converts from."""


def set_import_unit(unit: str) -> None:
    """Set "xstep.cascade.unit" to ``unit`` and prove it took.

    Call only once a STEP reader exists in the process: the STEP statics are
    registered by the controller the reader's constructor initialises, not at
    import (pythonocc-core 7.8.1.1 on conda-forge). Before that, SetCVal
    returns False and the value is discarded, leaving OCCT's default MM — an
    inch extraction then comes out 25.4**3 = 16387x too large. So a refused
    or unread-back override raises instead of extracting a wrong number.
    """
    token = _OCCT_UNIT_TOKEN.get(unit, "MM")
    accepted = Interface_Static.SetCVal("xstep.cascade.unit", token)
    current = Interface_Static.CVal("xstep.cascade.unit")
    if not accepted or current != token:
        raise ImportUnitError(
            f'OCCT refused import unit {token!r} for "xstep.cascade.unit" '
            f"(SetCVal returned {accepted!r}, reads back {current!r})"
        )


def load_step_document(path: str, unit: str):
    """Load a STEP file via the XCAF path. Returns (doc, shape_tool,
    material_tool). Raises ValueError on read failure, ImportUnitError if the
    import unit could not be set."""
    # In pythonocc-core (OCCT 7.7+) the XCAF document is constructed directly
    # from a plain storage-format string. It must NOT be wrapped in a
    # TCollection_ExtendedString, and no Application.NewDocument() call is needed
    # — doing either aborts the process in 7.8.
    doc = TDocStd_Document("step-bom-xcaf")

    reader = STEPCAFControl_Reader()
    # Tell OCCT which length unit to scale the model to on import, so the
    # geometry matches the unit we convert from. (OCCT scales from the file's
    # declared unit to this target.) Must follow the reader's construction —
    # see set_import_unit. The value is read at ReadFile/Transfer, not here.
    set_import_unit(unit)
    # Pull names, colours and materials into the document.
    try:
        reader.SetNameMode(True)
        reader.SetMatMode(True)
        reader.SetColorMode(True)
    except Exception:
        pass

    status = reader.ReadFile(path)
    if status != IFSelect_RetDone:
        raise ValueError(f"STEP read failed (status={status}) for: {path}")
    if not reader.Transfer(doc):
        raise ValueError(f"STEP transfer into XCAF document failed for: {path}")

    return doc, _shape_tool(doc), _material_tool(doc)


# --------------------------------------------------------------------------- #
# One product, one part
# --------------------------------------------------------------------------- #
@dataclass
class FreeShapePlan:
    """What ``normalise_single_product`` decided: the labels to walk as roots,
    the notes for the product's row, and the labels it renamed."""

    roots: list
    notes: list[str]
    renamed: dict[str, str]
    # The OCCT sequences the roots were taken out of, held for the plan's whole
    # life. ``TDF_LabelSequence.Value(i)`` hands back a reference into the
    # sequence's own storage, not a label that owns itself: let the sequence be
    # collected and every label taken from it dangles, and the next
    # ``GetLabelName`` segfaults the process (observed with pythonocc 7.8.1).
    # Every other caller in this file reads Value(i) inside the loop that owns
    # the sequence, so this is the one place it can happen.
    keepalive: list = field(default_factory=list)
    # The reference-geometry labels dropped from the BOM (shells, faces,
    # wireframes), in candidate order. Nothing in the extraction reads them;
    # they are kept so a caller holding the plan can still reach the file's
    # reference lines and surfaces.
    references: list = field(default_factory=list)


def normalise_single_product(shape_tool, scan: ProductScan) -> FreeShapePlan | None:
    """Collapse a single-product document to the one part it describes.

    Gated on the file's text (exactly one PRODUCT, no assembly occurrence):
    everything else — every real assembly, every multi-product file — takes
    the walker's ordinary path untouched, and returns None here.

    Under the gate the reader's output is one product however it was laid
    out: as several free shapes, as one compound, or as an assembly OCCT
    synthesised around several representation results (there is no NAUO for
    it to be anything else). So a free assembly is flattened one level — its
    component prototypes are the candidates — and each candidate is judged by
    content: a shape holding a solid is a body; a shell, face, wireframe or
    vertex set is reference geometry a BOM cannot give a volume; a body whose solids
    are all the same located solids as one already kept is the same body
    again. Reference and duplicate shapes are dropped with a note; the
    survivor is named after the product (several survivors get ordinals) by
    renaming its XCAF label in memory — the one change this pass makes to the
    document — so the BOM
    walker, ``collect_node_names`` and the glTF writer all read one name.

    The dropped labels are left in the document. Removing them would keep the
    reference geometry out of the GLB, but ``XCAFDoc_ShapeTool::RemoveShape``
    segfaulted the real kernel on the very next ``GetLabelName`` of a
    surviving label (pythonocc 7.8.1), and no cosmetic gain is worth killing
    the process. So the
    3D view still shows the surfaces and the duplicate body, in the base
    material, with no BOM row claiming them — the BOM is one part either way.

    A file with no solid at all keeps its first surface: the row with no
    volume and the "non-solid geometry" note is the honest answer there, and
    a reader of the BOM can treat it as a purchased part.
    """
    if not scan.is_single_product:
        return None

    free = TDF_LabelSequence()
    shape_tool.GetFreeShapes(free)
    # Sequences whose labels outlive this function — see FreeShapePlan.keepalive.
    keepalive: list = [free]
    candidates: list = []
    wrappers: list = []
    for i in range(1, free.Length() + 1):
        top = free.Value(i)
        if shape_tool.IsAssembly(top):
            wrappers.append(top)
            comps = TDF_LabelSequence()
            shape_tool.GetComponents(top, comps)
            keepalive.append(comps)
            seen_entries: set[str] = set()
            for j in range(1, comps.Length() + 1):
                proto = resolve_referred(shape_tool, comps.Value(j))
                entry = _label_entry(proto)
                if entry not in seen_entries:
                    seen_entries.add(entry)
                    candidates.append(proto)
        else:
            candidates.append(top)

    kept: list = []
    references: list[tuple[object, str]] = []
    duplicates: list = []
    seen_solids: list = []
    for label in candidates:
        shape = shape_tool.GetShape(label)
        cls = _free_shape_class(shape)
        if cls != "solid":
            references.append((label, cls))
            continue
        new, _skipped = unique_solids(_solids_of(shape), seen_solids)
        if not new:
            duplicates.append(label)
            continue
        seen_solids.extend(new)
        kept.append(label)

    if not kept and references:
        index = next((k for k, (_, cls) in enumerate(references) if cls == "surface"), 0)
        kept.append(references.pop(index)[0])
    if not kept:
        return None

    renamed: dict[str, str] = {}
    product = scan.product_name
    if product:
        for ordinal, label in enumerate(kept, start=1):
            name = product if len(kept) == 1 else f"{product} (solid {ordinal})"
            if get_label_name(label) != name:
                _set_label_name(label, name)
                renamed[_label_entry(label)] = name

    notes: list[str] = []
    if references:
        notes.append(
            reference_geometry_note(
                len(references), [cls for _, cls in references], scan.reference_reps
            )
        )
    if duplicates:
        notes.append(duplicate_geometry_note(len(duplicates)))

    return FreeShapePlan(kept, notes, renamed, keepalive, [label for label, _ in references])


def walk_assembly(
    shape_tool, material_tool, density_table, unit, plan: FreeShapePlan | None = None
):
    """Walk every top-level (free) shape and build the BOM rows + rollup.

    With a ``plan`` (a single-product file) the roots are the plan's
    and its notes land on the product's row — the first one, as ``main`` does
    with the unit note.
    """
    # Under a plan the roots can hold the same body twice (a bare solid beside
    # a compound wrapping it), so the leaves share one running list of what has
    # been counted. Without a plan every root is its own part and the list stays
    # None, which is the behaviour of a file with several products, byte for byte.
    walker = Walker(shape_tool, material_tool, density_table, unit, None if plan is None else [])
    if plan is None:
        free = TDF_LabelSequence()
        shape_tool.GetFreeShapes(free)
        for i in range(1, free.Length() + 1):
            top = free.Value(i)
            walker.walk(top, None, 0, "", 1, 1)
        return walker
    for top in plan.roots:
        walker.walk(top, None, 0, "", 1, 1)
    if plan.notes and walker.rows:
        walker.rows[0].notes.extend(plan.notes)
    return walker


def extract_bom(
    step_path: str,
    unit: str = "mm",
    density_file: str = DEFAULT_DENSITY_FILE,
    *,
    basis: str | None = None,
):
    """High-level entry point: load, walk, return (rows, rollup, density_table).

    Pure data-out; no file writing. See write_csv / write_xlsx for output.

    With a ``basis`` the model is loaded with the import target equal to the
    unit the file declares — identity scaling, so the coordinates come through
    exactly as written — and converted as if those coordinates were ``basis``.
    That is the one way to recover a file whose declaration is wrong: a
    centimetre-authored file declaring metres reads a million times too large
    under any ``--unit``, because OCCT honours the declaration; read on a cm
    basis it is right.
    """
    density_table = load_density_table(density_file)
    load_unit = unit if basis is None else _identity_load_unit(step_path)
    convert_unit = unit if basis is None else basis
    _doc, shape_tool, material_tool = load_step_document(step_path, load_unit)
    # A single-product file collapses to its one part before the walk.
    plan = normalise_single_product(shape_tool, scan_products(step_path))
    walker = walk_assembly(shape_tool, material_tool, density_table, convert_unit, plan=plan)
    return walker.rows, walker.rollup, density_table


# --------------------------------------------------------------------------- #
# 3D export: binary glTF (.glb).
# --------------------------------------------------------------------------- #
# A viewer can join geometry to the bill of materials by name, so glTF node
# names MUST be the XCAF labels the walker also emits as BOM components.
# RWGltf_CafWriter names nodes from those labels; we only have to (a)
# tessellate the B-rep first — RWGltf exports existing triangulation, it does
# not generate it — and (b) hand it the
# same XCAF document the BOM was read from.
def collect_node_names(shape_tool) -> list[str]:
    """XCAF label names OCCT will assign to glTF nodes, in stable DFS order.

    Mirrors what RWGltf_CafWriter emits (occurrence + prototype labels) so
    a caller can validate the BOM<->geometry join without parsing the GLB.
    """
    names: list[str] = []
    seen: set[tuple[str, str]] = set()

    def visit(occ_label, proto_label):
        for lbl in (occ_label, proto_label):
            if lbl is None:
                continue
            nm = get_label_name(lbl)
            if nm:
                key = (_label_entry(lbl), nm)
                if key not in seen:
                    seen.add(key)
                    names.append(nm)
        if shape_tool.IsAssembly(proto_label):
            comps = TDF_LabelSequence()
            shape_tool.GetComponents(proto_label, comps)
            for i in range(1, comps.Length() + 1):
                occ = comps.Value(i)
                proto = resolve_referred(shape_tool, occ)
                visit(occ, proto)

    free = TDF_LabelSequence()
    shape_tool.GetFreeShapes(free)
    for i in range(1, free.Length() + 1):
        top = free.Value(i)
        visit(top, top)
    return names


def _tessellate_document(shape_tool, deflection_frac: float = 0.005) -> None:
    """Mesh every free shape so RWGltf has triangulation to export.

    Linear deflection is scaled to the overall bounding box (``deflection_frac``
    of the largest span) so quality is consistent across model sizes; angular
    deflection is a fixed 0.5 rad. Triangulation is stored on shared faces, so
    meshing the assembly compounds covers every instance.
    """
    from OCC.Core.BRepMesh import BRepMesh_IncrementalMesh

    free = TDF_LabelSequence()
    shape_tool.GetFreeShapes(free)
    shapes = [shape_tool.GetShape(free.Value(i)) for i in range(1, free.Length() + 1)]

    box = Bnd_Box()
    for shp in shapes:
        _bnd_add(shp, box)
    linear = 0.5
    if not box.IsVoid():
        xmin, ymin, zmin, xmax, ymax, zmax = box.Get()
        span = max(xmax - xmin, ymax - ymin, zmax - zmin)
        if span > 0:
            # Floor the deflection so a pathologically tiny span can't drive it
            # toward zero and make BRepMesh generate a runaway-dense mesh (hang).
            linear = max(span * deflection_frac, 1e-4)

    for shp in shapes:
        BRepMesh_IncrementalMesh(shp, linear, False, 0.5, True)


def export_glb(doc, shape_tool, out_path: str) -> None:
    """Write a binary glTF (.glb) from an XCAF document.

    Node names are the XCAF labels (the BOM join key). Raises RuntimeError when
    the OCCT build lacks RWGltf or the write fails — callers isolate this so a
    GLB failure never breaks BOM output.
    """
    try:
        from OCC.Core.Message import Message_ProgressRange
        from OCC.Core.RWGltf import RWGltf_CafWriter
        from OCC.Core.TColStd import TColStd_IndexedDataMapOfStringString
    except ImportError as exc:
        raise RuntimeError(
            f"GLB export needs OCCT RWGltf (pythonocc-core with glTF support); import failed: {exc}"
        ) from exc

    _tessellate_document(shape_tool)
    # The metadata map must be non-empty — RWGltf_CafWriter aborts on an empty
    # one (Standard_NullObject, an uncatchable C++ terminate).
    file_info = TColStd_IndexedDataMapOfStringString()
    file_info.Add(
        TCollection_AsciiString("generator"),
        TCollection_AsciiString("loopforgelab step_bom"),
    )
    writer = RWGltf_CafWriter(out_path, True)  # True => binary .glb
    ok = writer.Perform(doc, file_info, Message_ProgressRange())
    if not ok:
        raise RuntimeError(f"RWGltf_CafWriter reported failure writing {out_path}")


def export_glb_from_step(
    step_path: str,
    out_path: str,
    unit: str = "mm",
    nodes_path: str | None = None,
    *,
    basis: str | None = None,
) -> list[str]:
    """Load a STEP via XCAF and write a .glb (+ optional node-name sidecar JSON).

    Returns the glTF node names. Separate from extract_bom so BOM extraction is
    never coupled to 3D export succeeding. Under a ``basis`` the geometry is
    loaded the same identity way as the BOM (raw coordinates, in ``basis``
    units): the viewer fits the model to its frame and joins by name, so the
    absolute scale of the GLB is immaterial — what matters is that it is the
    same solid the BOM measured.
    """
    load_unit = unit if basis is None else _identity_load_unit(step_path)
    doc, shape_tool, _material_tool = load_step_document(step_path, load_unit)
    # The same collapse the BOM path ran — a second document, so it
    # has to be applied again for the node names to be the BOM's.
    #
    # The plan is BOUND, not discarded. Its ``keepalive`` holds the
    # TDF_LabelSequences its roots point into, and dropping the plan on the
    # floor frees them at the end of the statement, after which reading one of
    # its labels segfaults the process (see FreeShapePlan.keepalive). Nothing
    # below reads a plan label, but a local that outlives the export costs
    # nothing and keeps it that way if something ever does.
    plan = normalise_single_product(shape_tool, scan_products(step_path))
    export_glb(doc, shape_tool, out_path)
    names = collect_node_names(shape_tool)
    del plan  # explicit: alive across the export and the name walk, not before
    if nodes_path:
        with open(nodes_path, "w", encoding="utf-8") as fh:
            json.dump({"schema": 1, "nodes": names}, fh, indent=2)
            fh.write("\n")
    return names


# --------------------------------------------------------------------------- #
# Output
# --------------------------------------------------------------------------- #
def write_csv(rows: list[BomRow], path: str):
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(COLUMNS)
        for r in rows:
            writer.writerow(r.to_record())


def _rollup_records(rollup: OrderedDict[str, dict]) -> list[list]:
    records = []
    for name, info in rollup.items():
        vol = info["unit_vol"]
        mass = info["unit_mass"]
        qty = info["qty"]
        records.append(
            [
                name,
                "assembly" if info["is_assembly"] else "part",
                qty,
                "" if vol is None else round(vol, 6),
                "" if vol is None else round(vol * qty, 6),
                info["material"] or "",
                "" if mass is None else round(mass, 6),
                "" if mass is None else round(mass * qty, 6),
            ]
        )
    return records


ROLLUP_COLUMNS = [
    "Component",
    "Kind",
    "Total quantity",
    "Unit net volume (cm3)",
    "Total net volume (cm3)",
    "Material (from CAD)",
    "Unit net mass (kg)",
    "Total net mass (kg)",
]


def write_rollup_csv(rollup, path: str):
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(ROLLUP_COLUMNS)
        writer.writerows(_rollup_records(rollup))


def bom_to_json_payload(
    rows: list[BomRow], rollup, source_file: str, unit: str, unit_source: str = "explicit"
) -> dict:
    """Build the machine-readable document a program reads.
    Notes stay a
    real list and floats are emitted unrounded — this is the lossless sibling
    of the CSV writers.

    ``unit_source`` says how ``unit`` was chosen: "explicit" (caller passed
    --unit), "declared" (read from the file) or "assumed_mm" (nothing declared).
    Additive — the schema stays 1 and a reader that ignores it sees the same
    document it always did.

    ``geometry`` follows the same additive convention: one extra key on
    every row — the geometry signal dict (``GEOMETRY_KEYS``) for a measured leaf
    part, null for assemblies and failed measurements. Schema stays 1; readers
    that ignore it, and documents that predate it, keep working unchanged.
    """
    return {
        "schema": 1,
        "source_file": os.path.basename(source_file),
        "unit": unit,
        "unit_source": unit_source,
        "rows": [
            {
                "level": r.level,
                "component": r.component,
                "parent": r.parent,
                "quantity": r.quantity,
                "net_volume_cm3": r.net_volume_cm3,
                "material": r.material,
                "net_mass_kg": r.net_mass_kg,
                "notes": list(r.notes),
                "geometry": r.geometry,
            }
            for r in rows
        ],
        "rollup": [
            {
                "component": name,
                "kind": "assembly" if info["is_assembly"] else "part",
                "total_qty": info["qty"],
                "unit_net_volume_cm3": info["unit_vol"],
                "unit_net_mass_kg": info["unit_mass"],
                "material": info["material"],
            }
            for name, info in rollup.items()
        ],
    }


def write_json(
    rows: list[BomRow],
    rollup,
    source_file: str,
    unit: str,
    path: str,
    unit_source: str = "explicit",
):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(bom_to_json_payload(rows, rollup, source_file, unit, unit_source), fh, indent=2)
        fh.write("\n")


def write_xlsx(rows: list[BomRow], rollup, path: str):
    """Write BOM + rollup to an .xlsx with two sheets. Requires openpyxl."""
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font
    except ImportError as exc:
        raise RuntimeError(
            "openpyxl is required for --xlsx output. "
            "Install it (it is in environment.yml) or omit --xlsx."
        ) from exc
    wb = Workbook()
    ws = wb.active
    ws.title = "BOM"
    ws.append(COLUMNS)
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for r in rows:
        ws.append(r.to_record())

    ws2 = wb.create_sheet("BOM_rollup")
    ws2.append(ROLLUP_COLUMNS)
    for cell in ws2[1]:
        cell.font = Font(bold=True)
    for rec in _rollup_records(rollup):
        ws2.append(rec)

    # Reasonable column widths.
    for sheet in (ws, ws2):
        for col in sheet.columns:
            width = max((len(str(c.value)) for c in col if c.value is not None), default=8)
            sheet.column_dimensions[col[0].column_letter].width = min(max(width + 2, 10), 40)
    wb.save(path)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _print_summary(rows, rollup, density_table, unit, density_file, unit_source="explicit"):
    n_no_mat = sum(1 for r in rows if "no material in CAD" in "; ".join(r.notes))
    n_no_vol = sum(1 for r in rows if r.net_volume_cm3 is None)
    sys.stderr.write(
        f"Parsed {len(rows)} BOM rows ({len(rollup)} unique components).\n"
        f"Model unit: {unit} ({unit_source}; volume reported in cm3).\n"
        f"Density table: {density_file} ({len(density_table)} grades).\n"
        f"Rows with no material in CAD: {n_no_mat}; rows with no volume: {n_no_vol}.\n"
    )


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="step2forge",
        description="Extract a BOM skeleton (structure + qty + volume + mass) "
        "from a STEP assembly.",
    )
    p.add_argument("step_file", help="Input STEP assembly (.step/.stp)")
    p.add_argument(
        "-o",
        "--output",
        default=None,
        help="Output CSV path (default: <step_file>.bom.csv). A <...>.rollup.csv is also written.",
    )
    p.add_argument(
        "--xlsx", action="store_true", help="Also write an .xlsx workbook (BOM + rollup sheets)."
    )
    p.add_argument(
        "--json",
        dest="json_out",
        default=None,
        help="Also write rows + rollup as one JSON document at this path (machine-readable).",
    )
    p.add_argument(
        "--glb",
        dest="glb_out",
        default=None,
        help="Also write a binary glTF (.glb) of the geometry at this "
        "path (for a 3D viewer). glTF node names are the "
        "XCAF labels — the same names used as BOM components.",
    )
    p.add_argument(
        "--nodes",
        dest="nodes_out",
        default=None,
        help="With --glb, also write the glTF node names as JSON here "
        "(for join-coverage validation).",
    )
    p.add_argument(
        "--unit",
        choices=sorted([*LINEAR_TO_CM, AUTO_UNIT]),
        default=AUTO_UNIT,
        help="Model length unit for volume conversion (default: auto "
        "— read the unit the STEP file declares, falling back to "
        "mm with a note when it declares none). Naming a unit "
        "has OCCT convert the file into that unit as it is read.",
    )
    p.add_argument(
        "--basis",
        choices=sorted(LINEAR_TO_CM),
        default=None,
        help="Read the file's numbers AS this unit, whatever it declares. "
        "Unlike --unit, which OCCT scales the declared unit to, "
        "this overrides the declaration itself — the recovery for a file "
        "whose header is wrong by a unit. Reported as unit_source "
        "'override'. Cannot be combined with an explicit --unit.",
    )
    p.add_argument(
        "--density-file",
        default=DEFAULT_DENSITY_FILE,
        help="Editable grade->density CSV (default: materials_density.csv).",
    )
    p.add_argument("-q", "--quiet", action="store_true", help="Suppress the stderr summary.")
    return p


def main(argv=None) -> int:
    args = build_arg_parser().parse_args(argv)

    if not os.path.exists(args.step_file):
        sys.stderr.write(f"ERROR: input file not found: {args.step_file}\n")
        return 2

    if args.basis is not None and args.unit != AUTO_UNIT:
        sys.stderr.write(
            "ERROR: --basis overrides the file's declaration; --unit is an import "
            "target — choose one\n"
        )
        return 2

    unit, unit_source = resolve_unit(args.step_file, args.unit, basis=args.basis)

    try:
        rows, rollup, density_table = extract_bom(
            args.step_file, unit=unit, density_file=args.density_file, basis=args.basis
        )
    except (ValueError, ImportUnitError) as exc:
        sys.stderr.write(f"ERROR: {exc}\n")
        return 1

    if unit_source == "assumed_mm":
        # Flag the top-level rows only: the assumption is a property of the
        # file, and repeating it on every leaf would drown the notes column.
        for r in rows:
            if r.level == 0:
                r.notes.append(UNIT_UNDECLARED_NOTE)

    out_csv = args.output or (os.path.splitext(args.step_file)[0] + ".bom.csv")
    base = os.path.splitext(out_csv)[0]
    rollup_csv = base + ".rollup.csv"

    write_csv(rows, out_csv)
    write_rollup_csv(rollup, rollup_csv)
    written = [out_csv, rollup_csv]

    if args.xlsx:
        xlsx_path = base + ".xlsx"
        write_xlsx(rows, rollup, xlsx_path)
        written.append(xlsx_path)

    if args.json_out:
        write_json(rows, rollup, args.step_file, unit, args.json_out, unit_source)
        written.append(args.json_out)

    if args.glb_out:
        # 3D export is isolated: a GLB failure warns but never fails the BOM.
        try:
            export_glb_from_step(
                args.step_file,
                args.glb_out,
                unit=unit,
                nodes_path=args.nodes_out,
                basis=args.basis,
            )
            written.append(args.glb_out)
            if args.nodes_out:
                written.append(args.nodes_out)
        except Exception as exc:  # noqa: BLE001 — GLB is best-effort by design
            sys.stderr.write(f"WARNING: GLB export skipped: {exc}\n")

    if not args.quiet:
        _print_summary(rows, rollup, density_table, unit, args.density_file, unit_source)
    sys.stderr.write("Wrote: " + ", ".join(written) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
