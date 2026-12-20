"""Hole access directions — ``geometry.hole_groups``.

The pure half runs in every lane; the kernel half builds real solids (and
re-extracts the committed test parts) and checks which sides each hole opens to.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest
from marks import NIST_CTC_01, needs_model, needs_occt

from step2forge import hole_access as ha
from step2forge import step_bom as sb

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "hole_access"
FIXTURE_STEP = FIXTURE_DIR / "hole_access_parts.step"
FIXTURE_JSON = FIXTURE_DIR / "hole_access_parts.json"
Z = (0.0, 0.0, 1.0)


def _group(diameter, directions, quantity, *, through=False, depth=None, axis=Z):
    """The payload entry the tests expect, with vectors derived from labels."""
    vectors = {
        "+X": [1.0, 0.0, 0.0],
        "-X": [-1.0, 0.0, 0.0],
        "+Y": [0.0, 1.0, 0.0],
        "-Y": [0.0, -1.0, 0.0],
        "+Z": [0.0, 0.0, 1.0],
        "-Z": [0.0, 0.0, -1.0],
    }
    return {
        "diameter_mm": diameter,
        "axis": list(axis),
        "directions": list(directions),
        "direction_vectors": [vectors[d] for d in directions],
        "quantity": quantity,
        "through": through,
        "depth_mm": depth,
    }


# ── pure ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "vector, label",
    [
        ((1.0, 0.0, 0.0), "+X"),
        ((-1.0, 0.0, 0.0), "-X"),
        ((0.0, 1.0, 0.0), "+Y"),
        ((0.0, -1.0, 0.0), "-Y"),
        ((0.0, 0.0, 1.0), "+Z"),
        ((0.0, 0.0, -1.0), "-Z"),
        ((0.0, 0.0, 1.0 - 5e-7), "+Z"),
        ((0.0, 0.001, 0.9999995), "+Z"),
        ((0.707107, 0.0, 0.707107), "other"),
        ((0.0, 0.01, 0.99995), "other"),
    ],
)
def test_direction_label_names_world_axes_and_calls_the_rest_other(vector, label):
    assert ha.direction_label(vector) == label


def test_a_through_hole_is_reached_from_both_ends_plus_axis_first():
    assert ha.hole_entry(6.0, Z, True, True, 20.0) == _group(6.0, ["+Z", "-Z"], 1, through=True)


def test_a_blind_hole_open_at_the_high_end_is_reached_from_plus_axis():
    assert ha.hole_entry(5.0, Z, False, True, 6.0) == _group(5.0, ["+Z"], 1, depth=6.0)


def test_a_blind_hole_open_at_the_low_end_is_reached_from_minus_axis():
    entry = ha.hole_entry(5.0, (1.0, 0.0, 0.0), True, False, 6.0)
    assert entry["directions"] == ["-X"]
    assert entry["direction_vectors"] == [[-1.0, 0.0, 0.0]]
    assert entry["through"] is False


def test_a_hole_with_no_open_end_has_no_direction_and_is_blind():
    entry = ha.hole_entry(6.0, Z, False, False, 10.0)
    assert entry["directions"] == [] and entry["direction_vectors"] == []
    assert entry["through"] is False and entry["depth_mm"] == 10.0


def test_an_oblique_axis_keeps_its_vector_beside_the_other_label():
    s = 1 / math.sqrt(2)
    entry = ha.hole_entry(5.0, (s, 0.0, s), False, True, 10.0)
    assert entry["directions"] == ["other"]
    assert entry["direction_vectors"] == [[0.707107, 0.0, 0.707107]]
    assert entry["axis"] == [0.707107, 0.0, 0.707107]


def test_lengths_round_to_a_micron_and_never_print_minus_zero():
    entry = ha.hole_entry(5.00000004, (0.0, -0.0, 1.0), False, True, 5.99999996)
    assert entry["diameter_mm"] == 5.0 and entry["depth_mm"] == 6.0
    assert str(entry["axis"]) == "[0.0, 0.0, 1.0]"


def test_identical_holes_merge_into_one_group_with_their_quantity():
    blind = ha.hole_entry(5.0, Z, False, True, 6.0)
    merged = ha.merge_groups([blind, ha.hole_entry(5.0, Z, False, True, 6.0), blind])
    assert merged == [_group(5.0, ["+Z"], 3, depth=6.0)]


def test_holes_differing_in_any_field_stay_separate_and_sort_deterministically():
    entries = [
        ha.hole_entry(6.0, Z, True, False, 8.0),  # blind from -Z
        ha.hole_entry(6.0, Z, False, True, 8.0),  # blind from +Z
        ha.hole_entry(6.0, Z, False, True, 9.0),  # deeper
        ha.hole_entry(6.0, Z, True, True, 20.0),  # through
        ha.hole_entry(5.0, Z, False, True, 8.0),  # smaller
    ]
    forward = ha.merge_groups(entries)
    assert forward == ha.merge_groups(list(reversed(entries)))
    assert [(g["diameter_mm"], g["directions"], g["depth_mm"]) for g in forward] == [
        (5.0, ["+Z"], 8.0),
        (6.0, ["+Z"], 8.0),
        (6.0, ["+Z"], 9.0),
        (6.0, ["+Z", "-Z"], None),
        (6.0, ["-Z"], 8.0),
    ]


def test_merging_does_not_mutate_its_inputs():
    entry = ha.hole_entry(5.0, Z, False, True, 6.0)
    ha.merge_groups([entry, ha.hole_entry(5.0, Z, False, True, 6.0)])
    assert entry["quantity"] == 1


def test_hole_groups_is_the_last_geometry_key():
    assert sb.GEOMETRY_KEYS[-1] == "hole_groups"


def test_an_unmeasurable_shape_nulls_hole_groups_with_a_note():
    geometry = sb.measure_geometry(object(), "mm", 5.0)
    assert geometry["hole_groups"] is None
    assert any(n.startswith("hole_groups unavailable") for n in geometry["notes"])


def test_a_failed_hole_measurement_nulls_only_itself(monkeypatch):
    def boom(shape, unit):
        raise RuntimeError("kernel said no")

    monkeypatch.setattr(sb, "_hole_groups", boom)
    monkeypatch.setattr(sb, "_hole_count", lambda shape, unit: 3)
    geometry = sb.measure_geometry(object(), "mm", 5.0)
    assert geometry["hole_groups"] is None
    assert geometry["hole_count"] == 3
    assert "hole_groups unavailable: RuntimeError: kernel said no" in geometry["notes"]


# ── kernel ──────────────────────────────────────────────────────────────


def _cyl(point, direction, radius, height):
    from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pnt

    return BRepPrimAPI_MakeCylinder(
        gp_Ax2(gp_Pnt(*point), gp_Dir(*direction)), radius, height
    ).Shape()


def _box_minus(size, *tools):
    from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox

    shape = BRepPrimAPI_MakeBox(*size).Shape()
    for tool in tools:
        shape = BRepAlgoAPI_Cut(shape, tool).Shape()
    return shape


def _fuse(a, b):
    from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Fuse

    return BRepAlgoAPI_Fuse(a, b).Shape()


def _cone(point, r_bottom, r_top, height):
    from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeCone
    from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pnt

    return BRepPrimAPI_MakeCone(gp_Ax2(gp_Pnt(*point), gp_Dir(*Z)), r_bottom, r_top, height).Shape()


def _measure_mm(shape):
    return ha.measure(shape, 0.1)


# The expected payload of each committed test part (make_hole_access_fixtures).
EXPECTED = {
    "HA-OneSide": [
        _group(5.0, ["+Z"], 3, depth=6.0),
        _group(8.0, ["+Z"], 1, depth=4.0),
    ],
    "HA-TwoSideBlind": [
        _group(6.0, ["+Z"], 2, depth=8.0),
        _group(6.0, ["-Z"], 1, depth=8.0),
    ],
    "HA-ThroughPlusBlind": [
        _group(6.0, ["+Z", "-Z"], 1, through=True),
        _group(12.0, ["+Z"], 1, depth=5.0),
    ],
}


@needs_occt
@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_each_test_part_opens_to_the_sides_it_was_drilled_from(name):
    from step2forge.samples import make_hole_access_fixtures as mk

    _, size, cuts = next(p for p in mk.PARTS if p[0] == name)
    assert _measure_mm(mk.block_with_holes(size, cuts)) == EXPECTED[name]


@needs_occt
@needs_model(FIXTURE_STEP, FIXTURE_JSON)
def test_the_committed_test_parts_extraction_is_current(tmp_path):
    """The committed JSON is the kernel's output over the committed STEP; a
    change to the extractor that moves it fails here until it is regenerated
    (``python -m step2forge.samples.make_hole_access_fixtures tests/fixtures/hole_access``)."""
    fresh_path = tmp_path / "fresh.json"
    assert (
        sb.main(
            [
                str(FIXTURE_STEP),
                "--json",
                str(fresh_path),
                "-o",
                str(tmp_path / "fresh.csv"),
                "--unit",
                "mm",
                "--quiet",
            ]
        )
        == 0
    )
    fresh = json.loads(fresh_path.read_text())
    committed = json.loads(FIXTURE_JSON.read_text())
    assert fresh["rows"] == committed["rows"]
    leaves = {r["component"]: r["geometry"]["hole_groups"] for r in fresh["rows"] if r["geometry"]}
    assert leaves == EXPECTED


@needs_occt
def test_a_drill_point_closes_the_hole_it_ends():
    half = math.radians(59.0)
    point = 4.0 / math.tan(half)
    drill = _fuse(_cyl((20, 20, 10), Z, 4.0, 11.0), _cone((20, 20, 10 - point), 0.0, 4.0, point))
    assert _measure_mm(_box_minus((40.0, 40.0, 20.0), drill)) == [
        _group(8.0, ["+Z"], 1, depth=10.0)
    ]


@needs_occt
def test_a_countersunk_through_hole_is_still_through():
    countersunk = _fuse(_cyl((20, 20, -1), Z, 3.0, 22.0), _cone((20, 20, 17), 3.0, 6.0, 3.0))
    assert _measure_mm(_box_minus((40.0, 40.0, 20.0), countersunk)) == [
        _group(6.0, ["+Z", "-Z"], 1, through=True)
    ]


@needs_occt
def test_a_side_hole_gets_its_own_axis():
    side = _cyl((-1, 20, 10), (1.0, 0.0, 0.0), 2.5, 9.0)  # blind from -X, 8 deep
    assert _measure_mm(_box_minus((40.0, 40.0, 20.0), side)) == [
        {
            **_group(5.0, ["-X"], 1, depth=8.0),
            "axis": [1.0, 0.0, 0.0],
        }
    ]


@needs_occt
def test_an_oblique_hole_is_other_with_its_vector():
    s = 1 / math.sqrt(2)
    tool = _cyl((20 - 8 * s, 20, 20 - 8 * s), (s, 0.0, s), 2.5, 20.0)
    (group,) = _measure_mm(_box_minus((40.0, 40.0, 20.0), tool))
    assert group["directions"] == ["other"]
    assert group["direction_vectors"] == [[0.707107, 0.0, 0.707107]]
    assert group["through"] is False


@needs_occt
def test_an_internal_void_has_no_direction():
    (group,) = _measure_mm(_box_minus((40.0, 40.0, 20.0), _cyl((20, 20, 5), Z, 3.0, 10.0)))
    assert group["directions"] == [] and group["through"] is False


@needs_occt
def test_a_hole_ending_in_a_cross_bore_reads_open_at_that_end():
    """The v1 limit, pinned so a change to it is deliberate: "open ends only"
    does not ask whether a tool could reach the far end, so a Ø4 hole drilled
    from +Z into a Ø6 cross bore counts as through."""
    tools = _fuse(_cyl((-1, 20, 10), (1.0, 0.0, 0.0), 3.0, 42.0), _cyl((20, 20, 10), Z, 2.0, 11.0))
    groups = _measure_mm(_box_minus((40.0, 40.0, 20.0), tools))
    assert [(g["diameter_mm"], g["directions"], g["through"]) for g in groups] == [
        (4.0, ["+Z", "-Z"], True),
        (6.0, ["+X", "-X"], True),
    ]


@needs_occt
def test_every_hole_is_listed_past_the_feature_listing_cap():
    tools = [_cyl((10 + 10 * k, 10, -1), Z, 1.0 + 0.05 * k, 7.0) for k in range(45)]
    groups = _measure_mm(_box_minus((460.0, 20.0, 5.0), *tools))
    assert len(groups) == 45
    assert all(g["directions"] == ["+Z", "-Z"] for g in groups)


@needs_occt
def test_a_part_without_holes_measures_an_empty_list():
    from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeSphere

    assert _measure_mm(_box_minus((10.0, 10.0, 10.0))) == []
    assert _measure_mm(BRepPrimAPI_MakeSphere(10.0).Shape()) == []


@needs_occt
def test_the_groups_are_the_same_whatever_unit_the_part_is_read_in():
    """Raw coordinates in inches with unit_cm=2.54 give the same mm payload."""
    from OCC.Core.BRepBuilderAPI import BRepBuilderAPI_Transform
    from OCC.Core.gp import gp_Trsf

    from step2forge.samples import make_hole_access_fixtures as mk

    _, size, cuts = mk.PARTS[1]
    mm = mk.block_with_holes(size, cuts)
    trsf = gp_Trsf()
    trsf.SetScaleFactor(1 / 25.4)
    inch = BRepBuilderAPI_Transform(mm, trsf, True).Shape()
    assert ha.measure(inch, 2.54) == ha.measure(mm, 0.1) == EXPECTED["HA-TwoSideBlind"]


@needs_occt
def test_measure_geometry_carries_the_groups_with_no_note():
    plate = _box_minus((40.0, 30.0, 5.0), _cyl((20.0, 15.0, -1.0), Z, 3.0, 7.0))
    geometry = sb.measure_geometry(plate, "mm", sb.net_volume_cm3(plate, "mm").cm3)
    assert geometry["hole_groups"] == [_group(6.0, ["+Z", "-Z"], 1, through=True)]
    assert geometry["notes"] == []


@needs_occt
@needs_model(NIST_CTC_01)
def test_nist_ctc_01_has_hole_groups_on_more_than_one_axis():
    rows, _rollup, _table = sb.extract_bom(str(NIST_CTC_01), unit="mm")
    (part,) = [r for r in rows if r.geometry]
    axes = {tuple(g["axis"]) for g in part.geometry["hole_groups"]}
    assert len(axes) > 1, part.geometry["hole_groups"]
