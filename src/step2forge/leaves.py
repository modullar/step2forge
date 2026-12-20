"""The leaves of an XCAF document, named the way the BOM names them.

A part is addressed by the name the engineer sees in the BOM, so the leaf walk
here must name prototypes exactly as ``step_bom.Walker`` does (definition label
first, then the occurrence label, then ``Unnamed_<entry>``) and walk the same
roots (``FreeShapePlan.roots`` for a single-product file, the free shapes
otherwise). ``test_leaves.py`` pins that agreement on every sample model.

A leaf is a prototype, not an occurrence: what is reported for it holds for
every instance.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import step_bom as sb
from .refusal import Refused


@dataclass
class Leaf:
    name: str
    entry: str
    label: object = field(repr=False)


@dataclass
class LeafSet:
    leaves: list[Leaf]
    # The TDF_LabelSequences the leaf labels were read out of. A label from
    # ``Value(i)`` points into its sequence's storage, so the sequence must
    # outlive the label (see step_bom.FreeShapePlan.keepalive).
    keepalive: list = field(default_factory=list, repr=False)


def leaf_prototypes(shape_tool, plan) -> LeafSet:
    """Every distinct leaf prototype under the walker's roots, first-seen order."""
    seen: dict[str, Leaf] = {}
    keepalive: list = []
    walker = sb.Walker(shape_tool, None, {}, "mm")

    def visit(label, occ) -> None:
        if shape_tool.IsAssembly(label):
            comps = sb.TDF_LabelSequence()
            shape_tool.GetComponents(label, comps)
            keepalive.append(comps)
            for i in range(1, comps.Length() + 1):
                o = comps.Value(i)
                visit(sb.resolve_referred(shape_tool, o), o)
            return
        entry = sb._label_entry(label)
        if entry not in seen:
            seen[entry] = Leaf(walker.name_for(label, occ), entry, label)

    if plan is not None:
        roots = list(plan.roots)
    else:
        free = sb.TDF_LabelSequence()
        shape_tool.GetFreeShapes(free)
        keepalive.append(free)
        roots = [free.Value(i) for i in range(1, free.Length() + 1)]
    for root in roots:
        visit(root, None)
    return LeafSet(list(seen.values()), keepalive)


def find_leaf(leaves: list[Leaf], part: str) -> Leaf:
    """The one leaf named ``part``.

    Two distinct prototypes sharing a name are refused rather than guessed
    between: the BOM shows them as one name, so the engineer cannot have meant
    one of them in particular.
    """
    matches = [leaf for leaf in leaves if leaf.name == part]
    if not matches:
        known = ", ".join(sorted({leaf.name for leaf in leaves})[:20])
        raise Refused("part_not_found", f"no part named {part!r}; parts: {known}")
    if len(matches) > 1:
        raise Refused(
            "ambiguous_part",
            f"{len(matches)} different parts are named {part!r}; refused rather than guessed",
        )
    return matches[0]


@dataclass
class OpenModel:
    """A STEP file loaded the way every geometry operation needs it.

    Loaded at the *identity* unit (the one the file declares, so OCCT rescales
    nothing and the coordinates are the file's own numbers); ``unit_cm`` turns
    them into centimetres, from the ``basis`` when one overrides the
    declaration, else from the declared unit. ``unit``/``unit_source`` are what
    ``/extract`` would report for the same arguments.
    """

    path: str
    doc: object = field(repr=False)
    shape_tool: object = field(repr=False)
    material_tool: object = field(repr=False)
    plan: object = field(repr=False)
    leafset: LeafSet = field(repr=False)
    load_unit: str
    unit_cm: float
    unit: str
    unit_source: str

    @property
    def leaves(self) -> list[Leaf]:
        return self.leafset.leaves

    @property
    def unit_mm(self) -> float:
        return self.unit_cm * 10.0


def open_model(path: str, unit: str = sb.AUTO_UNIT, basis: str | None = None) -> OpenModel:
    from .step_products import scan_products

    resolved, unit_source = sb.resolve_unit(path, unit, basis=basis)
    load_unit = sb._identity_load_unit(path)
    doc, shape_tool, material_tool = sb.load_step_document(path, load_unit)
    plan = sb.normalise_single_product(shape_tool, scan_products(path))
    return OpenModel(
        path=path,
        doc=doc,
        shape_tool=shape_tool,
        material_tool=material_tool,
        plan=plan,
        leafset=leaf_prototypes(shape_tool, plan),
        load_unit=load_unit,
        unit_cm=sb.LINEAR_TO_CM[basis or load_unit],
        unit=resolved,
        unit_source=unit_source,
    )
