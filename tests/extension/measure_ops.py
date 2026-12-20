"""An application's own command line, built on step2forge's (docs/extending.md).

It keeps ``features`` and ``heal``, annotates every listed feature with the
part's face count, and adds ``measure``: a part's longest edge, refused when
it is shorter than ``--min-mm``.

    python -m measure_ops measure FILE --json OUT [--part P] [--min-mm X]
"""

from __future__ import annotations

import sys

from step2forge import ops, refusal
from step2forge.refusal import Refused

refusal.allow_codes(["edge_too_short"], suggestion_fields=["min_mm"])


def longest_edge_mm(shape, unit_mm: float) -> float:
    from OCC.Core.BRepGProp import brepgprop
    from OCC.Core.GProp import GProp_GProps
    from OCC.Core.TopAbs import TopAbs_EDGE
    from OCC.Core.TopExp import TopExp_Explorer

    longest = 0.0
    edges = TopExp_Explorer(shape, TopAbs_EDGE)
    while edges.More():
        props = GProp_GProps()
        brepgprop.LinearProperties(edges.Current(), props)
        longest = max(longest, props.Mass())
        edges.Next()
    return longest * unit_mm


def run_measure(args) -> dict:
    from step2forge.leaves import find_leaf, open_model

    model = open_model(args.file, args.unit, args.basis)
    leaves = [find_leaf(model.leaves, args.part)] if args.part else model.leaves
    parts = []
    for leaf in leaves:
        length = longest_edge_mm(model.shape_tool.GetShape(leaf.label), model.unit_mm)
        if length < args.min_mm:
            raise Refused(
                "edge_too_short",
                f"{leaf.name}: longest edge {length:.3f} mm is under {args.min_mm} mm",
                {"min_mm": round(length, 3)},
            )
        parts.append({"part": leaf.name, "longest_edge_mm": length})
    return {"schema": 1, "unit": model.unit, "unit_source": model.unit_source, "parts": parts}


def faces_in_part(kind: str, feature: object, payload: dict, n_faces: int) -> dict:
    return {**payload, "faces_in_part": n_faces}


OPS = {
    **ops.OPS,
    "features": lambda args: ops.run_features(args, annotate=faces_in_part),
    "measure": run_measure,
}


def build_parser():
    parser = ops.build_parser(OPS)
    parser.add_argument("--min-mm", type=float, default=0.0)
    return parser


if __name__ == "__main__":
    sys.exit(ops.main(ops=OPS, parser=build_parser()))
