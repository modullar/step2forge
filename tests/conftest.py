"""pytest bootstrap.

Most tests exercise the step_bom logic (the assembly walk, quantities, rollup,
volume/mass math) WITHOUT needing OCCT installed. To allow `import step2forge.step_bom`
(which imports pythonocc at module top) on a machine with no OCCT, we install
minimal stub OCC modules *only when the real bindings are absent*.

If real pythonocc-core IS present, we leave it alone so the integration test
can run against it.
"""

import sys
import types

# The exact symbols step_bom imports at module top-level.
_STUB_SYMBOLS = {
    "OCC.Core.STEPCAFControl": {"STEPCAFControl_Reader": object},
    "OCC.Core.IFSelect": {"IFSelect_RetDone": 1},
    "OCC.Core.TDocStd": {"TDocStd_Document": object},
    "OCC.Core.TCollection": {
        "TCollection_ExtendedString": object,
        "TCollection_AsciiString": object,
    },
    "OCC.Core.TDF": {"TDF_LabelSequence": object, "TDF_Label": object},
    "OCC.Core.TDataStd": {"TDataStd_Name": object},
    "OCC.Core.GProp": {"GProp_GProps": object},
    "OCC.Core.TopExp": {"TopExp_Explorer": object},
    "OCC.Core.TopAbs": {
        "TopAbs_SOLID": 1,
        "TopAbs_SHELL": 2,
        "TopAbs_FACE": 3,
        "TopAbs_FORWARD": 0,
        "TopAbs_REVERSED": 1,
    },
    "OCC.Core.Interface": {"Interface_Static": object},
    # Geometry signals. Enum values are arbitrary but distinct —
    # step_bom only ever compares/maps them, never does arithmetic on them.
    "OCC.Core.Bnd": {"Bnd_Box": object},
    "OCC.Core.BRepAdaptor": {"BRepAdaptor_Surface": object},
    "OCC.Core.GeomAbs": {
        "GeomAbs_Plane": 0,
        "GeomAbs_Cylinder": 1,
        "GeomAbs_Cone": 2,
        "GeomAbs_Sphere": 3,
        "GeomAbs_Torus": 4,
        "GeomAbs_BezierSurface": 5,
        "GeomAbs_BSplineSurface": 6,
    },
}


def _install_stubs():
    occ = sys.modules.setdefault("OCC", types.ModuleType("OCC"))
    occ.__stub__ = True
    core = sys.modules.setdefault("OCC.Core", types.ModuleType("OCC.Core"))
    core.__stub__ = True
    occ.Core = core
    for modname, symbols in _STUB_SYMBOLS.items():
        mod = types.ModuleType(modname)
        mod.__stub__ = True
        for name, value in symbols.items():
            setattr(mod, name, value)
        sys.modules[modname] = mod


try:
    import OCC.Core.STEPCAFControl  # noqa: F401  (real bindings present?)
except Exception:
    _install_stubs()
