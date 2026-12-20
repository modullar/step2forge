"""Writing STEP files out of OCCT (the generated sample and test models).

Three things every write in this repo has to get right, each learned the hard
way:

* **The write statics are process-global.** ``write.step.unit`` and
  ``write.step.schema`` are OCCT statics, not writer options, so a write that
  changes them must put them back (``step_write_settings``).
* **The 7.8.1 writer labels units without converting them.**
  ``STEPCAFControl_Writer`` converts coordinates from the document's length
  unit to millimetres and then only *labels* them with ``write.step.unit``, so
  an INCH write of an inch model reads back 25.4**3 = 16387x too large
  by a pythonocc 7.8.1 round trip. Telling the document its numbers are
  already millimetres makes that conversion the identity, so the file carries
  the model's own numbers under its own declared unit (``write_step``).
* **The bytes must be a function of the geometry.** OCCT stamps the wall clock
  into ``FILE_NAME`` and, for AP203, into ``LOCAL_TIME``/``CALENDAR_DATE``;
  ``normalise_timestamps`` pins them so two writes of one model hash the same.

Pure Python at import: OCC is imported inside the functions that need it, so
the stub lane can test the text helpers without a kernel.
"""

from __future__ import annotations

import hashlib
import re
from contextlib import contextmanager
from pathlib import Path

FIXED_TIMESTAMP = "1970-01-01T00:00:00"

# FILE_SCHEMA head token -> the write.step.schema value that writes it back.
# OCCT writes AP203 ed1, AP214 and AP242DIS only, so an AP203e2 input
# (``AP203_CONFIGURATION_CONTROLLED_3D_DESIGN_OF_MECHANICAL_PARTS_AND_ASSEMBLIES_MIM_LF``)
# is written as AP214, its nearest neighbour, and the schema line changes.
_SCHEMA_TOKEN = {"AUTOMOTIVE_DESIGN": "AP214IS", "CONFIG_CONTROL_DESIGN": "AP203"}
_SCHEMA_PREFIX_TOKEN = (("AP242", "AP242DIS"),)
DEFAULT_SCHEMA_TOKEN = "AP214IS"

_FILE_SCHEMA = re.compile(r"FILE_SCHEMA\s*\(\s*\(\s*'([^']+)'")
_FILE_NAME_STAMP = re.compile(r"(FILE_NAME\('[^']*',\s*)'[^']*'")
_LOCAL_TIME = re.compile(r"LOCAL_TIME\(\s*\d+\s*,\s*\d+\s*,")
_CALENDAR_DATE = re.compile(r"CALENDAR_DATE\(\s*\d+\s*,\s*\d+\s*,\s*\d+\s*\)")


def file_schema(text: str) -> str | None:
    """The first FILE_SCHEMA name, upper-cased head token, or None."""
    m = _FILE_SCHEMA.search(text)
    return m.group(1).split()[0].upper() if m else None


def schema_token(schema: str | None) -> str:
    """The ``write.step.schema`` value that writes ``schema`` back (or its
    nearest neighbour OCCT can write)."""
    if schema in _SCHEMA_TOKEN:
        return _SCHEMA_TOKEN[schema]
    for prefix, token in _SCHEMA_PREFIX_TOKEN:
        if (schema or "").startswith(prefix):
            return token
    return DEFAULT_SCHEMA_TOKEN


def normalise_timestamps(text: str) -> tuple[str, int]:
    """Pin every wall-clock stamp OCCT writes. Returns (text, FILE_NAME hits).

    The FILE_NAME timestamp moves on every write; AP203 (CONFIG_CONTROL_DESIGN)
    also stamps approval ``LOCAL_TIME``/``CALENDAR_DATE`` entities, without
    which made the file's hash move minute to minute.
    """
    text, n = _FILE_NAME_STAMP.subn(rf"\g<1>'{FIXED_TIMESTAMP}'", text, count=1)
    text = _LOCAL_TIME.sub("LOCAL_TIME(0,0,", text)
    text = _CALENDAR_DATE.sub("CALENDAR_DATE(1970,1,1)", text)
    return text, n


def _set_cval(name: str, value: str) -> None:
    """pythonocc exposes OCCT statics unsuffixed; other bindings suffix them
    `_s`. Accept either, the way the tests read them back."""
    from OCC.Core.Interface import Interface_Static

    setter = getattr(Interface_Static, "SetCVal", None) or Interface_Static.SetCVal_s
    setter(name, value)


def _get_cval(name: str) -> str:
    from OCC.Core.Interface import Interface_Static

    getter = getattr(Interface_Static, "CVal", None) or Interface_Static.CVal_s
    return getter(name)


@contextmanager
def step_write_settings(unit: str, schema: str):
    """Set OCCT's write statics, and put them back.

    These are **process-global mutable state**, not writer options, and leaving
    them changed is a real bug rather than untidiness. Measured: writing the
    INCH fixture inside a pytest process left `write.step.unit` on INCH, so
    `make_sample_step` — which pins the *read* target and says
    nothing about the write one — emitted its millimetre sample in inches. Two
    unrelated tests then read it back 25.4x and 25.4**3 = 16387x out (bbox
    [127.0, 76.2, 12.7] for a 50x30x5 mm box; a bolt at 655.48 cm3 against
    0.04). That is precisely the unit-basis error the real-kernel tests exist to
    catch, introduced by the fixture generator itself.
    """
    previous = {k: _get_cval(k) for k in ("write.step.unit", "write.step.schema")}
    _set_cval("write.step.unit", unit)
    _set_cval("write.step.schema", schema)
    try:
        yield
    finally:
        for key, value in previous.items():
            _set_cval(key, value)


def write_step(doc, path: str | Path, unit_token: str, schema: str) -> str:
    """Write an XCAF document whose coordinates are in ``unit_token`` units,
    declaring that unit, then pin its timestamps. Returns the file's sha256.

    The document's length unit is set to millimetres first so the writer's
    unit conversion is the identity (module docstring). Raises RuntimeError on
    a failed transfer or write.
    """
    from OCC.Core.IFSelect import IFSelect_RetDone
    from OCC.Core.STEPCAFControl import STEPCAFControl_Writer
    from OCC.Core.STEPControl import STEPControl_AsIs
    from OCC.Core.XCAFDoc import XCAFDoc_DocumentTool

    XCAFDoc_DocumentTool.SetLengthUnit(doc, 0.001)
    with step_write_settings(unit_token, schema):
        writer = STEPCAFControl_Writer()
        writer.SetNameMode(True)
        writer.SetColorMode(True)
        writer.SetLayerMode(True)
        if not writer.Transfer(doc, STEPControl_AsIs):
            raise RuntimeError("STEPCAFControl_Writer.Transfer failed")
        status = writer.Write(str(path))
    # RetDone is 1, not 0 — IFSelect_ReturnStatus starts at RetVoid.
    if status != IFSelect_RetDone:
        raise RuntimeError(f"STEP write status {status}")
    out = Path(path)
    text, n = normalise_timestamps(out.read_text(encoding="latin-1"))
    if n != 1:
        raise RuntimeError("could not normalise the FILE_NAME timestamp")
    out.write_text(text, encoding="latin-1")
    return hashlib.sha256(text.encode("latin-1")).hexdigest()
