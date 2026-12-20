"""Shared skip marks for tests that need the real OpenCASCADE kernel.

Tests marked with `needs_occt` run only where pythonocc-core is installed
(the conda environment in environment.yml). On a plain Python install,
conftest.py substitutes stub bindings so the pure-logic tests still import
and run, and these tests skip with the reasons below.
"""

from __future__ import annotations

from pathlib import Path

import OCC.Core.STEPCAFControl as _occ_probe  # real OCCT, or the conftest stub
import pytest

# conftest's stub marks itself, so "the module imported" is not the same
# question as "OCCT is here".
OCCT_AVAILABLE = not getattr(_occ_probe, "__stub__", False)

MODELS = Path(__file__).resolve().parents[1] / "models"
# NIST Complex Test Case 1: one part, 139 faces, 92 of them flat.
NIST_CTC_01 = MODELS / "nist_ctc_01_asme1_rd.stp"

needs_occt = pytest.mark.skipif(not OCCT_AVAILABLE, reason="pythonocc-core (OCCT) not installed")


def needs_model(*paths: Path):
    return pytest.mark.skipif(not all(p.exists() for p in paths), reason="sample model not present")


def first_leaf_detection(path: Path):
    """The model and the feature detection of its first leaf, healed first.

    Opens ``path`` with the unit read from the file, repairs the first leaf the
    way every feature read does, and returns ``(model, detected)``.
    """
    from step2forge import features, heal
    from step2forge.leaves import open_model

    model = open_model(str(path), "auto", None)
    leaf = model.leaves[0]
    solid, _level, _drift = heal.heal_leaf(model.shape_tool.GetShape(leaf.label))
    return model, features.detect(solid, model.unit_cm)[1]
