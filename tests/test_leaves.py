"""Leaf naming: a part is addressed by its BOM name, so the leaf walk must
name exactly what ``extract_bom`` names, on every sample model."""

import pytest
from marks import MODELS, needs_occt

from step2forge.refusal import Refused

MODEL_NAMES = sorted(p.name for p in MODELS.glob("*.st*p"))


def test_the_sample_models_are_found():
    assert "hero_assembly_mm.step" in MODEL_NAMES


@needs_occt
@pytest.mark.parametrize("model", MODEL_NAMES)
def test_leaf_names_are_the_bom_leaf_rows(model):
    from step2forge import step_bom as sb
    from step2forge.leaves import open_model

    path = str(MODELS / model)
    m = open_model(path)
    rows, _rollup, _table = sb.extract_bom(path, unit=m.load_unit)
    assemblies = {r.parent for r in rows}
    assert sorted(leaf.name for leaf in m.leaves) == sorted(
        {r.component for r in rows if r.component not in assemblies}
    )
    # One entry per prototype: an instanced part is one leaf, not one per copy.
    assert len({leaf.entry for leaf in m.leaves}) == len(m.leaves)


def _leaf(name, entry):
    from step2forge.leaves import Leaf

    return Leaf(name, entry, None)


def test_find_leaf_returns_the_one_match():
    from step2forge.leaves import find_leaf

    leaves = [_leaf("Cap", "0:1:1:1"), _leaf("Tube", "0:1:1:2")]
    assert find_leaf(leaves, "Tube").entry == "0:1:1:2"


def test_find_leaf_refuses_an_unknown_part_and_names_the_known_ones():
    from step2forge.leaves import find_leaf

    with pytest.raises(Refused) as exc:
        find_leaf([_leaf("Cap", "a"), _leaf("Tube", "b")], "Lid")
    assert exc.value.code == "part_not_found"
    assert "Cap, Tube" in exc.value.detail


def test_find_leaf_refuses_two_prototypes_with_one_name():
    from step2forge.leaves import find_leaf

    with pytest.raises(Refused) as exc:
        find_leaf([_leaf("Bolt", "a"), _leaf("Bolt", "b")], "Bolt")
    assert exc.value.code == "ambiguous_part"
