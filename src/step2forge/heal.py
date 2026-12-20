"""Healing a leaf before it is measured for features.

Levels, cheapest first:

* **L0** — check only: the shape as uploaded.
* **L1** — ``ShapeFix_Shape``: orientation, small gaps, wire order.
* **L2** — L1 plus sewing (tolerance tied to the bounding-box diagonal) and
  ``ShapeFix_Solid``, for faces that arrived unsewn or as a bare shell.

Never ``ShapeUpgrade_UnifySameDomain``: merging faces renumbers them and would
change every feature id already reported.

``decide`` is pure: the lowest level whose result is one valid solid that
moved the geometry by no more than the drift limits. Every sample model's
leaves are valid as exported, so the limits below are starting values.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from . import brep
from .contract import HEAL_LEVELS
from .refusal import Refused

# How far a heal may move the part and still be the part the engineer uploaded.
# Volume is reported but not judged: the shape a heal starts from is invalid,
# and an invalid B-rep's volume is no measurement (a cube with one face
# flipped measures half its volume). Area and bbox ignore orientation.
MAX_HEAL_DRIFT = {"area": 1e-3, "bbox": 1e-3}
# L2's sewing tolerance, as a fraction of the bounding-box diagonal.
SEW_TOL_FRACTION = 1e-4

ZERO_DRIFT = {"volume": 0.0, "area": 0.0, "bbox": 0.0}


@dataclass(frozen=True)
class LevelReport:
    level: str
    valid: bool
    n_solids: int
    # Against the shape as uploaded; None when it could not be measured.
    drift: dict | None
    error: str | None = None

    @property
    def usable(self) -> bool:
        return self.valid and self.n_solids == 1 and self.error is None

    def to_dict(self) -> dict:
        return {
            "level": self.level,
            "valid": self.valid,
            "n_solids": self.n_solids,
            "drift": self.drift,
            "error": self.error,
        }


def within_drift(drift: dict | None) -> bool:
    if drift is None:
        return False
    return all(math.isfinite(drift[k]) and drift[k] <= limit for k, limit in MAX_HEAL_DRIFT.items())


def decide(reports: list[LevelReport]) -> str | None:
    """The lowest level that is one valid solid within the drift limits.

    L0 needs no drift check (it is the upload). A healed level with an
    unmeasurable as-uploaded shape (a lone face has no volume) has no drift to
    compare, so it is judged on validity alone — that is what healing is for.
    """
    for rep in sorted(reports, key=lambda r: HEAL_LEVELS.index(r.level)):
        if not rep.usable:
            continue
        if rep.level == "L0" or rep.drift is None or within_drift(rep.drift):
            return rep.level
    return None


# ── kernel ──────────────────────────────────────────────────────────────


def heal_l1(shape):
    from OCC.Core.ShapeFix import ShapeFix_Shape

    sf = ShapeFix_Shape(shape)
    sf.Perform()
    return sf.Shape()


def heal_l2(shape):
    from OCC.Core.BRep import BRep_Builder
    from OCC.Core.BRepBuilderAPI import BRepBuilderAPI_Sewing
    from OCC.Core.ShapeFix import ShapeFix_Solid
    from OCC.Core.TopAbs import TopAbs_SHELL
    from OCC.Core.TopExp import TopExp_Explorer
    from OCC.Core.TopoDS import TopoDS_Compound, topods

    box = brep.raw_bbox(shape)
    diag = math.dist(box[:3], box[3:]) if box else 1.0
    sew = BRepBuilderAPI_Sewing(max(1e-7, SEW_TOL_FRACTION * diag))
    sew.Add(shape)
    sew.Perform()
    sewn = sew.SewedShape()
    shells = []
    exp = TopExp_Explorer(sewn, TopAbs_SHELL)
    while exp.More():
        shells.append(topods.Shell(exp.Current()))
        exp.Next()
    if not shells:
        return heal_l1(sewn)
    solids = [ShapeFix_Solid().SolidFromShell(s) for s in shells]
    if len(solids) == 1:
        return heal_l1(solids[0])
    comp, builder = TopoDS_Compound(), BRep_Builder()
    builder.MakeCompound(comp)
    for s in solids:
        builder.Add(comp, s)
    return heal_l1(comp)


_HEALERS = {"L0": lambda s: s, "L1": heal_l1, "L2": heal_l2}


def _measure(shape) -> dict | None:
    try:
        d = brep.describe(shape)
    except Exception:  # noqa: BLE001 — unmeasurable is an answer
        return None
    return d if d["bbox"] and d["volume"] > 0 else None


def heal_all(shape) -> tuple[list[LevelReport], dict]:
    """A report for every level, and the healed shape per usable level."""
    base = _measure(shape)
    reports, shapes = [], {}
    for level in HEAL_LEVELS:
        try:
            healed = _HEALERS[level](shape)
            solids = brep.unique_solids_of(healed)
            valid = brep.is_valid(healed)
            after = _measure(healed)
            drift = None if level == "L0" else (brep.drift(base, after) if base and after else None)
            rep = LevelReport(level, valid, len(solids), ZERO_DRIFT if level == "L0" else drift)
            if rep.usable:
                shapes[level] = solids[0]
        except Exception as exc:  # noqa: BLE001 — a failed level is a data point
            rep = LevelReport(level, False, 0, None, f"{type(exc).__name__}: {exc}")
        reports.append(rep)
        if level == "L0" and rep.usable:
            break  # nothing to heal: never pay for L1/L2 on a good upload
    return reports, shapes


def heal_leaf(shape) -> tuple[object, str, dict]:
    """(the one solid to work on, the level that produced it, its drift).

    Refusals: ``not_a_solid`` when even L2 finds no solid, ``multi_solid_leaf``
    when the upload holds several bodies (a weldment leaf — never healed into
    one), ``invalid_geometry`` when no level yields one valid solid in limits.
    """
    solids = brep.unique_solids_of(shape)
    if len(solids) > 1:
        raise Refused("multi_solid_leaf", f"the part holds {len(solids)} solids; name one body")
    reports, shapes = heal_all(shape)
    level = decide(reports)
    if level is not None:
        rep = next(r for r in reports if r.level == level)
        solid = shapes[level]
        # Every tolerance downstream (feature pairing) is a fraction of the
        # box: a solid whose box cannot be measured, for any reason, cannot be
        # judged. Refused here, it is one part declined, not a crash of the
        # whole read.
        try:
            box = brep.raw_bbox(solid)
        except Exception as exc:
            raise Refused("invalid_geometry", f"bounding box unavailable: {exc}") from exc
        if box is None:
            raise Refused("invalid_geometry", "the part's bounding box is empty")
        return solid, level, rep.drift or ZERO_DRIFT
    if not solids and not any(r.n_solids for r in reports):
        raise Refused("not_a_solid", "the part has no solid body (surfaces or wireframe only)")
    summary = "; ".join(
        f"{r.level}: valid={r.valid} solids={r.n_solids}"
        + (f" drift={r.drift}" if r.drift else "")
        + (f" ({r.error})" if r.error else "")
        for r in reports
    )
    raise Refused("invalid_geometry", f"no heal level gives one valid solid: {summary}")
