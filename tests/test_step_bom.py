"""Tests for step_bom.

Two layers:

  * Logic tests — unit conversion, density lookup, mass math, output shape, and
    the full assembly walk (quantities + rollup + volume/mass rollup + flags)
    using *mocked* XCAF tools. These run with NO OCCT installed (see conftest).

  * Integration test — builds a real STEP file via samples.make_sample_step and runs the
    real extractor end-to-end. Skipped unless pythonocc-core is importable.

Run:  pytest -v
"""

import csv
import gc
import os
import subprocess
import sys
from importlib.resources import files

import pytest
from marks import MODELS, needs_model, needs_occt

from step2forge import step_bom as sb
from step2forge.samples import make_generated_fixtures

DENSITY_FILE = str(files("step2forge") / "data" / "materials_density.csv")


# --------------------------------------------------------------------------- #
# Pure helpers
# --------------------------------------------------------------------------- #
def test_columns_exact_order_and_count():
    assert sb.COLUMNS == [
        "Level",
        "Component",
        "Parent",
        "Quantity",
        "Net volume (cm3)",
        "Material (from CAD)",
        "Net mass (kg)",
        "Make/Buy",
        "Material grade",
        "Buy-part price",
        "Wear-part flag",
        "Replacement interval",
        "Notes",
    ]
    assert len(sb.COLUMNS) == 13


@pytest.mark.parametrize(
    "raw,unit,expected",
    [
        (1000.0, "mm", 1.0),  # 1000 mm3 == 1 cm3
        (1.0, "cm", 1.0),
        (1.0, "m", 1.0e6),  # 1 m3 == 1e6 cm3
        (1.0, "in", 2.54**3),
        (1.0, "ft", 30.48**3),
    ],
)
def test_volume_to_cm3(raw, unit, expected):
    assert sb.volume_to_cm3(raw, unit) == pytest.approx(expected)


def test_density_table_loads_and_skips_comments():
    tbl = sb.load_density_table(DENSITY_FILE)
    assert tbl["s235"] == 7850.0
    assert tbl["ss304"] == 8000.0
    assert tbl["almg3"] == 2670.0
    # comment lines must not become entries
    assert all(not k.startswith("#") for k in tbl)


def test_resolve_density_case_insensitive_and_unknown():
    tbl = sb.load_density_table(DENSITY_FILE)
    assert sb.resolve_density("S235", tbl) == 7850.0
    assert sb.resolve_density("  alMg3 ", tbl) == 2670.0
    assert sb.resolve_density("Unobtanium", tbl) is None
    assert sb.resolve_density(None, tbl) is None


def test_resolve_density_missing_file_returns_empty():
    assert sb.load_density_table("/no/such/file.csv") == {}


def test_bomrow_record_blanks_downstream_columns():
    row = sb.BomRow(
        level=1,
        component="Bolt",
        parent="Bracket",
        quantity=4,
        net_volume_cm3=1.23456789,
        material="S235",
        net_mass_kg=0.00969,
        notes=["a", "b"],
    )
    rec = row.to_record()
    assert len(rec) == 13
    assert rec[0:4] == [1, "Bolt", "Bracket", 4]
    assert rec[4] == round(1.23456789, 6)
    assert rec[5] == "S235"
    assert rec[7:12] == ["", "", "", "", ""]  # downstream columns 8-12
    assert rec[12] == "a; b"  # Notes


# --------------------------------------------------------------------------- #
# Mocked-XCAF assembly walk
# --------------------------------------------------------------------------- #
class FakeLabel:
    def __init__(
        self,
        entry,
        name,
        is_assembly=False,
        components=None,
        volume_cm3=None,
        surface_only=False,
        material=None,
        shape_class=None,
        solids=None,
        n_duplicates=0,
    ):
        self.entry = entry
        self.name = name
        self.is_assembly = is_assembly
        self.components = components or []  # list[FakeOccurrence]
        self.volume_cm3 = volume_cm3
        self.surface_only = surface_only
        self.material = material
        # What the shape IS (see step_bom._free_shape_class) and the
        # identity tokens of the solids it holds (see step_bom._solids_of) —
        # two labels sharing a token are the same located body.
        if shape_class is None:
            shape_class = (
                "solid" if volume_cm3 is not None else "surface" if surface_only else "empty"
            )
        self.shape_class = shape_class
        self.solids = (
            list(solids) if solids is not None else ([entry] if volume_cm3 is not None else [])
        )
        self.n_duplicates = n_duplicates


class FakeOccurrence:
    """An instance (reference) pointing at a prototype FakeLabel."""

    def __init__(self, referred):
        self.referred = referred


class FakeSeq:
    def __init__(self):
        self._items = []

    def Length(self):
        return len(self._items)

    def Value(self, i):  # XCAF sequences are 1-indexed
        return self._items[i - 1]


class FakeShapeTool:
    def __init__(self, frees):
        self._frees = frees

    def GetFreeShapes(self, seq):
        seq._items = list(self._frees)

    def IsAssembly(self, label):
        return label.is_assembly

    def GetComponents(self, label, seq):
        seq._items = list(label.components)

    def GetShape(self, label):
        return label


@pytest.fixture
def widget_tree():
    """Mirror make_sample_step's Widget; add materials so mass paths are tested.

    Widget
     +-- Bracket (x2)
     |     +-- Plate (x1)   10 cm3, S235  -> mass
     |     +-- Bolt  (x4)    1 cm3, SS304 -> mass
     +-- Cover  (x1)         5 cm3, no material
     +-- Gasket_Skin (x1)   surface only  -> no volume
    """
    plate = FakeLabel("0:1", "Plate", volume_cm3=10.0, material="S235")
    bolt = FakeLabel("0:2", "Bolt", volume_cm3=1.0, material="SS304")
    cover = FakeLabel("0:3", "Cover", volume_cm3=5.0, material=None)
    skin = FakeLabel("0:4", "Gasket_Skin", volume_cm3=None, surface_only=True)
    bracket = FakeLabel(
        "0:5",
        "Bracket",
        is_assembly=True,
        components=[FakeOccurrence(plate)] + [FakeOccurrence(bolt) for _ in range(4)],
    )
    widget = FakeLabel(
        "0:6",
        "Widget",
        is_assembly=True,
        components=[
            FakeOccurrence(bracket),
            FakeOccurrence(bracket),
            FakeOccurrence(cover),
            FakeOccurrence(skin),
        ],
    )
    return widget


@pytest.fixture
def walked(widget_tree, monkeypatch):
    # Replace the OCC-touching module functions with fakes that read FakeLabel.
    monkeypatch.setattr(sb, "TDF_LabelSequence", FakeSeq)
    monkeypatch.setattr(sb, "get_label_name", lambda lbl: lbl.name)
    monkeypatch.setattr(sb, "_label_entry", lambda lbl: lbl.entry)
    monkeypatch.setattr(sb, "resolve_referred", lambda st, occ: occ.referred)
    monkeypatch.setattr(sb, "read_material", lambda st, mt, d, o: d.material)
    monkeypatch.setattr(
        sb,
        "net_volume_cm3",
        lambda shape, unit, seen=None: sb.VolumeResult(
            shape.volume_cm3,
            1 if shape.volume_cm3 is not None else 0,
            shape.surface_only,
        ),
    )
    table = sb.load_density_table(DENSITY_FILE)
    walker = sb.walk_assembly(FakeShapeTool([widget_tree]), None, table, "mm")
    return walker


def _row(rows, component, parent):
    for r in rows:
        if r.component == component and r.parent == parent:
            return r
    raise AssertionError(f"row not found: {component} under {parent}")


def test_per_parent_quantities(walked):
    assert _row(walked.rows, "Bolt", "Bracket").quantity == 4
    assert _row(walked.rows, "Plate", "Bracket").quantity == 1
    assert _row(walked.rows, "Bracket", "Widget").quantity == 2
    assert _row(walked.rows, "Cover", "Widget").quantity == 1


def test_total_rollup_quantities(walked):
    q = {name: info["qty"] for name, info in walked.rollup.items()}
    assert q["Widget"] == 1
    assert q["Bracket"] == 2
    assert q["Plate"] == 2  # 1 per bracket x 2 brackets
    assert q["Bolt"] == 8  # 4 per bracket x 2 brackets
    assert q["Cover"] == 1
    assert q["Gasket_Skin"] == 1


def test_leaf_volume_and_mass(walked):
    bolt = _row(walked.rows, "Bolt", "Bracket")
    assert bolt.net_volume_cm3 == pytest.approx(1.0)
    # 1 cm3 SS304 (8000 kg/m3) -> 1e-6 m3 * 8000 = 0.008 kg
    assert bolt.net_mass_kg == pytest.approx(0.008)

    plate = _row(walked.rows, "Plate", "Bracket")
    assert plate.net_mass_kg == pytest.approx(10.0 / 1e6 * 7850.0)


def test_assembly_volume_and_mass_rollup(walked):
    bracket = _row(walked.rows, "Bracket", "Widget")
    # unit volume = plate(10) + 4*bolt(1) = 14
    assert bracket.net_volume_cm3 == pytest.approx(14.0)
    # unit mass = plate + 4*bolt
    expected_mass = 10.0 / 1e6 * 7850.0 + 4 * (1.0 / 1e6 * 8000.0)
    assert bracket.net_mass_kg == pytest.approx(expected_mass)


def test_flags_for_missing_material_and_nonsolid(walked):
    cover = _row(walked.rows, "Cover", "Widget")
    assert cover.material in (None, "")
    assert "no material in CAD" in "; ".join(cover.notes)
    assert cover.net_mass_kg is None

    skin = _row(walked.rows, "Gasket_Skin", "Widget")
    assert skin.net_volume_cm3 is None
    assert "non-solid" in "; ".join(skin.notes)


def test_incomplete_rollup_flagged(walked):
    # Widget contains the volumeless Gasket_Skin, so its rolled volume/mass
    # cannot be completed and must be flagged (not silently wrong).
    widget = _row(walked.rows, "Widget", "")
    assert widget.net_volume_cm3 is None
    notes = "; ".join(widget.notes)
    assert "rolled volume incomplete" in notes
    assert "rolled mass incomplete" in notes


# --------------------------------------------------------------------------- #
# One product, one part — the collapse on fakes
# --------------------------------------------------------------------------- #
def _assert_note_is_self_consistent(note: str) -> None:
    """The reference note either names exactly as many shapes as it counts, or
    names none and describes them by class.

    The count comes from the kernel and the names from the text scan, so the
    two can disagree — and this sentence is shown verbatim to whoever reads
    the BOM, where "1 non-solid shape ... (surface 'Fill.5', wireframe
    'wire')" must add up. Counting quotes is crude
    and would miscount a name containing an apostrophe; no fixture has one,
    and the alternative is parsing prose.
    """
    count = int(note.split(": ", 1)[1].split(" ", 1)[0])
    named = note.count("'") // 2
    assert count >= 1, note
    assert named in (0, count), note


def _fake_net_volume(shape, unit, seen=None):
    """The real cross-leaf accounting, over the fakes' identity tokens.

    Runs ``unique_solids`` and honours ``seen`` exactly as the kernel version
    does, rather than handing back ``shape.volume_cm3`` whatever was asked —
    a stub that ignored ``seen`` could not tell the double count from the fix.
    ``volume_cm3`` on a FakeLabel is the RAW sum over its tokens (what OCCT
    would measure), so the counted volume is that sum times the share of tokens
    this leaf is actually allowed to count; tokens are equal by construction in
    the fixtures, which is what makes the share exact.
    """
    tokens = list(shape.solids)
    new, n_duplicates = sb.unique_solids(tokens, seen if seen is not None else [])
    if seen is not None:
        seen.extend(new)
    if not tokens:
        return sb.VolumeResult(None, 0, shape.surface_only, shape.n_duplicates)
    if not new:  # every body here was already counted by an earlier row
        return sb.VolumeResult(None, 0, False, n_duplicates)
    raw = shape.volume_cm3
    volume = None if raw is None else raw * len(new) / len(tokens)
    return sb.VolumeResult(volume, len(new), False, n_duplicates or shape.n_duplicates)


def _patch_xcaf(monkeypatch):
    """The `walked` fixture's patch set, plus the identity/class seams."""
    monkeypatch.setattr(sb, "TDF_LabelSequence", FakeSeq)
    monkeypatch.setattr(sb, "get_label_name", lambda lbl: lbl.name)
    monkeypatch.setattr(sb, "_label_entry", lambda lbl: lbl.entry)
    monkeypatch.setattr(sb, "resolve_referred", lambda st, occ: occ.referred)
    monkeypatch.setattr(sb, "read_material", lambda st, mt, d, o: d.material)
    monkeypatch.setattr(sb, "net_volume_cm3", _fake_net_volume)
    monkeypatch.setattr(sb, "_free_shape_class", lambda shape: shape.shape_class)
    monkeypatch.setattr(sb, "_solids_of", lambda shape: list(shape.solids))
    monkeypatch.setattr(sb, "_same_solid", lambda a, b: a == b)
    monkeypatch.setattr(sb, "_set_label_name", lambda lbl, name: setattr(lbl, "name", name))


def _scan(product, reps=(), n_nauo=0):
    return sb.ProductScan(((product, ""),), n_nauo, tuple(reps))


def _collapse(tool, scan):
    plan = sb.normalise_single_product(tool, scan)
    return plan, sb.walk_assembly(tool, None, {}, "mm", plan=plan)


_NIST_REPS = (("wireframe", "wire"), ("surface", "Fill.5"))


def test_single_product_three_free_shapes_collapse_to_one_row(monkeypatch):
    """The user's file as three free shapes: the body, the fill surface, and
    CATIA's compound around the same body. One part, named after the product,
    with the body's volume — not a purchased surface and a second copy."""
    _patch_xcaf(monkeypatch)
    solid = FakeLabel("0:1", "SOLID", volume_cm3=10.0, solids=["A"])
    shell = FakeLabel("0:2", "SHELL", surface_only=True)
    compound = FakeLabel("0:3", "COMPOUND", volume_cm3=10.0, solids=["A"])
    tool = FakeShapeTool([solid, shell, compound])

    plan, walker = _collapse(tool, _scan("P-100", _NIST_REPS))

    (row,) = walker.rows
    assert (row.component, row.level, row.net_volume_cm3) == ("P-100", 0, 10.0)
    reference = [n for n in row.notes if n.startswith("reference_geometry_ignored:")]
    duplicate = [n for n in row.notes if n.startswith("duplicate_geometry_ignored:")]
    # One shape was dropped and the scan knows two names, because the kernel
    # folded the wireframe into the compound. Naming both beside a count of one
    # is the sentence contradicting itself — "1 non-solid shape ... (surface
    # 'Fill.5', wireframe 'wire')" — and this text is shown verbatim to the
    # reader. The kernel's own class answers instead.
    assert len(reference) == 1 and "1 non-solid shape " in reference[0]
    assert "it carries no volume (1 surface)" in reference[0]
    assert "wire" not in reference[0]
    assert len(duplicate) == 1 and "1 time;" in duplicate[0]
    assert "no material in CAD" in row.notes
    assert list(walker.rollup) == ["P-100"]
    assert walker.rollup["P-100"]["is_assembly"] is False
    assert walker.rollup["P-100"]["qty"] == 1
    assert plan.renamed == {"0:1": "P-100"}
    # The rename is the ONLY mutation: the dropped labels keep their own names
    # and stay in the document (see normalise_single_product on why removing
    # them segfaulted the real kernel).
    assert [lbl.name for lbl in (shell, compound)] == ["SHELL", "COMPOUND"]
    assert [f.name for f in tool._frees] == ["P-100", "SHELL", "COMPOUND"]


def test_single_product_synthetic_assembly_is_flattened(monkeypatch):
    """OCCT wraps several representation results of one product in an assembly
    of its own making (no assembly occurrence in the file says so). Under the
    gate that wrapper is flattened, not walked as a parent row."""
    _patch_xcaf(monkeypatch)
    solid = FakeLabel("0:1", "SOLID", volume_cm3=10.0, solids=["A"])
    shell = FakeLabel("0:2", "SHELL", surface_only=True)
    compound = FakeLabel("0:3", "COMPOUND", volume_cm3=10.0, solids=["A"])
    wrapper = FakeLabel(
        "0:0",
        "NIST PMI STC 08 ASME1",
        is_assembly=True,
        components=[FakeOccurrence(solid), FakeOccurrence(shell), FakeOccurrence(compound)],
    )
    tool = FakeShapeTool([wrapper])

    plan, walker = _collapse(tool, _scan("NIST PMI STC 08 ASME1", _NIST_REPS))

    (row,) = walker.rows
    assert row.component == "NIST PMI STC 08 ASME1"
    assert row.level == 0 and row.net_volume_cm3 == 10.0
    assert not any(v["is_assembly"] for v in walker.rollup.values())
    assert wrapper.name == "NIST PMI STC 08 ASME1"  # untouched: it matched already
    assert [lbl.name for lbl in (shell, compound)] == ["SHELL", "COMPOUND"]
    assert any(n.startswith("reference_geometry_ignored:") for n in row.notes)
    assert any(n.startswith("duplicate_geometry_ignored:") for n in row.notes)


def test_two_distinct_solids_get_ordinal_names(monkeypatch):
    """A single product with two bodies is two parts, told apart by ordinal."""
    _patch_xcaf(monkeypatch)
    a = FakeLabel("0:1", "SOLID", volume_cm3=10.0, solids=["A"])
    b = FakeLabel("0:2", "SOLID", volume_cm3=4.0, solids=["B"])
    tool = FakeShapeTool([a, b])

    plan, walker = _collapse(tool, _scan("P-100"))

    assert [r.component for r in walker.rows] == ["P-100 (solid 1)", "P-100 (solid 2)"]
    assert [r.net_volume_cm3 for r in walker.rows] == [10.0, 4.0]
    assert plan.notes == []


def test_a_partly_overlapping_candidate_bills_each_body_once(monkeypatch):
    """Free shape #1 is body A; free shape #2 is a compound of A and B.

    Keeping #2 is right — it carries B, which nothing else does. What was
    wrong is what happened next: the pass tracked what it had seen, but the leaf
    volume restarted its own dedupe from empty, so #2's row counted A a second
    time and the file's two bodies came to vol(A) * 2 + vol(B). Nothing said
    so, either: inside #2 the two solids genuinely are distinct, so that row's
    duplicate count was 0 and no note fired. The two dedupes are now one,
    threaded from the pass through the walk into net_volume_cm3.

    Verified to fail against the old code: #2's row read 10.0 and the total
    15.0.
    """
    _patch_xcaf(monkeypatch)
    a = FakeLabel("0:1", "SOLID", volume_cm3=5.0, solids=["A"])
    both = FakeLabel("0:2", "COMPOUND", volume_cm3=10.0, solids=["A", "B"])
    tool = FakeShapeTool([a, both])

    plan, walker = _collapse(tool, _scan("P-100"))

    assert [r.component for r in walker.rows] == ["P-100 (solid 1)", "P-100 (solid 2)"]
    # A once at 5.0, then B alone at 5.0 — not the compound's whole 10.0.
    assert [r.net_volume_cm3 for r in walker.rows] == [5.0, 5.0]
    assert sum(r.net_volume_cm3 for r in walker.rows) == 10.0  # vol(A) + vol(B)
    # The overlap is reported where it happened rather than passing silently.
    assert any(n.startswith("duplicate_geometry_ignored:") for n in walker.rows[1].notes)


def test_shell_only_single_product_keeps_one_row(monkeypatch):
    """A file with no solid still yields a row: the surface, with no volume
    and the walker's own non-solid note, so a reader sees exactly what it
    saw before — a part with no volume to machine."""
    _patch_xcaf(monkeypatch)
    wire = FakeLabel("0:1", "COMPOUND", shape_class="wireframe")
    shell = FakeLabel("0:2", "SHELL", surface_only=True)
    tool = FakeShapeTool([wire, shell])

    plan, walker = _collapse(tool, _scan("P-100", (("wireframe", "wire"),)))

    (row,) = walker.rows
    assert row.component == "P-100"
    assert row.net_volume_cm3 is None
    assert "non-solid geometry (shell/surface): no volume" in row.notes
    reference = [n for n in row.notes if n.startswith("reference_geometry_ignored:")]
    assert len(reference) == 1 and "1 non-solid shape " in reference[0]
    assert wire.name == "COMPOUND"  # left in the document, simply not walked


def test_named_single_product_part_is_left_alone(monkeypatch):
    """The three generated single-part models open the gate but already carry
    their product name on the one solid, so the pass must change nothing."""
    _patch_xcaf(monkeypatch)
    part = FakeLabel("0:1", "bend_l_bracket_mm", volume_cm3=5.177)
    tool = FakeShapeTool([part])

    plan, walker = _collapse(tool, _scan("bend_l_bracket_mm"))

    (row,) = walker.rows
    assert row.component == "bend_l_bracket_mm"
    assert row.notes == ["no material in CAD"]
    assert plan.renamed == {} and plan.notes == []


def test_a_product_with_no_name_keeps_the_labels_own(monkeypatch):
    """A PRODUCT with an empty id and name has nothing to rename to."""
    _patch_xcaf(monkeypatch)
    part = FakeLabel("0:1", "SOLID", volume_cm3=5.0)
    plan, walker = _collapse(FakeShapeTool([part]), sb.ProductScan((("", ""),), 0, ()))
    assert walker.rows[0].component == "SOLID"
    assert plan.renamed == {}


@pytest.mark.parametrize(
    "scan",
    [
        sb.ProductScan((("A", ""), ("B", "")), 0, ()),  # two products
        sb.ProductScan((("A", ""),), 1, ()),  # an assembly occurrence
        sb.ProductScan((), 0, ()),  # no product at all
    ],
)
def test_anything_but_a_single_product_is_untouched(monkeypatch, scan):
    _patch_xcaf(monkeypatch)
    part = FakeLabel("0:1", "SOLID", volume_cm3=5.0)
    tool = FakeShapeTool([part])
    assert sb.normalise_single_product(tool, scan) is None
    assert part.name == "SOLID"


def test_an_empty_document_yields_no_plan(monkeypatch):
    _patch_xcaf(monkeypatch)
    assert sb.normalise_single_product(FakeShapeTool([]), _scan("P-100")) is None


@pytest.mark.parametrize(
    ("solids", "seen", "expected"),
    [
        (["A", "A", "B"], [], (["A", "B"], 1)),
        (["A", "B"], ["A"], (["B"], 1)),
        (["A"], ["A"], ([], 1)),
        ([], ["A"], ([], 0)),
    ],
)
def test_unique_solids_counts_the_same_solid_once(monkeypatch, solids, seen, expected):
    monkeypatch.setattr(sb, "_same_solid", lambda a, b: a == b)
    assert sb.unique_solids(solids, seen) == expected


def test_a_repeated_body_inside_one_leaf_is_noted(monkeypatch):
    """The intra-leaf half of the dedupe: one compound holding the same body
    twice is counted once and says so, whatever the file's product count."""
    _patch_xcaf(monkeypatch)
    leaf = FakeLabel("0:1", "Widget", volume_cm3=10.0, n_duplicates=1)
    walker = sb.walk_assembly(FakeShapeTool([leaf]), None, {}, "mm")
    (row,) = walker.rows
    assert row.net_volume_cm3 == 10.0
    assert any(n.startswith("duplicate_geometry_ignored:") for n in row.notes)


def test_walk_without_a_plan_is_the_old_walk(walked):
    """`plan=None` is today's loop, byte for byte — the `walked` fixture passes
    none and every statement above this section still holds."""
    # Widget, Bracket, Plate, Bolt, Cover, Gasket_Skin — one row per (parent, part).
    assert len(walked.rows) == 6
    assert all(not n.startswith(("reference_", "duplicate_")) for r in walked.rows for n in r.notes)


def test_unnamed_label_gets_generated_id(monkeypatch):
    monkeypatch.setattr(sb, "TDF_LabelSequence", FakeSeq)
    monkeypatch.setattr(sb, "get_label_name", lambda lbl: None)  # unnamed
    monkeypatch.setattr(sb, "_label_entry", lambda lbl: lbl.entry)
    monkeypatch.setattr(sb, "resolve_referred", lambda st, occ: occ.referred)
    monkeypatch.setattr(sb, "read_material", lambda st, mt, d, o: None)
    monkeypatch.setattr(
        sb,
        "net_volume_cm3",
        lambda shape, unit, seen=None: sb.VolumeResult(shape.volume_cm3, 1, False),
    )
    leaf = FakeLabel("0:9", None, volume_cm3=2.0)
    walker = sb.walk_assembly(FakeShapeTool([leaf]), None, {}, "mm")
    assert walker.rows[0].component == "Unnamed_0:9"


# --------------------------------------------------------------------------- #
# Output writers (no OCC needed)
# --------------------------------------------------------------------------- #
def test_write_csv_roundtrip(walked, tmp_path):
    out = tmp_path / "bom.csv"
    sb.write_csv(walked.rows, str(out))
    with open(out, newline="", encoding="utf-8") as fh:
        rows = list(csv.reader(fh))
    assert rows[0] == sb.COLUMNS
    # find Bolt data row, check quantity column
    bolt = next(r for r in rows[1:] if r[1] == "Bolt")
    assert bolt[3] == "4"
    assert bolt[7:12] == ["", "", "", "", ""]  # downstream stay blank


def test_write_rollup_csv(walked, tmp_path):
    out = tmp_path / "rollup.csv"
    sb.write_rollup_csv(walked.rollup, str(out))
    with open(out, newline="", encoding="utf-8") as fh:
        rows = list(csv.reader(fh))
    assert rows[0] == sb.ROLLUP_COLUMNS
    bolt = next(r for r in rows[1:] if r[0] == "Bolt")
    assert bolt[2] == "8"  # total quantity
    assert bolt[4] == str(round(1.0 * 8, 6))  # total volume = unit * qty


def test_write_json_roundtrip(walked, tmp_path):
    import json

    out = tmp_path / "bom.json"
    sb.write_json(walked.rows, walked.rollup, "widget.step", "mm", str(out))
    with open(out, encoding="utf-8") as fh:
        doc = json.load(fh)
    assert doc["schema"] == 1
    assert doc["source_file"] == "widget.step"
    assert doc["unit"] == "mm"
    bolt = next(r for r in doc["rows"] if r["component"] == "Bolt")
    assert bolt["quantity"] == 4
    assert isinstance(bolt["notes"], list)  # notes stay a real list, not "; "-joined
    rollup_bolt = next(r for r in doc["rollup"] if r["component"] == "Bolt")
    assert rollup_bolt["total_qty"] == 8
    assert rollup_bolt["kind"] == "part"


# --------------------------------------------------------------------------- #
# Geometry signals: pure logic, no OCCT needed
# --------------------------------------------------------------------------- #
class TestThicknessSignal:
    def test_flat_plate_estimates_and_flags_uniform(self):
        # 5 x 3 x 0.5 cm plate: V=7.5, A=38 -> slab estimate 2V/A = 7.5/19.
        est, uniform = sb.thickness_signal(7.5, 38.0, [5.0, 3.0, 0.5])
        assert est == pytest.approx(7.5 / 19.0)
        assert uniform is True

    def test_solid_cube_estimates_a_third_but_never_flags(self):
        est, uniform = sb.thickness_signal(1000.0, 600.0, [10.0, 10.0, 10.0])
        assert est == pytest.approx(10.0 / 3.0)
        assert uniform is False

    def test_estimate_beyond_min_extent_fails_the_sanity_gate(self):
        # est = 2*100/100 = 2.0 > min extent 1.0 * 1.05 -> implausible wall.
        est, uniform = sb.thickness_signal(100.0, 100.0, [1.0, 30.0, 30.0])
        assert est == pytest.approx(2.0)
        assert uniform is False

    @pytest.mark.parametrize(
        "volume,area",
        [(None, 38.0), (7.5, None), (0.0, 38.0), (7.5, 0.0), (-1.0, 38.0)],
    )
    def test_missing_or_nonpositive_inputs_yield_nulls(self, volume, area):
        assert sb.thickness_signal(volume, area, [1.0, 1.0, 1.0]) == (None, None)

    def test_missing_bbox_keeps_the_estimate_but_not_the_flag(self):
        est, uniform = sb.thickness_signal(7.5, 38.0, None)
        assert est == pytest.approx(7.5 / 19.0)
        assert uniform is None


class TestFillAndSurfaceRatios:
    def test_solid_box_fills_its_bbox(self):
        assert sb.fill_ratio_of(7.5, [5.0, 3.0, 0.5]) == pytest.approx(1.0)

    @pytest.mark.parametrize(
        "volume,bbox",
        [(None, [1, 1, 1]), (0.0, [1, 1, 1]), (1.0, None), (1.0, [1.0, 0.0, 1.0])],
    )
    def test_fill_ratio_nulls_on_missing_inputs(self, volume, bbox):
        assert sb.fill_ratio_of(volume, bbox) is None

    def test_sa_to_vol(self):
        assert sb.sa_to_vol_of(38.0, 7.5) == pytest.approx(38.0 / 7.5)
        assert sb.sa_to_vol_of(None, 7.5) is None
        assert sb.sa_to_vol_of(38.0, None) is None
        assert sb.sa_to_vol_of(38.0, 0.0) is None


class TestHoleGrouping:
    def test_two_half_faces_of_one_bore_count_once(self):
        # Same axis+radius, anchored at different points, opposite directions —
        # the split OCCT commonly produces for one drilled hole.
        cylinders = [
            ((0.0, 0.0, 1.0), (1.0, 2.0, 0.0), 0.5),
            ((0.0, 0.0, -1.0), (1.0, 2.0, 7.0), 0.5),
        ]
        assert sb.count_hole_groups(cylinders) == 1

    def test_counterbore_counts_each_diameter(self):
        cylinders = [
            ((0.0, 0.0, 1.0), (1.0, 2.0, 0.0), 0.5),
            ((0.0, 0.0, 1.0), (1.0, 2.0, 0.0), 0.8),
        ]
        assert sb.count_hole_groups(cylinders) == 2

    def test_parallel_offset_axes_stay_distinct(self):
        cylinders = [
            ((0.0, 0.0, 1.0), (0.0, 0.0, 0.0), 0.5),
            ((0.0, 0.0, 1.0), (3.0, 0.0, 0.0), 0.5),
        ]
        assert sb.count_hole_groups(cylinders) == 2

    def test_unnormalised_direction_still_groups(self):
        cylinders = [
            ((0.0, 0.0, 2.0), (1.0, 2.0, 5.0), 0.5),
            ((0.0, 0.0, 1.0), (1.0, 2.0, 0.0), 0.5),
        ]
        assert sb.count_hole_groups(cylinders) == 1

    def test_degenerate_axis_is_skipped_not_fatal(self):
        cylinders = [
            ((0.0, 0.0, 0.0), (1.0, 2.0, 0.0), 0.5),  # zero direction
            ((0.0, 0.0, 1.0), (1.0, 2.0, 0.0), 0.5),
        ]
        assert sb.count_hole_groups(cylinders) == 1

    def test_empty_is_zero(self):
        assert sb.count_hole_groups([]) == 0


def test_surface_type_key_covers_every_bucket():
    assert sb._surface_type_key(sb.GeomAbs_Plane) == "plane"
    assert sb._surface_type_key(sb.GeomAbs_Cylinder) == "cylinder"
    assert sb._surface_type_key(sb.GeomAbs_Cone) == "cone"
    assert sb._surface_type_key(sb.GeomAbs_Sphere) == "sphere"
    assert sb._surface_type_key(sb.GeomAbs_Torus) == "torus"
    assert sb._surface_type_key(sb.GeomAbs_BezierSurface) == "bspline"
    assert sb._surface_type_key(sb.GeomAbs_BSplineSurface) == "bspline"
    assert sb._surface_type_key(object()) == "other"  # unknown -> other
    assert set(sb.FACE_TYPE_KEYS) >= set(sb._SURFACE_TYPE_KEYS.values())


def test_bbox_and_area_unit_conversion(monkeypatch):
    monkeypatch.setattr(sb, "_raw_bbox_extents", lambda shape: (1.0, 2.0, 3.0))
    monkeypatch.setattr(sb, "_raw_surface_area", lambda shape: 100.0)
    assert sb._bbox_extents_cm(None, "in") == pytest.approx([2.54, 5.08, 7.62])
    assert sb._bbox_extents_cm(None, "mm") == pytest.approx([0.1, 0.2, 0.3])
    assert sb._surface_area_cm2(None, "mm") == pytest.approx(1.0)  # mm2 -> cm2
    assert sb._surface_area_cm2(None, "in") == pytest.approx(100.0 * 2.54**2)


def test_cut_length_unit_conversion(monkeypatch):
    """A length takes the linear factor once: the slip that would read 1.4 or
    1400 here is the one the bbox test guards against too."""
    monkeypatch.setattr(sb, "_raw_cut_length", lambda shape: 140.0)
    assert sb._cut_length_cm(None, "mm") == pytest.approx(14.0)
    assert sb._cut_length_cm(None, "in") == pytest.approx(355.6)
    monkeypatch.setattr(sb, "_raw_cut_length", lambda shape: None)
    assert sb._cut_length_cm(None, "mm") is None  # no planar face: absent, not 0


def test_flat_face_area_unit_conversion(monkeypatch):
    """An AREA takes the linear factor SQUARED. The slip this guards is the one
    that would make every derived wall wrong by the square of the unit — and in
    inches, silently 6.45x out rather than obviously so."""
    monkeypatch.setattr(sb, "_largest_planar_face", lambda shape: (object(), 100.0))
    assert sb._flat_face_area_cm2(None, "mm") == pytest.approx(1.0)  # mm2 -> cm2
    assert sb._flat_face_area_cm2(None, "in") == pytest.approx(100.0 * 2.54**2)
    monkeypatch.setattr(sb, "_largest_planar_face", lambda shape: (None, -1.0))
    assert sb._flat_face_area_cm2(None, "mm") is None  # no planar face: absent, not 0


class TestBlankThickness:
    """volume / largest-planar-face area — the wall, where 2V/A is a proxy."""

    def test_a_plate_reads_its_own_wall_exactly(self):
        # 10 x 8 x 0.2 cm: face 80 cm2, volume 16 cm3.
        assert sb.blank_thickness_of(16.0, 80.0) == pytest.approx(0.2)

    def test_a_bore_cancels_instead_of_thinning_the_wall(self):
        # The defect this replaces: a bore inflates surface area, so 2V/A reads
        # thin. Here the bore is missing from BOTH the face area and the volume,
        # so the quotient is unchanged — a holed plate reads the same 2 mm.
        solid = sb.blank_thickness_of(16.0, 80.0)
        holed = sb.blank_thickness_of(16.0 - 0.6, 80.0 - 3.0)
        assert holed == pytest.approx(solid, rel=1e-9)

    def test_a_rod_reads_large_rather_than_plausible(self):
        # Ø10 x 200 mm: the only planar faces are the end caps, 0.785 cm2, so
        # the quotient is the rod's LENGTH. The slab model calls the same rod
        # 4.88 mm and lands it inside sheet gauge; this cannot be mistaken.
        import math

        cap = math.pi * 0.5**2
        assert sb.blank_thickness_of(cap * 20.0, cap) == pytest.approx(20.0)

    @pytest.mark.parametrize(
        "volume, area",
        [(None, 80.0), (16.0, None), (0.0, 80.0), (16.0, 0.0), (-1.0, 80.0), (16.0, -1.0)],
    )
    def test_nulls_rather_than_dividing_by_nothing(self, volume, area):
        assert sb.blank_thickness_of(volume, area) is None


def test_measure_geometry_fails_soft_on_an_unmeasurable_shape():
    """The fail-soft contract itself: garbage in, nulls + notes out — never a
    raise. (Under the stub OCC this is also exactly what every walk sees.)"""
    geometry = sb.measure_geometry(object(), "mm", 5.0)
    assert tuple(geometry) == sb.GEOMETRY_KEYS
    for key in sb.GEOMETRY_KEYS:
        if key != "notes":
            assert geometry[key] is None, key
    for signal in (
        "bbox",
        "surface_area",
        "face_type_histogram",
        "hole_count",
        "cut_length",
        "flat_face_area",
    ):
        assert any(n.startswith(f"{signal} unavailable") for n in geometry["notes"]), signal


def test_one_failing_signal_nulls_only_itself(monkeypatch):
    def boom(shape):
        raise ValueError("no box for you")

    monkeypatch.setattr(sb, "_raw_bbox_extents", boom)
    monkeypatch.setattr(sb, "_raw_surface_area", lambda shape: 3800.0)  # mm2
    monkeypatch.setattr(
        sb,
        "_face_type_histogram",
        lambda shape: {**dict.fromkeys(sb.FACE_TYPE_KEYS, 0), "plane": 6},
    )
    monkeypatch.setattr(sb, "_hole_count", lambda shape, unit: 0)
    monkeypatch.setattr(sb, "_cut_length_cm", lambda shape, unit: 14.0)
    monkeypatch.setattr(sb, "_flat_face_area_cm2", lambda shape, unit: 12.0)

    geometry = sb.measure_geometry(object(), "mm", 7.5)
    assert geometry["bbox_cm"] is None
    assert geometry["fill_ratio"] is None  # derived from the failed bbox
    assert geometry["uniform_thickness"] is None  # sanity gate needs the bbox
    assert geometry["surface_area_cm2"] == pytest.approx(38.0)
    assert geometry["sa_to_vol"] == pytest.approx(38.0 / 7.5)
    assert geometry["est_thickness_cm"] == pytest.approx(7.5 / 19.0)
    assert geometry["face_type_histogram"]["plane"] == 6
    assert geometry["hole_count"] == 0
    assert geometry["cut_length_cm"] == 14.0
    assert geometry["flat_face_area_cm2"] == 12.0
    # The measured wall survives a failed bbox — it never needed one, which is
    # the whole difference from the slab model's sanity gate above.
    assert geometry["blank_thickness_cm"] == pytest.approx(7.5 / 12.0)
    assert [n for n in geometry["notes"] if n.startswith("bbox unavailable")]


def test_a_failed_face_walk_nulls_the_wall_but_not_the_slab_estimate(monkeypatch):
    """The two thicknesses fail independently: they share no input. A part whose
    face walk dies still carries est_thickness_cm, so a caller falls back to
    exactly today's answer rather than losing thickness altogether."""

    def boom(shape):
        raise ValueError("no faces for you")

    monkeypatch.setattr(sb, "_largest_planar_face", boom)
    monkeypatch.setattr(sb, "_raw_bbox_extents", lambda shape: [100.0, 80.0, 2.0])  # mm
    monkeypatch.setattr(sb, "_raw_surface_area", lambda shape: 1672.0)  # mm2

    geometry = sb.measure_geometry(object(), "mm", 16.0)
    assert geometry["cut_length_cm"] is None
    assert geometry["flat_face_area_cm2"] is None
    assert geometry["blank_thickness_cm"] is None
    assert geometry["est_thickness_cm"] == pytest.approx(2 * 16.0 / 16.72)
    assert [n for n in geometry["notes"] if n.startswith("flat_face_area unavailable")]


def test_leaf_rows_carry_a_geometry_dict_and_assemblies_none(walked):
    bolt = _row(walked.rows, "Bolt", "Bracket")
    assert isinstance(bolt.geometry, dict)
    assert tuple(bolt.geometry) == sb.GEOMETRY_KEYS
    assert _row(walked.rows, "Widget", "").geometry is None
    assert _row(walked.rows, "Bracket", "Widget").geometry is None


def test_measured_geometry_reaches_the_payload_row(widget_tree, monkeypatch):
    monkeypatch.setattr(sb, "TDF_LabelSequence", FakeSeq)
    monkeypatch.setattr(sb, "get_label_name", lambda lbl: lbl.name)
    monkeypatch.setattr(sb, "_label_entry", lambda lbl: lbl.entry)
    monkeypatch.setattr(sb, "resolve_referred", lambda st, occ: occ.referred)
    monkeypatch.setattr(sb, "read_material", lambda st, mt, d, o: d.material)
    monkeypatch.setattr(
        sb,
        "net_volume_cm3",
        lambda shape, unit, seen=None: sb.VolumeResult(
            shape.volume_cm3, 1 if shape.volume_cm3 is not None else 0, shape.surface_only
        ),
    )
    monkeypatch.setattr(
        sb, "measure_geometry", lambda shape, unit, vol: {"marker": shape.name, "unit": unit}
    )
    walker = sb.walk_assembly(FakeShapeTool([widget_tree]), None, {}, "mm")

    doc = sb.bom_to_json_payload(walker.rows, walker.rollup, "widget.step", "mm")
    assert doc["schema"] == 1  # additive: schema unchanged
    bolt = next(r for r in doc["rows"] if r["component"] == "Bolt")
    assert bolt["geometry"] == {"marker": "Bolt", "unit": "mm"}
    widget = next(r for r in doc["rows"] if r["component"] == "Widget")
    assert widget["geometry"] is None
    # Every earlier row key is still present for existing consumers.
    assert {
        "level",
        "component",
        "parent",
        "quantity",
        "net_volume_cm3",
        "material",
        "net_mass_kg",
        "notes",
    } < set(bolt)


def test_total_measurement_failure_costs_only_the_signals(widget_tree, monkeypatch):
    monkeypatch.setattr(sb, "TDF_LabelSequence", FakeSeq)
    monkeypatch.setattr(sb, "get_label_name", lambda lbl: lbl.name)
    monkeypatch.setattr(sb, "_label_entry", lambda lbl: lbl.entry)
    monkeypatch.setattr(sb, "resolve_referred", lambda st, occ: occ.referred)
    monkeypatch.setattr(sb, "read_material", lambda st, mt, d, o: d.material)
    monkeypatch.setattr(
        sb,
        "net_volume_cm3",
        lambda shape, unit, seen=None: sb.VolumeResult(
            shape.volume_cm3, 1 if shape.volume_cm3 is not None else 0, shape.surface_only
        ),
    )

    def total_failure(shape, unit, vol):
        raise RuntimeError("OCCT had a very bad day")

    monkeypatch.setattr(sb, "measure_geometry", total_failure)
    walker = sb.walk_assembly(FakeShapeTool([widget_tree]), None, {}, "mm")
    bolt = _row(walker.rows, "Bolt", "Bracket")
    assert bolt.geometry is None
    assert bolt.net_volume_cm3 == pytest.approx(1.0)  # the extraction survived


# --------------------------------------------------------------------------- #
# Integration: real OCCT round-trip (skipped without pythonocc-core)
# --------------------------------------------------------------------------- #
@needs_occt
def test_integration_real_step_roundtrip(tmp_path):
    from step2forge.samples import make_sample_step

    step_path = str(tmp_path / "widget.step")
    make_sample_step.build(step_path)

    rows, rollup, table = sb.extract_bom(step_path, unit="mm", density_file=DENSITY_FILE)

    # Structure + quantities survive a real STEP round-trip.
    bolt = _row(rows, "Bolt", "Bracket")
    assert bolt.quantity == 4
    assert bolt.net_volume_cm3 == pytest.approx(2 * 2 * 10 / 1000.0, rel=1e-3)  # mm3->cm3

    assert rollup["Bracket"]["qty"] == 2
    assert rollup["Bolt"]["qty"] == 8

    # No materials in the generated file -> blank + flagged (acceptance case).
    assert all(
        "no material in CAD" in "; ".join(r.notes)
        for r in rows
        if r.component in ("Plate", "Bolt", "Cover")
    )

    # Shell-only part has no volume and is flagged, without crashing.
    skin = _row(rows, "Gasket_Skin", "Widget")
    assert skin.net_volume_cm3 is None
    assert "non-solid" in "; ".join(skin.notes)


@needs_occt
def test_glb_export_writes_binary_and_matching_node_names(tmp_path):
    """Real OCCT round-trip: --glb writes a non-empty binary glTF whose node
    names are the XCAF labels (the BOM join key). No recorded snapshot — this
    exercises RWGltf for real."""
    import json

    from step2forge.samples import make_sample_step

    step_path = str(tmp_path / "widget.step")
    make_sample_step.build(step_path)

    glb = tmp_path / "widget.glb"
    nodes = tmp_path / "widget.nodes.json"
    names = sb.export_glb_from_step(step_path, str(glb), unit="mm", nodes_path=str(nodes))

    # A real binary glTF: non-empty and starting with the "glTF" magic.
    data = glb.read_bytes()
    assert len(data) > 0
    assert data[:4] == b"glTF"

    # Sidecar lists the node names, and they include the BOM component names so
    # a viewer can join geometry to the BOM. "Bolt" occurs 8x (multi-instance).
    sidecar = json.loads(nodes.read_text())["nodes"]
    assert sidecar == names
    for component in ("Plate", "Bolt", "Bracket"):
        # every BOM component appears as a node (possibly with an instance suffix)
        assert any(n == component or n.startswith(component) for n in names), component


# --------------------------------------------------------------------------- #
# Integration: `--unit` is an import target, not a source basis
# --------------------------------------------------------------------------- #
# The sample models include a generated inch-declared plate, which is the case
# that matters: OCCT converts from the unit the file declares to the import
# target, and volume_to_cm3 multiplies by (target in cm)**3, undoing it. So the
# same file read at any target must yield the same cm3. If it does not, the
# xstep.cascade.unit override is not reaching OCCT and every non-mm extraction
# — including `--unit auto` on an inch file — is off by that target's
# conversion factor. mm alone cannot show this: it is OCCT's own default, so it
# is correct whether or not the override applies.
_INCH_DECLARED_MODEL = str(MODELS / "flat_blank_plate_in.step")
# 4 x 3 x 0.125 inch with a 0.5 inch bore, from the generator's own arithmetic.
_INCH_PLATE_CM3 = (
    make_generated_fixtures.FIXTURES_BY_REF["flat_blank_plate_in"].expected_volume_mm3 / 1000.0
)


@needs_occt
@needs_model(MODELS / "flat_blank_plate_in.step")
@pytest.mark.parametrize("unit", ["mm", "cm", "m", "in"])
def test_unit_flag_does_not_change_the_physical_volume(unit):
    """Every import target agrees on the volume of an inch-declared model."""
    assert sb.detect_step_unit(_INCH_DECLARED_MODEL) == "in", "fixture no longer inch"

    rows, _rollup, _table = sb.extract_bom(
        _INCH_DECLARED_MODEL, unit=unit, density_file=DENSITY_FILE
    )
    top = [r for r in rows if r.level == 0]
    assert len(top) == 1
    # The drawing volume: 4 x 3 x 0.125 inch less a 0.5 inch bore. Read as
    # millimetres the plate would be 4 mm across.
    assert top[0].net_volume_cm3 == pytest.approx(_INCH_PLATE_CM3, rel=1e-6)


@needs_occt
@needs_model(MODELS / "flat_blank_plate_in.step")
def test_an_inch_file_forced_to_millimetres_is_25_4_cubed_smaller():
    """The inch guard. Read as inches (what it declares) the plate is its drawing
    volume; the same numbers forced to a millimetre basis are 25.4**3 = 16387x
    smaller, which is the error a missed unit would put into every number."""
    as_declared, _rollup, _table = sb.extract_bom(
        _INCH_DECLARED_MODEL, unit="in", density_file=DENSITY_FILE
    )
    as_mm, _rollup, _table = sb.extract_bom(
        _INCH_DECLARED_MODEL, unit="mm", density_file=DENSITY_FILE, basis="mm"
    )
    inch_cm3 = as_declared[0].net_volume_cm3
    mm_cm3 = as_mm[0].net_volume_cm3
    assert inch_cm3 == pytest.approx(_INCH_PLATE_CM3, rel=1e-6)
    assert inch_cm3 / mm_cm3 == pytest.approx(25.4**3, rel=1e-6)


def test_resolve_unit_basis_is_an_override(tmp_path):
    """A basis says what the numbers in the file ARE. It outranks the
    declaration and is reported as its own source, so a caller can put a caveat
    on every number read under it. Without one, the declaration decides."""
    step = tmp_path / "x.step"
    step.write_text("ISO-10303-21;\nDATA;\nENDSEC;\nEND-ISO-10303-21;\n")
    assert sb.resolve_unit(str(step), sb.AUTO_UNIT, basis="cm") == ("cm", "override")
    assert sb.resolve_unit(str(step), sb.AUTO_UNIT) == ("mm", "assumed_mm")
    assert sb.resolve_unit(str(step), "in") == ("in", "explicit")


def test_the_cli_refuses_a_basis_beside_an_explicit_unit(tmp_path, capsys):
    """``--unit`` is OCCT's import target; ``--basis`` overrides the file's
    declaration. Given both, what the caller meant is unknowable, so neither
    runs — before any geometry is touched."""
    step = tmp_path / "x.step"
    step.write_text("ISO-10303-21;\nDATA;\nENDSEC;\nEND-ISO-10303-21;\n")
    rc = sb.main([str(step), "--unit", "in", "--basis", "cm", "--json", str(tmp_path / "o.json")])
    assert rc == 2
    assert "choose one" in capsys.readouterr().err
    assert not (tmp_path / "o.json").exists()


@needs_occt
@pytest.mark.parametrize(
    ("basis", "factor"),
    [(None, 1.0), ("mm", 1.0), ("cm", 1000.0), ("in", 25.4**3)],
)
def test_a_basis_rescales_the_files_own_numbers(tmp_path, basis, factor):
    """The generated widget declares MM and its Bolt is 2 x 2 x 10 mm.
    Read on a cm basis the very same coordinates are 2 x 2 x 10 cm — a
    thousand times the volume; on an inch basis 25.4^3 ≈ 16387x. No --unit
    can do this (test_unit_flag_does_not_change_the_physical_volume proves
    every target agrees), which is the whole reason the basis exists: it is
    the one recovery for a header that is wrong by a unit."""
    from step2forge.samples import make_sample_step

    step_path = str(tmp_path / "widget.step")
    make_sample_step.build(step_path)
    assert sb.detect_step_unit(step_path) == "mm", "fixture no longer declares mm"

    rows, _rollup, _table = sb.extract_bom(
        step_path, unit="mm", density_file=DENSITY_FILE, basis=basis
    )
    bolt = _row(rows, "Bolt", "Bracket")
    assert bolt.quantity == 4
    assert bolt.net_volume_cm3 == pytest.approx(2 * 2 * 10 / 1000.0 * factor, rel=1e-3)


@needs_occt
def test_glb_export_under_a_basis_keeps_the_bom_join_names(tmp_path):
    """The 3D asset is loaded the same identity way as the BOM under a basis:
    the viewer fits the model to its frame and joins by name, so what matters
    is that the names are the BOM's, not the absolute scale."""
    from step2forge.samples import make_sample_step

    step_path = str(tmp_path / "widget.step")
    make_sample_step.build(step_path)

    glb = tmp_path / "widget.glb"
    names = sb.export_glb_from_step(step_path, str(glb), unit="mm", basis="cm")
    data = glb.read_bytes()
    assert data[:4] == b"glTF"
    for component in ("Plate", "Bolt", "Bracket"):
        assert any(n == component or n.startswith(component) for n in names), component


# --------------------------------------------------------------------------- #
# Integration: one product, one part on the real kernel
# --------------------------------------------------------------------------- #
# The reader's layout for a single-product file with several representations
# is the one fact only the kernel knows: several free shapes, one compound, or
# an assembly OCCT synthesises itself. So the three layouts are built here in
# memory — no STEP writer, whose own product-per-shape heuristics would decide
# the premise — and the pass is asserted on outcomes, never on the layout.
# NIST CTC 04 is such a file: one product, a body and a reference surface.
_NIST_SINGLE_PRODUCT = str(MODELS / "nist_ctc_04_asme1_rd.stp")
_NIST_SINGLE_PRODUCT_NAME = "NIST PMI CTC 04 ASME1"


def _xcaf_doc():
    from OCC.Core.TDocStd import TDocStd_Document

    doc = TDocStd_Document("single-product")
    return doc, sb._shape_tool(doc)


def _box():
    from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox

    return BRepPrimAPI_MakeBox(50.0, 30.0, 5.0).Shape()  # 7.5 cm3


def _face_of(shape):
    from OCC.Core.TopoDS import topods

    return topods.Face(sb.TopExp_Explorer(shape, sb.TopAbs_FACE).Current())


def _edges_of(shape):
    from OCC.Core.TopAbs import TopAbs_EDGE

    edges = []
    exp = sb.TopExp_Explorer(shape, TopAbs_EDGE)
    while exp.More():
        edges.append(exp.Current())
        exp.Next()
    return edges


def _compound(*shapes):
    from OCC.Core.BRep import BRep_Builder
    from OCC.Core.TopoDS import TopoDS_Compound

    compound = TopoDS_Compound()
    builder = BRep_Builder()
    builder.MakeCompound(compound)
    for shape in shapes:
        builder.Add(compound, shape)
    return compound


def _moved(shape, dx):
    from OCC.Core.gp import gp_Trsf, gp_Vec
    from OCC.Core.TopLoc import TopLoc_Location

    trsf = gp_Trsf()
    trsf.SetTranslation(gp_Vec(dx, 0.0, 0.0))
    return shape.Moved(TopLoc_Location(trsf))


def _layout_free_shapes():
    """(a) three unnamed free shapes: the body, a face of it, and a compound
    wrapping the same body beside its reference geometry."""
    doc, st = _xcaf_doc()
    box = _box()
    st.AddShape(box, False)
    st.AddShape(_face_of(box), False)
    st.AddShape(_compound(box, _face_of(box), *_edges_of(box)), False)
    return doc, st


def _layout_one_compound():
    """(b) one free compound holding the body twice beside a face of it."""
    doc, st = _xcaf_doc()
    box = _box()
    st.AddShape(_compound(box, box, _face_of(box)), False)
    return doc, st


def _layout_synthetic_assembly():
    """(c) what the reader does with several representation results of one
    product: an assembly of its own making around the same three shapes."""
    from OCC.Core.TopLoc import TopLoc_Location

    doc, st = _xcaf_doc()
    box = _box()
    protos = [
        st.AddShape(box, False),
        st.AddShape(_face_of(box), False),
        st.AddShape(_compound(box, _face_of(box), *_edges_of(box)), False),
    ]
    wrapper = st.NewShape()
    for proto in protos:
        st.AddComponent(wrapper, proto, TopLoc_Location())
    st.UpdateAssemblies()
    return doc, st


@needs_occt
def test_labels_arrive_with_occt_default_type_names():
    """The premise behind the user's "Solid / sheet / compound" rows: a nameless
    label is auto-named by its shape type, so the `Unnamed_` fallback never
    sees it. Pinned so a bindings upgrade that changes the vocabulary shows."""
    _doc, st = _layout_free_shapes()
    free = sb.TDF_LabelSequence()
    st.GetFreeShapes(free)
    names = [sb.get_label_name(free.Value(i)) for i in range(1, free.Length() + 1)]
    assert [n.upper() for n in names] == ["SOLID", "FACE", "COMPOUND"]


@needs_occt
def test_a_renamed_label_reads_back_in_the_same_process():
    """The one mutation the single-product pass makes, in isolation.

    Every other use of ``TDataStd_Name.Set`` in this repo writes a document
    and reads the names back out of the *file* in another process
    (make_sample_step). The pass sets a name and the walker reads it
    immediately, a round trip nothing else exercises, and a segmentation fault
    inside ``GetLabelName`` is one way it can go wrong. It sits before the
    layout tests so a crash here names the cause instead of leaving it to be
    guessed at."""
    _doc, st = _xcaf_doc()
    label = st.AddShape(_box(), False)
    assert sb.get_label_name(label).upper() == "SOLID"

    sb._set_label_name(label, "P-100")

    assert sb.get_label_name(label) == "P-100"
    free = sb.TDF_LabelSequence()
    st.GetFreeShapes(free)
    assert sb.get_label_name(free.Value(1)) == "P-100"


@needs_occt
def test_plan_roots_outlive_the_sequence_they_came_from():
    """A reference that outlives its sequence segfaults; this makes the hazard deterministic.

    ``TDF_LabelSequence.Value(i)`` returns a reference into the sequence's own
    storage. Every other caller in step_bom reads it inside the loop that owns
    the sequence; the single-product pass is the first to keep those labels
    after returning, so the sequence has to be kept with them. Collecting
    before the read is what makes this fail loudly rather than by timing."""
    _doc, st = _layout_free_shapes()

    plan = sb.normalise_single_product(st, sb.ProductScan((("P-100", ""),), 0, ()))

    assert plan is not None
    assert plan.keepalive, "the pass must hold the sequences its roots point into"
    gc.collect()  # anything the pass did not keep is gone now
    assert [sb.get_label_name(lbl) for lbl in plan.roots] == ["P-100"]


@needs_occt
@pytest.mark.parametrize(
    ("layout", "reference_note", "duplicate_note"),
    [
        (_layout_free_shapes, True, True),
        (_layout_one_compound, False, True),
        (_layout_synthetic_assembly, True, True),
    ],
    ids=["free-shapes", "one-compound", "synthetic-assembly"],
)
def test_normalise_single_product_on_each_reader_layout(layout, reference_note, duplicate_note):
    """Whatever the reader made of the file, one part named after the product
    with the body's volume, and node names the viewer can join on."""
    _doc, st = layout()
    scan = sb.ProductScan((("P-100", ""),), 0, (("surface", "Fill.5"),))
    plan = sb.normalise_single_product(st, scan)
    assert plan is not None
    gc.collect()  # the walk must survive losing everything the pass did not keep
    walker = sb.walk_assembly(st, None, sb.load_density_table(DENSITY_FILE), "mm", plan=plan)

    (row,) = walker.rows
    assert row.component == "P-100"
    assert row.level == 0
    assert row.net_volume_cm3 == pytest.approx(7.5, rel=1e-6)
    assert row.geometry["bbox_cm"] == pytest.approx([5.0, 3.0, 0.5], abs=1e-6)
    assert list(walker.rollup) == ["P-100"]
    assert walker.rollup["P-100"]["is_assembly"] is False
    has_reference = any(n.startswith("reference_geometry_ignored:") for n in row.notes)
    has_duplicate = any(n.startswith("duplicate_geometry_ignored:") for n in row.notes)
    assert (has_reference, has_duplicate) == (reference_note, duplicate_note)
    if reference_note:
        note = next(n for n in row.notes if n.startswith("reference_geometry_ignored:"))
        _assert_note_is_self_consistent(note)
    # The GLB reads the same labels, so the row the BOM measured has a node the
    # viewer can join to it. That is the whole contract — not a position in
    # the list. Beside it sit the reference shapes under their own auto-names
    # and, when the reader wrapped everything in an assembly, its occurrence
    # labels (`=>[0:1:1:1]`). No BOM row claims those, and removing their
    # labels killed the kernel (see normalise_single_product).
    assert row.component in sb.collect_node_names(st)


@needs_occt
def test_net_volume_counts_the_same_located_solid_once():
    """The same body reached twice inside one shape is one body; the same body
    at another place is another. Orientation is not identity."""
    box = _box()
    shape = _compound(box, box, box.Reversed(), _moved(box, 100.0))
    vr = sb.net_volume_cm3(shape, "mm")
    assert vr.cm3 == pytest.approx(15.0, rel=1e-6)
    assert vr.n_solids == 2
    assert vr.n_duplicates == 2

    assert sb._free_shape_class(box) == "solid"
    assert sb._free_shape_class(_face_of(box)) == "surface"
    assert sb._free_shape_class(_compound(*_edges_of(box))) == "wireframe"
    assert sb._free_shape_class(_compound(box)) == "solid"


@needs_occt
def test_nist_ctc_04_yields_one_part_named_after_the_product():
    """A single-product AP242-style file that carries a body and reference
    geometry: one part, the product's name, one volume, and a note naming what
    was given no volume. The file is tracked, so a missing file is a checkout bug —
    never a skip."""
    assert os.path.exists(_NIST_SINGLE_PRODUCT), "tracked sample model missing from the checkout"
    unit, _source = sb.resolve_unit(_NIST_SINGLE_PRODUCT, sb.AUTO_UNIT)

    rows, rollup, _table = sb.extract_bom(
        _NIST_SINGLE_PRODUCT, unit=unit, density_file=DENSITY_FILE
    )

    assert len(rows) == 1, [(r.component, r.level, r.net_volume_cm3) for r in rows]
    (row,) = rows
    assert row.component == _NIST_SINGLE_PRODUCT_NAME
    assert row.level == 0
    # Measured on the real kernel: the body's volume, mm declared.
    assert row.net_volume_cm3 == pytest.approx(17519.08770136794, rel=1e-6)
    reference = [n for n in row.notes if n.startswith("reference_geometry_ignored:")]
    assert len(reference) == 1
    # Not "it names a particular surface". How many free shapes the reader
    # exposes for this file is the kernel's business, and pinning it here pins
    # a reader detail as if it were a promise. What IS promised is that the
    # sentence cannot contradict itself.
    _assert_note_is_self_consistent(reference[0])
    assert list(rollup) == [_NIST_SINGLE_PRODUCT_NAME]
    assert rollup[_NIST_SINGLE_PRODUCT_NAME]["is_assembly"] is False


@needs_occt
def test_nist_ctc_04_glb_nodes_are_the_bom_name(tmp_path):
    assert os.path.exists(_NIST_SINGLE_PRODUCT), "tracked sample model missing from the checkout"
    unit, _source = sb.resolve_unit(_NIST_SINGLE_PRODUCT, sb.AUTO_UNIT)
    glb = tmp_path / "ctc04.glb"
    names = sb.export_glb_from_step(_NIST_SINGLE_PRODUCT, str(glb), unit=unit)
    assert _NIST_SINGLE_PRODUCT_NAME in names
    assert glb.read_bytes()[:4] == b"glTF"
    # The documented limit, pinned as a fact: the reference surface keeps its
    # label (the kernel names that node SHELL), so a 3D view still draws it in the base material
    # with no BOM row claiming it. Removing those labels is what segfaulted the kernel, so this
    # list shrinking is a warning sign, not an improvement.
    assert "SHELL" in names


@needs_occt
def test_nist_ctc_04_under_a_basis_keeps_one_row():
    """The pass sits after the basis identity load: a basis rescales the one
    part, it does not bring the extra rows back."""
    assert os.path.exists(_NIST_SINGLE_PRODUCT), "tracked sample model missing from the checkout"
    unit, _source = sb.resolve_unit(_NIST_SINGLE_PRODUCT, sb.AUTO_UNIT)
    rows, _rollup, _table = sb.extract_bom(
        _NIST_SINGLE_PRODUCT, unit=unit, density_file=DENSITY_FILE
    )
    rows_cm, _rollup, _table = sb.extract_bom(
        _NIST_SINGLE_PRODUCT, unit=unit, density_file=DENSITY_FILE, basis="cm"
    )
    assert [r.component for r in rows_cm] == [_NIST_SINGLE_PRODUCT_NAME]
    # Read as cm the same coordinates are (1 / declared-unit-in-cm)^3 larger.
    factor = (1.0 / sb.LINEAR_TO_CM[unit]) ** 3
    assert rows_cm[0].net_volume_cm3 == pytest.approx(rows[0].net_volume_cm3 * factor, rel=1e-6)


def _top_level_volume_in_fresh_process(tmp_path, *unit_args):
    """Run the CLI the way a service would — one new interpreter per file — and
    return the level-0 row's net volume (cm3)."""
    out = tmp_path / "bom.csv"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "step2forge.step_bom",
            _INCH_DECLARED_MODEL,
            *unit_args,
            "-o",
            str(out),
            "--quiet",
        ],
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert proc.returncode == 0, proc.stderr
    with open(out, newline="") as fh:
        top = [r for r in csv.DictReader(fh) if r["Level"] == "0"]
    assert len(top) == 1
    return float(top[0]["Net volume (cm3)"])


@needs_occt
@needs_model(MODELS / "flat_blank_plate_in.step")
@pytest.mark.parametrize(
    "unit_args",
    [("--unit", u) for u in ("auto", "mm", "cm", "m", "in", "ft")] + [("--basis", "in")],
    ids=lambda args: " ".join(args),
)
def test_import_unit_override_actually_reaches_occt(tmp_path, unit_args):
    """The override must apply in a fresh process, not be silently dropped.

    The STEP statics are registered when the first STEP reader is constructed,
    not at import (pythonocc-core 7.8.1.1, conda-forge). Setting
    "xstep.cascade.unit" before that returns False and is discarded, leaving
    OCCT's default MM: invisible on an mm extraction, enormous on any other —
    the geometry stays in millimetres while volume_to_cm3 converts from the
    requested unit. Inch is (2.54/0.1)**3 = 25.4**3 = 16387x too large
    (about 396,000 cm3 against the true 24.178); cm 1000x, ft ~2.8e7x, m 1e9x.
    Not 16.4x — that is the *other* unit error, inch geometry read as
    millimetres. ``auto`` resolves this
    inch-declared file to ``in``, and ``--basis in`` identity-loads it
    at ``in`` — both paths a caller of the service takes.

    Every request to the service hits this through ``--unit auto`` in a new
    interpreter. In-process the bug is masked as soon as any earlier test has
    constructed a reader — which is how the previous in-process version of
    this guard passed in the full suite and failed when run alone. So it runs
    the CLI in a subprocess, where nothing has warmed OCCT up.
    """
    assert _top_level_volume_in_fresh_process(tmp_path, *unit_args) == pytest.approx(
        _INCH_PLATE_CM3, rel=1e-6
    )


class _FakeStatics:
    """Stands in for OCCT's Interface_Static: the refusal branch cannot be
    produced on demand from the real kernel once a reader exists."""

    def __init__(self, accepts, reads_back):
        self._accepts = accepts
        self._reads_back = reads_back

    def SetCVal(self, name, value):  # noqa: N802 — OCCT's spelling
        return self._accepts

    def CVal(self, name):  # noqa: N802 — OCCT's spelling
        return self._reads_back


@pytest.mark.parametrize(
    "accepts, reads_back",
    [(False, "MM"), (True, "MM"), (False, "INCH")],
    ids=["refused", "accepted-but-not-applied", "refused-but-reads-target"],
)
def test_set_import_unit_raises_unless_the_target_took(monkeypatch, accepts, reads_back):
    monkeypatch.setattr(sb, "Interface_Static", _FakeStatics(accepts, reads_back))
    with pytest.raises(sb.ImportUnitError, match="INCH"):
        sb.set_import_unit("in")


def test_set_import_unit_passes_when_the_target_took(monkeypatch):
    monkeypatch.setattr(sb, "Interface_Static", _FakeStatics(True, "INCH"))
    sb.set_import_unit("in")  # no raise


# --------------------------------------------------------------------------- #
# Integration: geometry signals on the real kernel
# --------------------------------------------------------------------------- #
@needs_occt
def test_geometry_signals_on_known_primitives():
    """Exact-geometry ground truth: a plate, a drilled plate, a shaft, a tube.

    These pin the deterministic values (B-rep properties are exact, not
    tessellated) so a regression in unit handling, concavity or grouping shows
    up as numbers, not vibes.
    """
    import math

    from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pnt

    # --- solid 40 x 30 x 5 mm plate -------------------------------------- #
    plate = BRepPrimAPI_MakeBox(40.0, 30.0, 5.0).Shape()
    volume = sb.net_volume_cm3(plate, "mm").cm3
    g = sb.measure_geometry(plate, "mm", volume)
    area_cm2 = 2 * (40 * 30 + 40 * 5 + 30 * 5) / 100.0  # 31 cm2
    assert g["bbox_cm"] == pytest.approx([4.0, 3.0, 0.5], abs=1e-5)
    assert g["fill_ratio"] == pytest.approx(1.0, rel=1e-5)
    assert g["surface_area_cm2"] == pytest.approx(area_cm2, rel=1e-6)
    assert g["sa_to_vol"] == pytest.approx(area_cm2 / 6.0, rel=1e-6)
    assert g["face_type_histogram"]["plane"] == 6
    assert g["face_type_histogram"]["cylinder"] == 0
    assert g["hole_count"] == 0
    assert g["est_thickness_cm"] == pytest.approx(2 * 6.0 / area_cm2, rel=1e-6)
    assert g["uniform_thickness"] is True  # a flat plate is the true positive
    assert g["cut_length_cm"] == pytest.approx(14.0, abs=1e-6)  # 2 x (40 + 30) mm
    assert g["notes"] == []
    # The thesis in two lines: the largest planar
    # face is the 40 x 30 mm side, so the measured wall is the real 5 mm — while
    # the slab estimate above reads 3.87 mm, 23% light, on the SAME solid.
    assert g["flat_face_area_cm2"] == pytest.approx(12.0, rel=1e-6)
    assert g["blank_thickness_cm"] == pytest.approx(0.5, rel=1e-9)
    assert g["est_thickness_cm"] < 0.4

    # --- the same plate with a 6 mm bore drilled through ------------------ #
    bore = BRepPrimAPI_MakeCylinder(
        gp_Ax2(gp_Pnt(20.0, 15.0, -1.0), gp_Dir(0.0, 0.0, 1.0)), 3.0, 7.0
    ).Shape()
    drilled = BRepAlgoAPI_Cut(plate, bore).Shape()
    volume = sb.net_volume_cm3(drilled, "mm").cm3
    g = sb.measure_geometry(drilled, "mm", volume)
    expected_fill = (6.0 - math.pi * 0.3**2 * 0.5) / 6.0
    assert g["hole_count"] == 1  # however many faces OCCT split the bore into
    assert g["face_type_histogram"]["cylinder"] >= 1
    assert g["fill_ratio"] == pytest.approx(expected_fill, rel=1e-4)
    # The bore's wire belongs to the largest face: contour plus hole, 140 + 6π mm.
    assert g["cut_length_cm"] == pytest.approx((140.0 + 6.0 * math.pi) / 10.0, rel=1e-6)
    # The bore is missing from the face's area and from the volume alike, so the
    # quotient does not move: still exactly 5 mm. This is the property the slab
    # model lacks — drilling the same plate drags 2V/A DOWN, because the bore
    # adds wall area to the denominator while removing volume from the numerator.
    assert g["flat_face_area_cm2"] == pytest.approx(12.0 - math.pi * 0.3**2, rel=1e-4)
    assert g["blank_thickness_cm"] == pytest.approx(0.5, rel=1e-4)
    assert g["est_thickness_cm"] < 2 * 6.0 / 31.0  # the undrilled plate's estimate

    # --- a solid shaft: its cylinder face is convex, so NOT a hole -------- #
    shaft = BRepPrimAPI_MakeCylinder(5.0, 50.0).Shape()
    volume = sb.net_volume_cm3(shaft, "mm").cm3
    g = sb.measure_geometry(shaft, "mm", volume)
    assert g["face_type_histogram"]["cylinder"] == 1
    assert g["face_type_histogram"]["plane"] == 2
    assert g["hole_count"] == 0
    assert g["fill_ratio"] == pytest.approx(math.pi / 4.0, rel=1e-4)  # circle in square
    assert g["cut_length_cm"] == pytest.approx(math.pi, rel=1e-6)  # an end cap: 2π x 5 mm
    # The only planar faces are the end caps, so the quotient is the shaft's
    # LENGTH — 5 cm, ten times outside sheet gauge. The slab model calls the
    # same shaft a 4.55 mm "wall" and lands it comfortably INSIDE it. This one
    # number is why the router can stop leaning on a breadth ratio to reject rods.
    assert g["flat_face_area_cm2"] == pytest.approx(math.pi * 0.5**2, rel=1e-6)
    assert g["blank_thickness_cm"] == pytest.approx(5.0, rel=1e-6)
    assert 0.04 <= g["est_thickness_cm"] <= 0.6  # inside 0.4-6.0 mm sheet gauge

    # --- a thin-walled tube: 1 mm wall reads back from the slab model ----- #
    outer = BRepPrimAPI_MakeCylinder(10.0, 100.0).Shape()
    inner = BRepPrimAPI_MakeCylinder(9.0, 100.0).Shape()
    tube = BRepAlgoAPI_Cut(outer, inner).Shape()
    volume = sb.net_volume_cm3(tube, "mm").cm3
    g = sb.measure_geometry(tube, "mm", volume)
    tube_volume = math.pi * (1.0**2 - 0.9**2) * 10.0  # cm3
    tube_area = 2 * math.pi * (1.0 + 0.9) * 10.0 + 2 * math.pi * (1.0**2 - 0.9**2)
    assert g["hole_count"] == 1  # the inner bore
    assert g["est_thickness_cm"] == pytest.approx(2 * tube_volume / tube_area, rel=1e-4)
    assert g["est_thickness_cm"] == pytest.approx(0.1, abs=0.005)  # ~the real 1 mm wall
    assert g["uniform_thickness"] is True
    # An annular end face bounds outer AND inner edge: 2π(10 + 9) mm. Pinned so
    # the double edge of a rim is a documented fact, not a surprise downstream.
    assert g["cut_length_cm"] == pytest.approx(2 * math.pi * (1.0 + 0.9), rel=1e-6)
    # Same story as the shaft, and the one that matters most: a thin-walled tube
    # is the case the module docstring calls its known false positive, because it
    # IS genuinely thin-walled by 2V/A. Measured against its own annular end face
    # the quotient is the tube's LENGTH, 10 cm — so the wall a caller gets can
    # no longer be confused with the 1 mm one the slab model reports.
    assert g["flat_face_area_cm2"] == pytest.approx(math.pi * (1.0**2 - 0.9**2), rel=1e-4)
    assert g["blank_thickness_cm"] == pytest.approx(10.0, rel=1e-4)


@needs_occt
def test_cut_length_is_null_without_a_planar_face():
    """A turned or spherical part has no flat face to cut from: the signals are
    absent, not zero, and their absence is not a failure — no note.

    All three ride on the same face, so they go together; there is no state
    where a caller gets an area without the length, or a wall without either.
    """
    from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeSphere

    sphere = BRepPrimAPI_MakeSphere(5.0).Shape()
    g = sb.measure_geometry(sphere, "mm", sb.net_volume_cm3(sphere, "mm").cm3)
    assert g["cut_length_cm"] is None
    assert g["flat_face_area_cm2"] is None
    assert g["blank_thickness_cm"] is None
    assert g["notes"] == []


@needs_occt
def test_integration_geometry_in_extracted_rows(tmp_path):
    """extract_bom carries the signals end-to-end through a real STEP file."""
    from step2forge.samples import make_sample_step

    step_path = str(tmp_path / "widget.step")
    make_sample_step.build(step_path)
    rows, _rollup, _table = sb.extract_bom(step_path, unit="mm", density_file=DENSITY_FILE)

    plate = _row(rows, "Plate", "Bracket")  # 50 x 30 x 5 mm box
    g = plate.geometry
    assert g["bbox_cm"] == pytest.approx([5.0, 3.0, 0.5], abs=1e-4)
    assert g["fill_ratio"] == pytest.approx(1.0, rel=1e-4)
    assert g["face_type_histogram"]["plane"] == 6
    assert g["hole_count"] == 0
    assert g["cut_length_cm"] == pytest.approx(16.0, rel=1e-6)  # 2 x (50 + 30) mm
    # 50 x 30 mm face = 15 cm2; 7.5 cm3 / 15 cm2 = the real 5 mm wall. A mm2/cm2
    # slip would read 1500 for the area and 0.005 for the wall.
    assert g["flat_face_area_cm2"] == pytest.approx(15.0, rel=1e-6)
    assert g["blank_thickness_cm"] == pytest.approx(0.5, rel=1e-6)
    assert g["notes"] == []

    # Assemblies roll volume/mass up but carry no geometry signals.
    assert _row(rows, "Widget", "").geometry is None
    assert _row(rows, "Bracket", "Widget").geometry is None

    # The shell-only part still measures area/bbox; volume-derived stay null.
    skin = _row(rows, "Gasket_Skin", "Widget")
    # first_face_shell takes OCCT's *first* face of the 50x30x1 box, which is a
    # 30x1 side face (0.3 cm2), not the 50x30 top. The exact value matters: a
    # mm2/cm2 slip would read 30 here, so this doubles as a unit-basis guard.
    assert skin.geometry["surface_area_cm2"] == pytest.approx(0.3, rel=1e-4)
    assert skin.geometry["fill_ratio"] is None
    assert skin.geometry["est_thickness_cm"] is None
    # The same 30 x 1 face bounds the cut length: 62 mm. A mm slip reads 62 here.
    assert skin.geometry["cut_length_cm"] == pytest.approx(6.2, rel=1e-4)
    # ...and is the only planar face, so the area is measurable while the wall
    # derived from it is not: a shell has no volume to divide.
    assert skin.geometry["flat_face_area_cm2"] == pytest.approx(0.3, rel=1e-4)
    assert skin.geometry["blank_thickness_cm"] is None


@needs_occt
@needs_model(MODELS / "flat_blank_plate_in.step")
def test_unit_flag_does_not_change_geometry_signals():
    """Same invariance the volume test pins, for the geometry signals: the import
    target must not move a linear measurement on an inch-declared model."""
    mm_rows, _r, _t = sb.extract_bom(_INCH_DECLARED_MODEL, unit="mm", density_file=DENSITY_FILE)
    in_rows, _r, _t = sb.extract_bom(_INCH_DECLARED_MODEL, unit="in", density_file=DENSITY_FILE)

    compared = 0
    for mm_row, in_row in zip(mm_rows, in_rows, strict=True):
        assert mm_row.component == in_row.component
        if mm_row.geometry is None or mm_row.geometry["bbox_cm"] is None:
            continue
        assert in_row.geometry["bbox_cm"] == pytest.approx(
            mm_row.geometry["bbox_cm"], rel=1e-6, abs=1e-6
        ), mm_row.component
        # abs=1e-6 cm: on this 0.3175 cm thick plate the two reads differ by
        # 4.9e-7 cm (1.5e-6 relative) in the thickness extent, the fixed gap OCCT
        # pads onto a bounding box; rel=1e-6 alone fails, 1e-6 cm absolute passes.
        assert in_row.geometry["surface_area_cm2"] == pytest.approx(
            mm_row.geometry["surface_area_cm2"], rel=1e-6
        ), mm_row.component
        assert in_row.geometry["hole_count"] == mm_row.geometry["hole_count"], mm_row.component
        for key in ("cut_length_cm", "flat_face_area_cm2", "blank_thickness_cm"):
            if mm_row.geometry[key] is None:
                assert in_row.geometry[key] is None, (mm_row.component, key)
            else:
                assert in_row.geometry[key] == pytest.approx(mm_row.geometry[key], rel=1e-6), (
                    mm_row.component,
                    key,
                )
        compared += 1
    assert compared > 0, "no geometry-bearing rows compared"


@needs_occt
def test_products_without_solids_extract_to_zero_volume(tmp_path):
    from step2forge.samples.make_defect_fixtures import make_products_only_step

    path = make_products_only_step(tmp_path)
    bom = sb.extract_bom(str(path))
    rows = bom[0]
    assert rows, "the product tree is still reported"
    assert all((r.net_volume_cm3 or 0) == 0 for r in rows)
