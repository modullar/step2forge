"""Command line for reading a STEP file's parts: ``features | heal``.

One process per request, so a crash or hang in the CAD kernel ends that
process and nothing else. Every command writes its answer as JSON to
``--json``:

* success: the command's payload, exit 0;
* a refusal: ``{"refusal": {"code", "detail"}}``, exit 3 (``EXIT_REFUSED``);
* anything else: no JSON, a nonzero exit, a traceback on stderr.

    python -m step2forge.ops features FILE --json OUT [--unit U] [--basis B] [--part P]
    python -m step2forge.ops heal     FILE --json OUT [--unit U] [--basis B] [--part P]

``features`` lists each part's detected features. A part is ``readable`` when
its solid could be read and healed; otherwise ``reason`` carries the refusal
code and the part has no features. ``heal`` is a diagnostic: every repair
level's report per part, and the level that would be chosen.

An application built on this package can register its own commands: extend
``OPS``, add arguments to ``build_parser(ops)``'s parser and call
``main(ops=..., parser=...)`` from its own module (see docs/extending.md).
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Mapping

from step2forge.contract import SCHEMA
from step2forge.refusal import Refused
from step2forge.step_bom import AUTO_UNIT, LINEAR_TO_CM

EXIT_REFUSED = 3


def part_entry(model, leaf, annotate=None) -> dict:
    """One part's features, or why its solid could not be read.

    ``annotate`` is handed to the feature payload so a caller can extend each
    feature; the plain listing passes none.
    """
    from step2forge import features, heal

    try:
        solid, level, _drift = heal.heal_leaf(model.shape_tool.GetShape(leaf.label))
    except Refused as exc:
        return {
            "part": leaf.name,
            "readable": False,
            "reason": exc.code,
            "n_faces": 0,
            "heal_level": "L0",
            "features": [],
        }
    _faces, detected = features.detect(solid, model.unit_cm)
    return {
        "part": leaf.name,
        "readable": True,
        "reason": None,
        "n_faces": detected.n_faces,
        "heal_level": level,
        "features": detected.payload(model.unit_cm, annotate),
    }


def _selected_leaves(model, part: str) -> list:
    from step2forge.leaves import find_leaf

    return [find_leaf(model.leaves, part)] if part else list(model.leaves)


def _header(model) -> dict:
    return {"schema": SCHEMA, "unit": model.unit, "unit_source": model.unit_source}


def run_features(args, annotate=None) -> dict:
    """The ``features`` payload. ``annotate``, when given, is passed to
    ``Detected.payload`` for every readable part: it is called as
    ``annotate(kind, feature, payload, n_faces)`` and returns the dict to list
    in place of ``payload``."""
    from step2forge.leaves import open_model

    model = open_model(args.file, args.unit, args.basis)
    parts = [part_entry(model, leaf, annotate) for leaf in _selected_leaves(model, args.part)]
    return {**_header(model), "parts": parts}


def run_heal(args) -> dict:
    """Every repair level's report per part, and the level chosen."""
    from step2forge import heal
    from step2forge.leaves import open_model

    model = open_model(args.file, args.unit, args.basis)
    parts = []
    for leaf in _selected_leaves(model, args.part):
        reports, _shapes = heal.heal_all(model.shape_tool.GetShape(leaf.label))
        parts.append(
            {
                "part": leaf.name,
                "level": heal.decide(reports),
                "reports": [r.to_dict() for r in reports],
            }
        )
    return {**_header(model), "parts": parts}


OPS: dict[str, Callable[[argparse.Namespace], dict]] = {
    "features": run_features,
    "heal": run_heal,
}


def build_parser(ops: Mapping = OPS) -> argparse.ArgumentParser:
    """The command line's parser for the commands in ``ops``: ``command FILE
    --json OUT [--unit U] [--basis B] [--part P]``. A caller adds arguments of
    its own to the returned parser; every command sees them all."""
    p = argparse.ArgumentParser(prog="step2forge-ops", description=__doc__.split("\n")[0])
    p.add_argument("command", choices=sorted(ops))
    p.add_argument("file")
    p.add_argument("--json", dest="json_out", required=True)
    p.add_argument("--unit", default=AUTO_UNIT, choices=sorted([*LINEAR_TO_CM, "auto"]))
    p.add_argument("--basis", default=None, choices=sorted(LINEAR_TO_CM))
    p.add_argument("--part", default="")
    return p


def main(
    argv=None,
    *,
    ops: Mapping = OPS,
    parser: argparse.ArgumentParser | None = None,
) -> int:
    """Parse ``argv`` (``sys.argv[1:]`` when None), run the named command and
    write its answer to ``--json``; the exit status.

    ``ops`` maps a command name to a function that takes the parsed arguments
    and returns the payload dict; ``parser`` is the parser to use (by default
    ``build_parser(ops)``). The payload is written with exit 0. A ``Refused``
    raised by the command is written as ``exc.to_payload()`` with exit 3
    (``EXIT_REFUSED``), so a ``Refused`` subclass can shape its own payload.
    Any other exception propagates: no JSON, a traceback, a nonzero exit,
    which the service reports as a failure.
    """
    args = (parser or build_parser(ops)).parse_args(argv)
    try:
        payload = ops[args.command](args)
        code = 0
    except Refused as exc:
        payload, code = exc.to_payload(), EXIT_REFUSED
    with open(args.json_out, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)
    return code


if __name__ == "__main__":
    sys.exit(main())
