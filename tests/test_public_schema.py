"""The feature listing and the commands are exactly what docs/output-schema.md
describes, and a caller can extend each feature through the annotator."""

from marks import MODELS, first_leaf_detection, needs_model, needs_occt

from step2forge import contract, ops

PLATE = MODELS / "flat_blank_plate_in.step"

# docs/output-schema.md, "parts[].features[]", in the order the payload writes them.
FEATURE_KEYS = (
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
)
# docs/output-schema.md, "parts[]" of /features.
PART_KEYS = ("part", "readable", "reason", "n_faces", "heal_level", "features")


def test_the_commands_are_features_and_heal():
    assert set(ops.OPS) == {"features", "heal"}


def test_the_feature_kinds_and_refusal_codes_are_the_documented_ones():
    assert contract.FEATURE_KINDS == ("wall", "hole", "face")
    assert contract.READ_REFUSAL_CODES == (
        "part_not_found",
        "ambiguous_part",
        "multi_solid_leaf",
        "not_a_solid",
        "invalid_geometry",
    )


@needs_occt
@needs_model(PLATE)
def test_every_feature_carries_exactly_the_documented_keys():
    model, detected = first_leaf_detection(PLATE)
    payload = detected.payload(model.unit_cm)
    assert {p["kind"] for p in payload} == {"hole", "wall", "face"}
    assert all(tuple(p) == FEATURE_KEYS for p in payload)


@needs_occt
@needs_model(PLATE)
def test_a_part_entry_carries_exactly_the_documented_keys():
    from step2forge.leaves import open_model

    model = open_model(str(PLATE), "auto", None)
    assert tuple(ops.part_entry(model, model.leaves[0])) == PART_KEYS


@needs_occt
@needs_model(PLATE)
def test_annotator_can_extend_each_feature():
    model, detected = first_leaf_detection(PLATE)
    out = detected.payload(model.unit_cm, annotate=lambda kind, obj, p, n: {**p, "tag": kind})
    assert out and all(p["tag"] == p["kind"] for p in out)
