"""The healer: the pure decision table, then real defects."""

import pytest
from marks import MODELS, needs_occt

from step2forge import heal
from step2forge.heal import LevelReport
from step2forge.refusal import Refused

OK = {"volume": 0.0, "area": 0.0, "bbox": 0.0}
MOVED = {"volume": 0.0, "area": 0.2, "bbox": 0.0}


@pytest.mark.parametrize(
    ("reports", "want"),
    [
        # a good upload is never healed
        ([LevelReport("L0", True, 1, OK)], "L0"),
        # the lowest level that works wins
        (
            [
                LevelReport("L0", False, 1, OK),
                LevelReport("L1", True, 1, OK),
                LevelReport("L2", True, 1, OK),
            ],
            "L1",
        ),
        # L1 leaves several solids: sewing is needed
        (
            [
                LevelReport("L0", True, 0, OK),
                LevelReport("L1", True, 2, OK),
                LevelReport("L2", True, 1, OK),
            ],
            "L2",
        ),
        # a heal that moves the surface too far is not the uploaded part
        (
            [LevelReport("L0", False, 1, OK), LevelReport("L1", True, 1, MOVED)],
            None,
        ),
        # volume drift alone is reported, not judged: the input was invalid
        (
            [
                LevelReport("L0", False, 1, OK),
                LevelReport("L1", True, 1, {**OK, "volume": 0.5}),
            ],
            "L1",
        ),
        # nothing measurable to drift from (a lone face): validity decides
        ([LevelReport("L0", True, 0, OK), LevelReport("L2", True, 1, None)], "L2"),
        # a level that raised is never chosen
        (
            [LevelReport("L0", False, 1, OK), LevelReport("L1", True, 1, OK, "boom")],
            None,
        ),
        # order of the reports does not matter
        ([LevelReport("L2", True, 1, OK), LevelReport("L1", True, 1, OK)], "L1"),
        ([], None),
    ],
)
def test_decide_picks_the_lowest_level_that_is_one_valid_solid_in_limits(reports, want):
    assert heal.decide(reports) == want


def test_an_infinite_drift_is_out_of_limits():
    assert heal.within_drift({"volume": 0.0, "area": float("inf"), "bbox": 0.0}) is False
    assert heal.within_drift(None) is False


# ── kernel lane ─────────────────────────────────────────────────────────


@needs_occt
@pytest.mark.parametrize("name", ["unsewn_box", "displaced_face", "reversed_face", "lone_face"])
def test_each_defect_lands_at_its_level(name):
    from step2forge.samples import make_defect_fixtures as defects

    build, want = defects.DEFECTS[name]
    reports, shapes = heal.heal_all(build())
    # A fixture that is not broken tests nothing.
    assert not reports[0].usable, f"{name} is valid as built"
    assert heal.decide(reports) == want
    if want is not None:
        from step2forge import brep

        assert brep.raw_volume(shapes[want]) == pytest.approx(defects.SIZE**3, rel=1e-6)


@needs_occt
def test_a_lone_face_is_refused_as_no_solid():
    from step2forge.samples import make_defect_fixtures as defects

    with pytest.raises(Refused) as exc:
        heal.heal_leaf(defects.lone_face())
    assert exc.value.code == "not_a_solid"


@needs_occt
@pytest.mark.parametrize("name", ["unsewn_box", "reversed_face"])
def test_healing_is_idempotent_and_its_report_deterministic(name):
    from step2forge.samples import make_defect_fixtures as defects

    build, want = defects.DEFECTS[name]
    first = heal.heal_all(build())[0]
    assert [r.to_dict() for r in first] == [r.to_dict() for r in heal.heal_all(build())[0]]
    solid, level, _ = heal.heal_leaf(build())
    assert level == want
    _again, level_again, drift = heal.heal_leaf(solid)
    assert level_again == "L0"
    assert drift == heal.ZERO_DRIFT


@needs_occt
def test_every_sample_leaf_gets_a_report():
    from step2forge.leaves import open_model

    models = sorted(MODELS.glob("*.st*p"))
    assert models
    for model in models:
        m = open_model(str(model))
        assert m.leaves, model.name
        for leaf in m.leaves:
            reports, _shapes = heal.heal_all(m.shape_tool.GetShape(leaf.label))
            level = heal.decide(reports)
            assert reports[0].level == "L0", (model.name, leaf.name)
            # Every sample leaf is valid as exported; a multi-solid leaf would
            # have no single-solid level at all.
            assert level in ("L0", None), (model.name, leaf.name, level)


@needs_occt
def test_a_leaf_holding_two_solids_is_refused_naming_the_count():
    from OCC.Core.BRep import BRep_Builder
    from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCC.Core.gp import gp_Pnt
    from OCC.Core.TopoDS import TopoDS_Compound

    compound, builder = TopoDS_Compound(), BRep_Builder()
    builder.MakeCompound(compound)
    for x in (0.0, 20.0):
        builder.Add(compound, BRepPrimAPI_MakeBox(gp_Pnt(x, 0.0, 0.0), 10.0, 10.0, 10.0).Shape())
    with pytest.raises(Refused) as exc:
        heal.heal_leaf(compound)
    assert exc.value.code == "multi_solid_leaf"
    assert exc.value.detail == "the part holds 2 solids; name one body"
