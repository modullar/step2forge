"""Feature detection.

The pure half runs on hand-built ``FaceRecord``s in every lane; the kernel half
runs on the sample models and checks the sizes they were built with.
"""

import math

import pytest
from marks import MODELS, needs_model, needs_occt

from step2forge import features as ft
from step2forge.contract import MAX_FACES_PER_PART, MAX_FEATURES_PER_PART
from step2forge.samples import hero_spec as hero

Z = (0.0, 0.0, 1.0)
AXIS = (0.0, 0.0, 1.0, 1.0, 2.0, 0.0)  # +z through (1, 2) cm


def cyl(i, r, *, concave=True, uspan=math.pi, iv=(0.0, 3.0), edges=(), axis=AXIS, tangent=()):
    return ft.FaceRecord(
        index=i,
        kind="cylinder",
        area=r * uspan * (iv[1] - iv[0]),
        edges=frozenset(edges),
        tangent=frozenset(tangent),
        axis6=axis,
        radius=r,
        concave=concave,
        interval=iv,
        uspan=uspan,
    )


def plane(i, n, c, area, edges=(), tangent=()):
    return ft.FaceRecord(
        index=i,
        kind="plane",
        area=area,
        edges=frozenset(edges),
        tangent=frozenset(tangent),
        normal=n,
        offset=c,
    )


def always(_a, _b, _d):
    return True


# ── holes ───────────────────────────────────────────────────────────────


def test_a_bore_split_in_two_halves_is_one_hole():
    faces = [cyl(0, 5.0, edges=(1, 2)), cyl(1, 5.0, edges=(2, 3))]
    holes = ft.hole_groups(faces, unit_cm=0.1)
    assert len(holes) == 1
    assert holes[0].cyl_faces == [0, 1]
    assert holes[0].through is True
    assert holes[0].expected_dv == pytest.approx(math.pi * 25.0 * 3.0)


def test_a_partial_arc_is_never_a_hole():
    """Bend radii, curved clips and fillets are arcs, never holes."""
    faces = [cyl(0, 5.0, uspan=math.pi / 2)]
    assert ft.hole_groups(faces, unit_cm=0.1) == []


def test_a_convex_cylinder_is_a_boss_not_a_hole():
    faces = [cyl(0, 5.0, concave=False, uspan=2 * math.pi)]
    assert ft.hole_groups(faces, unit_cm=0.1) == []


def test_a_floor_bounded_by_the_bore_makes_it_blind():
    faces = [
        cyl(0, 5.0, uspan=2 * math.pi, edges=(1, 2, 3)),
        plane(1, Z, 0.0, 78.5, edges=(1,)),
    ]
    (hole,) = ft.hole_groups(faces, unit_cm=0.1)
    assert hole.floor_faces == [1]
    assert hole.through is False


def test_a_drill_point_cone_makes_it_blind_and_adds_its_volume():
    cone = ft.FaceRecord(
        index=1,
        kind="cone",
        area=1.0,
        edges=frozenset({2}),
        axis6=AXIS,
        cone_radii=(5.0, 0.0),
        cone_length=3.0,
    )
    (hole,) = ft.hole_groups([cyl(0, 5.0, uspan=2 * math.pi, edges=(1, 2)), cone], unit_cm=0.1)
    assert hole.cone_faces == [1]
    assert hole.through is False
    assert hole.expected_dv == pytest.approx(math.pi * 25 * 3 + math.pi / 3 * 3 * 25)


def test_hole_ids_do_not_depend_on_face_order_or_unit():
    mm = [
        cyl(0, 6.35, uspan=2 * math.pi),
        cyl(1, 2.0, uspan=2 * math.pi, axis=(*Z, 5.0, 0, 0)),
    ]
    swapped = [
        cyl(0, 2.0, uspan=2 * math.pi, axis=(*Z, 5.0, 0, 0)),
        cyl(1, 6.35, uspan=2 * math.pi),
    ]
    inch = [
        cyl(0, 0.25, uspan=2 * math.pi),
        cyl(1, 2.0 / 25.4, uspan=2 * math.pi, axis=(*Z, 5.0, 0, 0)),
    ]
    ids = lambda faces, u: sorted(h.id for h in ft.hole_groups(faces, u))  # noqa: E731 - local one-liner helper
    assert ids(mm, 0.1) == ids(swapped, 0.1) == ids(inch, 2.54)


def test_removing_one_hole_keeps_the_other_holes_id():
    a = cyl(0, 6.35, uspan=2 * math.pi)
    b = cyl(1, 2.0, uspan=2 * math.pi, axis=(*Z, 5.0, 0, 0))
    b_alone = cyl(0, 2.0, uspan=2 * math.pi, axis=(*Z, 5.0, 0, 0))
    both = {h.radius: h.id for h in ft.hole_groups([a, b], 0.1)}
    (after,) = ft.hole_groups([b_alone], 0.1)
    assert after.id == both[2.0]


def test_a_plain_hole_is_one_cylinder_and_a_shaped_one_is_not():
    """A floor, a cone or a fillet tangent to the bore makes the hole more than
    its cylinder faces, and the hole says so through ``plain``."""
    (plain,) = ft.hole_groups([cyl(0, 5.0, uspan=2 * math.pi, edges=(1, 2))], unit_cm=0.1)
    assert plain.plain is True

    floored = [
        cyl(0, 5.0, uspan=2 * math.pi, edges=(1, 2, 3)),
        plane(1, Z, 0.0, 78.5, edges=(1,)),
    ]
    filleted = [
        cyl(0, 5.0, uspan=2 * math.pi, edges=(1, 2), tangent=(1,)),
        plane(1, Z, 0.0, 1.0),
    ]
    for faces in (floored, filleted):
        (hole,) = ft.hole_groups(faces, unit_cm=0.1)
        assert hole.plain is False


def test_a_bores_mean_length_is_its_wall_area_over_its_circumference():
    """A bore leaving through a slanted face spans more along its axis than it
    holds: its area gives the length its volume actually has."""
    slanted = cyl(0, 5.0, uspan=2 * math.pi, iv=(0.0, 13.0), edges=(1, 2))
    slanted = ft.FaceRecord(**{**slanted.__dict__, "area": 2 * math.pi * 5.0 * 8.0})
    (hole,) = ft.hole_groups([slanted], unit_cm=0.1)
    assert hole.length == pytest.approx(13.0)
    assert hole.mean_length == pytest.approx(8.0)


def test_two_halves_of_one_bore_are_tangent_to_each_other_and_still_plain():
    faces = [
        cyl(0, 5.0, edges=(1, 2), tangent=(1,)),
        cyl(1, 5.0, edges=(2, 3), tangent=(0,)),
    ]
    (hole,) = ft.hole_groups(faces, unit_cm=0.1)
    assert hole.plain is True


# ── faces ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("normal", "u", "v"),
    [
        ((0.0, 0.0, 1.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)),  # top
        ((0.0, 0.0, -1.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)),  # bottom: same axes
        ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)),
        ((-1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)),
        ((0.0, -1.0, 0.0), (1.0, 0.0, 0.0), (0.0, 0.0, 1.0)),
    ],
)
def test_a_faces_frame_follows_the_world_axes_on_either_side(normal, u, v):
    """ "Left" is -X and "bottom" -Y on the top face and the bottom one alike."""
    got_u, got_v = ft.face_frame(normal)
    assert got_u == pytest.approx(u)
    assert got_v == pytest.approx(v)


def test_kernel_noise_in_a_normal_does_not_turn_the_frame():
    """(6e-17, 0, 1) is a +Z face read from a rotated placement: X must still
    win the tie with Y, or u and v (and the extents, and the id) swap."""
    clean = ft.face_frame((0.0, 0.0, 1.0))
    for noisy in ((6.1e-17, 0.0, 1.0), (0.0, 6.1e-17, 1.0), (-3e-16, 2e-16, -1.0)):
        u, v = ft.face_frame(noisy)
        assert u == pytest.approx(clean[0], abs=1e-12)
        assert v == pytest.approx(clean[1], abs=1e-12)


def test_a_slanted_faces_frame_lies_in_the_face_and_is_orthonormal():
    n = ft._unit((0.0, 1.0, 1.0))
    u, v = ft.face_frame(n)
    dot = lambda a, b: sum(x * y for x, y in zip(a, b, strict=True))  # noqa: E731 - local one-liner helper
    assert dot(u, n) == pytest.approx(0.0, abs=1e-12)
    assert dot(v, n) == pytest.approx(0.0, abs=1e-12)
    assert dot(u, v) == pytest.approx(0.0, abs=1e-12)
    assert (dot(u, u), dot(v, v)) == pytest.approx((1.0, 1.0))
    assert u == pytest.approx((1.0, 0.0, 0.0))
    assert v[1] > 0  # the next world axis's way


def _top(index=0, *, area=6000.0, offset=3.0):
    return plane(index, Z, offset, area)


def _rect(x0, y0, x1, y1, z):
    return [(x0, y0, z), (x1, y0, z), (x1, y1, z), (x0, y1, z)]


def test_a_planar_face_is_measured_in_its_frame_from_its_min_corner():
    face = ft.plane_face(_top(), _rect(10.0, 20.0, 110.0, 80.0, 3.0), unit_cm=0.1)
    assert face.origin == pytest.approx((10.0, 20.0, 3.0))
    assert (face.u_extent, face.v_extent) == pytest.approx((100.0, 60.0))
    assert face.point(20.0, 15.0) == pytest.approx((30.0, 35.0, 3.0))
    payload = ft.face_payload(face, unit_cm=0.1, n_faces=6)
    assert payload["kind"] == "face"
    assert payload["origin_mm"] == pytest.approx([10.0, 20.0, 3.0])
    assert (payload["u_extent_mm"], payload["v_extent_mm"]) == pytest.approx((100.0, 60.0))
    assert payload["normal"] == [0.0, 0.0, 1.0]
    assert payload["diameter_mm"] is None and payload["thickness_mm"] is None


def test_face_ids_are_geometry_and_the_same_in_any_unit():
    mm = ft.plane_face(_top(offset=3.175), _rect(0.0, 0.0, 101.6, 76.2, 3.175), unit_cm=0.1)
    inch = ft.plane_face(plane(5, Z, 0.125, 12.0), _rect(0.0, 0.0, 4.0, 3.0, 0.125), unit_cm=2.54)
    assert mm.id == inch.id
    assert mm.id.startswith("face-")
    other = ft.plane_face(_top(offset=0.0), _rect(0.0, 0.0, 101.6, 76.2, 0.0), unit_cm=0.1)
    assert other.id != mm.id


def test_a_curved_face_is_listed_without_a_frame():
    curved = ft.curved_face(cyl(0, 5.0, concave=False, uspan=2 * math.pi), unit_cm=0.1)
    payload = ft.face_payload(curved, unit_cm=0.1, n_faces=6)
    assert payload["surface"] == "cylinder"
    assert payload["normal"] is None and payload["u_extent_mm"] is None


def test_every_face_is_kept_and_the_listing_shows_the_largest():
    """Every flat face is detected and found by id; the listing
    shows the largest ``MAX_FACES_PER_PART``."""
    planes = [plane(i, Z, float(i), area=100.0 + i) for i in range(MAX_FACES_PER_PART + 3)]
    curved = [cyl(len(planes), 5.0, concave=False, uspan=2 * math.pi)]
    faces = ft.face_candidates(
        [*planes, *curved], 0.1, lambda i: _rect(0.0, 0.0, 1.0, 1.0, float(i))
    )
    assert len(faces) == len(planes) + 1
    assert faces[0].index == len(planes) - 1  # the largest first
    smallest = next(f for f in faces if f.index == 0)
    # ... on top of the holes and walls, which keep their own cap.
    holes = [cyl(i, 1.0 + i, uspan=2 * math.pi) for i in range(MAX_FEATURES_PER_PART)]
    detected = ft.Detected(n_faces=60, holes=ft.hole_groups(holes, 0.1), walls=[], faces=faces)
    payload = detected.payload(0.1)
    kinds = [f["kind"] for f in payload]
    assert (kinds.count("hole"), kinds.count("face")) == (
        MAX_FEATURES_PER_PART,
        MAX_FACES_PER_PART,
    )
    assert [f["id"] for f in payload] == sorted(f["id"] for f in payload)
    assert smallest.id not in {f["id"] for f in payload}
    assert detected.by_id(smallest.id) is smallest


# ── walls ───────────────────────────────────────────────────────────────


def test_coaxial_bore_and_outside_make_a_tube_wall_moving_the_bore():
    faces = [
        cyl(0, 9.2, uspan=2 * math.pi),
        cyl(1, 10.1, concave=False, uspan=2 * math.pi),
    ]
    (wall,) = ft.wall_candidates(faces, 0.1, max_extent=100.0, material_between=always)
    assert wall.surface == "cylinder"
    assert wall.thickness == pytest.approx(0.9)
    assert wall.default_side == "inner"
    assert wall.sides == {"inner": [0], "outer": [1]}


def test_coaxial_cylinders_that_never_face_each_other_are_no_wall():
    faces = [cyl(0, 9.2, iv=(0, 1)), cyl(1, 10.1, concave=False, iv=(5, 6))]
    assert ft.wall_candidates(faces, 0.1, 100.0, always) == []


def test_anti_parallel_planes_with_material_between_are_a_wall():
    faces = [plane(0, Z, 3.0, 100.0), plane(1, (0.0, 0.0, -1.0), 0.0, 120.0)]
    (wall,) = ft.wall_candidates(faces, 0.1, 100.0, always)
    assert wall.surface == "plane"
    assert wall.thickness == pytest.approx(3.0)
    # The smaller side moves; the larger, usually the datum, stays.
    assert wall.default_side == "pos"
    assert wall.side_areas["pos"] == pytest.approx(100.0)


def test_planes_without_material_between_or_too_far_apart_are_no_wall():
    faces = [plane(0, Z, 3.0, 100.0), plane(1, (0.0, 0.0, -1.0), 0.0, 120.0)]
    assert ft.wall_candidates(faces, 0.1, 100.0, lambda *_: False) == []
    # 3.0 apart on an 18-unit part is 17%: a block, not a wall.
    assert ft.wall_candidates(faces, 0.1, 18.0, always) == []


def test_a_plate_up_to_the_depth_limit_is_a_wall_though_not_a_thin_walled_part():
    """A plate 20 mm thick on a 180 mm part is 11%: past the BOM's thin-wall
    flag (10%) but inside the wall depth limit (15%), so it is a wall."""
    faces = [plane(0, Z, 20.0, 100.0), plane(1, (0.0, 0.0, -1.0), 0.0, 120.0)]
    (wall,) = ft.wall_candidates(faces, 0.1, 180.0, always)
    assert wall.thickness == pytest.approx(20.0)
    # Past the limit by a hair, it is a block again.
    assert ft.wall_candidates(faces, 0.1, 20.0 / ft.MAX_WALL_DEPTH_FRACTION * 0.99, always) == []


def test_a_wider_pair_on_the_same_face_does_not_shadow_its_wall():
    """A stepped part: the top faces the 5-thick floor and, past the step,
    the 12-thick bottom. The thin pair is the wall its chain already had."""
    top = plane(0, Z, 12.0, 50.0)
    floor = plane(1, (0.0, 0.0, -1.0), -7.0, 500.0)
    bottom = plane(2, (0.0, 0.0, -1.0), 0.0, 500.0)
    walls = ft.wall_candidates([top, floor, bottom], 0.1, 100.0, always)
    assert [w.thickness for w in walls] == [pytest.approx(5.0)]


def test_a_wall_moves_its_whole_tangent_chain():
    """A bent sheet: flange, bend radius and flange are one skin."""
    faces = [
        plane(0, Z, 2.0, 100.0, tangent=(1,)),
        cyl(1, 4.0, uspan=math.pi / 2, tangent=(0, 2)),
        plane(2, (1.0, 0.0, 0.0), 9.0, 80.0, tangent=(1,)),
        plane(3, (0.0, 0.0, -1.0), 0.0, 100.0),
    ]
    assert ft.tangent_chain([0], faces) == [0, 1, 2]
    walls = ft.wall_candidates(faces, 0.1, 100.0, always)
    z_wall = next(w for w in walls if w.surface == "plane")
    assert z_wall.sides["pos"] == [0, 1, 2]
    assert z_wall.side_areas["pos"] == pytest.approx(faces[0].area + faces[1].area + 80.0)


def test_one_chain_is_reported_once_planes_first():
    faces = [
        plane(0, Z, 2.0, 100.0, tangent=(1,)),
        cyl(1, 4.0, uspan=math.pi / 2, tangent=(0,)),
        plane(2, (0.0, 0.0, -1.0), 0.0, 100.0, tangent=(3,)),
        cyl(3, 6.0, concave=False, uspan=math.pi / 2, tangent=(2,)),
    ]
    walls = ft.wall_candidates(faces, 0.1, 100.0, always)
    assert [w.surface for w in walls] == ["plane"]


# ── payload ─────────────────────────────────────────────────────────────


# Every payload carries these keys, in this order, whatever its kind.
FEATURE_FIELDS = [
    "id",
    "kind",
    "diameter_mm",
    "depth_mm",
    "through",
    "thickness_mm",
    "surface",
    "sides",
    "default_side",
    "area_mm2",
    "normal",
    "origin_mm",
    "u_axis",
    "v_axis",
    "u_extent_mm",
    "v_extent_mm",
]


def _tube():
    return ft.wall_candidates(
        [
            cyl(0, 9.2, uspan=2 * math.pi),
            cyl(1, 10.1, concave=False, uspan=2 * math.pi),
        ],
        0.1,
        100.0,
        always,
    )[0]


def test_payload_is_in_millimetres_and_carries_every_contract_field():
    wall = ft.wall_payload(_tube(), unit_cm=2.54, n_faces=4)  # an inch part
    assert list(wall) == FEATURE_FIELDS
    assert wall["thickness_mm"] == pytest.approx(0.9 * 25.4)
    (hole,) = ft.hole_groups([cyl(0, 0.25, uspan=2 * math.pi)], 2.54)
    payload = ft.hole_payload(hole, 2.54, n_faces=10)
    assert list(payload) == FEATURE_FIELDS
    assert payload["diameter_mm"] == pytest.approx(12.7)
    assert payload["depth_mm"] == pytest.approx(3.0 * 25.4)


def test_features_are_sorted_by_id_and_capped():
    faces = [
        cyl(i, 1.0, uspan=2 * math.pi, axis=(*Z, float(i), 0.0, 0.0))
        for i in range(MAX_FEATURES_PER_PART + 5)
    ]
    detected = ft.detect_from_records(faces, 0.1, 1000.0, always)
    payload = detected.payload(0.1)
    assert len(payload) == MAX_FEATURES_PER_PART
    assert [f["id"] for f in payload] == sorted(f["id"] for f in payload)


# ── kernel lane ─────────────────────────────────────────────────────────


def _features(model: str, part: str) -> list[dict]:
    from step2forge import heal
    from step2forge.leaves import find_leaf, open_model

    m = open_model(str(MODELS / model))
    leaf = find_leaf(m.leaves, part)
    solid, _level, _drift = heal.heal_leaf(m.shape_tool.GetShape(leaf.label))
    return ft.detect(solid, m.unit_cm)[1].payload(m.unit_cm)


def _only(items, **match):
    def same(a, b):
        return a == pytest.approx(b, abs=1e-6) if isinstance(b, float) else a == b

    found = [f for f in items if all(same(f[k], v) for k, v in match.items())]
    assert len(found) == 1, (match, items)
    return found[0]


@needs_occt
@needs_model(MODELS / "flat_blank_plate_in.step")
def test_the_inch_plate_has_its_half_inch_hole_and_eighth_inch_wall():
    feats = _features("flat_blank_plate_in.step", "flat_blank_plate_in")
    hole = _only(feats, kind="hole")
    assert hole["diameter_mm"] == pytest.approx(12.7, abs=1e-6)
    assert hole["depth_mm"] == pytest.approx(3.175, abs=1e-6)
    assert hole["through"] is True
    wall = _only(feats, kind="wall")
    assert wall["surface"] == "plane"
    assert wall["thickness_mm"] == pytest.approx(3.175, abs=1e-6)


@needs_occt
@needs_model(MODELS / "bend_l_bracket_mm.step", MODELS / "bend_u_channel_mm.step")
def test_bent_sheet_walls_are_their_gauge_and_move_the_whole_sheet():
    l_wall = _only(_features("bend_l_bracket_mm.step", "bend_l_bracket_mm"), kind="wall")
    u_wall = _only(_features("bend_u_channel_mm.step", "bend_u_channel_mm"), kind="wall")
    assert l_wall["thickness_mm"] == pytest.approx(2.0, abs=1e-6)
    assert u_wall["thickness_mm"] == pytest.approx(1.5, abs=1e-6)
    assert l_wall["surface"] == u_wall["surface"] == "plane"


@needs_occt
@needs_model(MODELS / "hero_assembly_mm.step")
def test_the_collars_ring_is_a_cylinder_wall_measured_from_its_bore():
    """The collar is a ring 28 mm outside, 16 mm bore, 8 wide (``hero_spec``): a
    wall of (28 - 16) / 2 = 6 mm whose default side is the bore, and a through
    hole as wide as the bore."""
    feats = _features("hero_assembly_mm.step", "Collar")
    wall = _only(feats, kind="wall")
    assert wall["surface"] == "cylinder"
    assert wall["thickness_mm"] == pytest.approx((hero.COLLAR_OD - hero.COLLAR_ID) / 2, abs=1e-6)
    assert wall["sides"] == ["inner", "outer"]
    assert wall["default_side"] == "inner"
    # The bore's wall: pi * 16 * 8 mm2.
    assert wall["area_mm2"] == pytest.approx(math.pi * hero.COLLAR_ID * hero.COLLAR_WIDTH, abs=1e-6)
    hole = _only(feats, kind="hole")
    assert hole["diameter_mm"] == pytest.approx(hero.COLLAR_ID, abs=1e-6)
    assert hole["depth_mm"] == pytest.approx(hero.COLLAR_WIDTH, abs=1e-6)
    assert hole["through"] is True


@needs_occt
@needs_model(MODELS / "hero_assembly_mm.step")
def test_the_base_plate_lists_its_five_holes_and_its_ten_millimetre_wall():
    """Four corner holes (8 mm along Z, through the 10 mm plate) and a cross hole
    (6 mm along Y, through the full 80 mm), as ``hero_spec`` drills them."""
    feats = _features("hero_assembly_mm.step", "Base Plate")
    holes = [f for f in feats if f["kind"] == "hole"]
    assert sorted((h["diameter_mm"], h["depth_mm"], h["through"]) for h in holes) == sorted(
        [
            (hero.PLATE_CROSS_HOLE_D, hero.PLATE_SIZE[1], True),
            *[(hero.PLATE_CORNER_HOLE_D, hero.PLATE_SIZE[2], True)] * len(hero.PLATE_CORNER_HOLES),
        ]
    )
    wall = _only(feats, kind="wall")
    assert wall["surface"] == "plane"
    assert wall["thickness_mm"] == pytest.approx(hero.PLATE_SIZE[2], abs=1e-6)
    # The top is the 120 x 80 face less its four corner holes.
    corner = math.pi * (hero.PLATE_CORNER_HOLE_D / 2) ** 2
    top = hero.PLATE_SIZE[0] * hero.PLATE_SIZE[1] - len(hero.PLATE_CORNER_HOLES) * corner
    assert wall["area_mm2"] == pytest.approx(top, rel=1e-9)
    assert [f["kind"] for f in feats].count("face") == 6


@needs_occt
@needs_model(MODELS / "hero_assembly_mm.step")
def test_a_part_with_no_hole_or_pair_of_faces_lists_only_its_faces():
    """The shaft is a plain cylinder: two flat ends and one outer wall."""
    feats = _features("hero_assembly_mm.step", "Shaft")
    assert sorted(f["kind"] for f in feats) == ["face", "face", "face"]
    assert sorted(f["surface"] for f in feats) == ["cylinder", "plane", "plane"]


@needs_occt
@needs_model(MODELS / "nist_ctc_01_asme1_rd.stp")
def test_the_annotator_sees_the_object_and_face_count_of_every_feature():
    """What an annotator is given: the feature object (its ``plain`` flag, its
    ``surface``) and the part's face count (NIST CTC 01 has 139 faces)."""
    from step2forge import heal
    from step2forge.leaves import open_model

    m = open_model(str(MODELS / "nist_ctc_01_asme1_rd.stp"))
    solid, _level, _drift = heal.heal_leaf(m.shape_tool.GetShape(m.leaves[0].label))
    _faces, detected = ft.detect(solid, m.unit_cm)
    seen = []

    def annotate(kind, obj, payload, n_faces):
        seen.append((kind, obj, payload["id"], n_faces))
        return {**payload, "seen": True}

    plain = detected.payload(m.unit_cm)
    out = detected.payload(m.unit_cm, annotate=annotate)
    assert [{k: v for k, v in f.items() if k != "seen"} for f in out] == plain
    assert all(f["seen"] for f in out)
    assert len(seen) == len(plain)
    assert {n for *_, n in seen} == {139}
    classes = {"hole": ft.Hole, "wall": ft.Wall, "face": ft.Face}
    for kind, obj, fid, _n in seen:
        assert isinstance(obj, classes[kind])
        assert obj.id == fid
        assert obj is detected.by_id(fid)
    assert {isinstance(o.plain, bool) for k, o, *_ in seen if k == "hole"} == {True}
    assert {o.surface for k, o, *_ in seen if k == "face"} <= {"plane", "cylinder"}


# ── grouping and pairing precision ──────────────────────────────────────


def test_two_half_arcs_at_different_heights_are_not_a_hole():
    """A U-channel's two rounded ends, or a bore broken by a cross slot on
    alternate sides: 180° + 180° along the axis, never 360° at one height."""
    faces = [
        cyl(0, 5.0, uspan=math.pi, iv=(0.0, 1.0)),
        cyl(1, 5.0, uspan=math.pi, iv=(2.0, 3.0)),
    ]
    assert ft.hole_groups(faces, unit_cm=0.1) == []


def test_a_bore_split_lengthwise_is_a_hole_where_the_halves_overlap():
    faces = [
        cyl(0, 5.0, uspan=math.pi, iv=(0.0, 2.0)),
        cyl(1, 5.0, uspan=math.pi, iv=(1.0, 3.0)),
    ]
    (hole,) = ft.hole_groups(faces, unit_cm=0.1)
    assert hole.cyl_faces == [0, 1]


def test_covers_full_turn_needs_the_whole_turn_at_one_axial_position():
    assert ft.covers_full_turn([((0.0, 3.0), 2 * math.pi)])
    assert ft.covers_full_turn([((0.0, 3.0), math.pi), ((0.0, 3.0), math.pi)])
    assert not ft.covers_full_turn([((0.0, 1.0), math.pi), ((1.5, 3.0), math.pi)])
    assert not ft.covers_full_turn([((0.0, 3.0), 1.9 * math.pi)])
    assert not ft.covers_full_turn([])


def test_a_bore_pairs_with_the_nearest_outer_cylinder_not_a_flange():
    """A flanged tube: the bore's wall is the tube, not the bore-to-flange
    distance, which would overstate the thickness and so the 10% delta."""
    faces = [
        cyl(0, 9.2, uspan=2 * math.pi),  # bore
        cyl(1, 10.1, concave=False, uspan=2 * math.pi),  # tube outside
        cyl(2, 100.0, concave=False, uspan=2 * math.pi),  # flange rim
    ]
    walls = [w for w in ft.wall_candidates(faces, 0.1, 1000.0, always) if w.surface == "cylinder"]
    assert [round(w.thickness, 6) for w in walls] == [0.9]
    assert walls[0].sides == {"inner": [0], "outer": [1]}


# ── volume precision ────────────────────────────────────────────────────


def test_a_cone_split_into_two_half_faces_counts_one_frustum():
    """OCCT often splits a countersink into two half cones; each face covers
    only its own angular share of the frustum."""
    halves = [
        ft.FaceRecord(
            index=i,
            kind="cone",
            area=1.0,
            edges=frozenset({2}),
            axis6=AXIS,
            cone_radii=(5.0, 0.0),
            cone_length=3.0,
            uspan=math.pi,
        )
        for i in (1, 2)
    ]
    (hole,) = ft.hole_groups([cyl(0, 5.0, uspan=2 * math.pi, edges=(1, 2)), *halves], 0.1)
    assert hole.cone_faces == [1, 2]
    assert hole.expected_dv == pytest.approx(math.pi * 25 * 3 + math.pi / 3 * 3 * 25)
