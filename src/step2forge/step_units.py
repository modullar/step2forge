#!/usr/bin/env python3
"""Declared length-unit detection for STEP files — pure text, no OCCT.

Kept out of ``step_bom`` proper so it can be imported and tested *without* the
pythonocc bindings: reading the declared unit is a scan of the DATA section,
not a geometry operation. ``step_bom`` re-exports ``detect_step_unit`` so the
CLI, the tests and the HTTP service all share one implementation.

Why this matters: an inch-exported STEP read as millimetres is wrong by
2.54³ ≈ 16.4x in volume, and only the upper implausible-geometry tripwire would
catch it. When the file declares nothing we still assume mm — but we say so,
and the assumption travels with the extraction as ``unit_source``.

**Counting unit entities is not enough.** A STEP file *defines* several units
and *uses* one. SolidWorks exports define both

    #4106=(LENGTH_UNIT()NAMED_UNIT(*)SI_UNIT(.MILLI.,.METRE.));
    #4108=(CONVERSION_BASED_UNIT('INCH',#4107)LENGTH_UNIT()NAMED_UNIT(#4105));

in equal numbers — the millimetre entity exists only as the SI base the inch
conversion is expressed against. The unit that governs geometry is the one the
representation context points at:

    #4115=(GEOMETRIC_REPRESENTATION_CONTEXT(3)…
           GLOBAL_UNIT_ASSIGNED_CONTEXT((#4108,#4112,#4113))…);

so resolution follows that reference and falls back to counting only when a
file carries no unit-assigned context at all.

**One context is not enough either.** A file can carry several
unit-assigned contexts: a placeholder ``SHAPE_REPRESENTATION('None',...)`` on
an inch context beside the ``ADVANCED_BREP_SHAPE_REPRESENTATION`` the actual
body hangs off on a millimetre one (NIST's ``nist_ftc_07`` is the pattern). The
first version of this detector counted contexts and broke a 1–1 tie
*alphabetically* — ``in`` before ``mm`` — which is not a rule, it is a coin
that always lands the same way. The unit that governs the geometry is the one
the geometry's representation points at, so resolution now walks the
``*_SHAPE_REPRESENTATION`` entities in tiers: the solid representations decide
first (majority, the first in file order breaking a tie — the first body's
context is at least a reason), then surface ones, which hold the reference
geometry a BOM gives no volume and must never outvote the body that has one;
placement-only representations decide when there is no geometry at all;
contexts alone decide when no representation names one; and a tie anywhere
below the geometry class answers ``None`` — assumed mm, said out loud — rather
than a guess dressed as a detection.
"""

from __future__ import annotations

import re
import time

# The units step_bom can convert from. Anything else resolves to None, which
# the caller surfaces as an assumption rather than a silent wrong basis.
SUPPORTED_UNITS = ("mm", "cm", "m", "in", "ft")

# SI_UNIT(<prefix>,.METRE.) — '$' is "no prefix", i.e. plain metres.
_SI_PREFIX_TO_UNIT = {
    "$": "m",
    ".CENTI.": "cm",
    ".MILLI.": "mm",
}

# CONVERSION_BASED_UNIT('<name>',…) — the name is free text in practice, so
# match on the normalised (upper, non-alphabetic stripped) form.
_CONVERSION_NAME_TO_UNIT = {
    "INCH": "in",
    "INCHES": "in",
    "FOOT": "ft",
    "FEET": "ft",
    "MILLIMETRE": "mm",
    "MILLIMETER": "mm",
    "CENTIMETRE": "cm",
    "CENTIMETER": "cm",
    "METRE": "m",
    "METER": "m",
}

_SI_LENGTH_RE = re.compile(r"SI_UNIT\s*\(\s*(\$|\.[A-Z]+\.)\s*,\s*\.METRE\.\s*\)")
_CONVERSION_RE = re.compile(r"CONVERSION_BASED_UNIT\s*\(\s*'([^']*)'")
_ENTITY_ID_RE = re.compile(r"^\s*#(\d+)\s*=")
_UNIT_CONTEXT_LITERAL = "GLOBAL_UNIT_ASSIGNED_CONTEXT"
_UNIT_CONTEXT_RE = re.compile(r"GLOBAL_UNIT_ASSIGNED_CONTEXT\s*\(\s*\(([^)]*)\)")
_REF_RE = re.compile(r"#(\d+)")
# ``<KIND>SHAPE_REPRESENTATION('name', (items), #context)`` — the entity that
# says which context a representation's items live in. ``_RELATIONSHIP`` and
# ``CONTEXT_DEPENDENT_`` variants have a different argument shape and do not
# match; that is intended, they place nothing.
#
# The lookbehind pins the kind to the start of its run of capitals. Without it
# the search retried ``[A-Z_]*`` from every position inside a long run of
# capitals, which is quadratic: 80 KB of "A" took 15 s. The match found is the
# same, because the leftmost start was always the start of the run.
_SHAPE_REP_RE = re.compile(
    r"(?<![A-Z_])([A-Z_]*SHAPE_REPRESENTATION)\s*\(\s*'[^']*'\s*,\s*\([^)]*\)\s*,\s*#(\d+)\s*\)"
)
# A pattern that ends in ``[^)]*\\)`` scans to the next ')' for every
# occurrence that fails, so a statement made of thousands of failing
# occurrences is quadratic in its length. A real statement holds one or two
# occurrences; at most this many are tried per statement.
_MAX_TRIES = 16


def _find_unit_context(statement: str) -> re.Match[str] | None:
    """The first GLOBAL_UNIT_ASSIGNED_CONTEXT((...)) in a statement, if any of
    its first ``_MAX_TRIES`` occurrences is well formed."""
    pos = -1
    for _ in range(_MAX_TRIES):
        pos = statement.find(_UNIT_CONTEXT_LITERAL, pos + 1)
        if pos < 0:
            return None
        if statement.find(")", pos) < 0:
            # The pattern needs a ')' after the literal. There is none, so
            # this occurrence and every later one fails; stop before
            # rescanning the rest of the statement for each of them.
            return None
        match = _UNIT_CONTEXT_RE.match(statement, pos)
        if match is not None:
            return match
    return None


def _find_shape_rep(statement: str) -> re.Match[str] | None:
    """The first ``<KIND>SHAPE_REPRESENTATION(...)`` in a statement, if any of
    the first ``_MAX_TRIES`` runs of capitals that hold the word is well formed.

    A match starts at the beginning of its run of capitals (``_SHAPE_REP_RE``
    says why), so each candidate is tried once from there.
    """
    tried: set[int] = set()
    pos = -1
    for _ in range(_MAX_TRIES):
        pos = statement.find("SHAPE_REPRESENTATION", pos + 1)
        if pos < 0:
            return None
        start = pos
        while start > 0 and ("A" <= statement[start - 1] <= "Z" or statement[start - 1] == "_"):
            start -= 1
        if start in tried:
            continue
        tried.add(start)
        match = _SHAPE_REP_RE.match(statement, start)
        if match is not None:
            return match
    return None


# Representation kinds whose items ARE the geometry, in two tiers — because a
# BOM does not treat them equally and neither should the unit vote.
#
# A solid representation holds the body that gets a volume. A
# surface one holds a shell or a face: step_products classifies exactly these
# as reference geometry and normalise_single_product gives them no volume. So
# letting a surface outvote a B-rep meant construction geometry could set the
# basis for the body being measured — on the stc_08 shape (one ADVANCED_BREP plus a
# 'Fill.5' surface) a 1–1 tie went to whichever the writer emitted first, and
# the wrong winner is 25.4^3 ~ 16387x out. The body decides; a surface only
# speaks when there is no body.
_SOLID_REP_PREFIXES = ("ADVANCED_BREP_", "FACETED_BREP_")
_SURFACE_REP_PREFIXES = ("MANIFOLD_SURFACE_", "GEOMETRICALLY_BOUNDED_SURFACE_")
# Either tier is "geometry" for the early exit: a file of nothing but surfaces
# must still stop scanning once it has seen enough of them.
_GEOMETRY_REP_PREFIXES = _SOLID_REP_PREFIXES + _SURFACE_REP_PREFIXES


def _rep_tier(kind: str) -> str:
    """``solid`` | ``surface`` | ``placement`` for a representation kind."""
    if kind.startswith(_SOLID_REP_PREFIXES):
        return "solid"
    if kind.startswith(_SURFACE_REP_PREFIXES):
        return "surface"
    return "placement"


# Read the file in slices rather than whole: a 60 MB STEP assembly is a normal
# upload and only the unit declarations are wanted.
_CHUNK_BYTES = 256 * 1024
# Enough contexts and enough bodies to settle a majority without walking a
# large assembly to the end. Both have to be met: NIST's ftc_07 puts its one
# B-rep representation on line 7798 of 7801, after every context.
# One STEP statement may be this long before it is ignored. Every statement
# that declares a unit, a context or a representation is a few hundred bytes
# (a representation lists its items, so 64 KB is thousands of them); a longer
# one is bulk geometry or hostile text. Past the budget the scanner stops
# keeping the statement and skips to the next ';', so memory and regex work
# per statement are bounded and a file with no ';' at all costs one pass.
MAX_STATEMENT_CHARS = 64 * 1024
_MAX_CONTEXTS = 25
_MAX_GEOMETRY_REPS = 25


def unit_from_statement(statement: str) -> str | None:
    """Resolve one STEP statement to a supported unit, or None.

    Only statements that declare a LENGTH_UNIT are considered; an angle or
    solid-angle context using the same SI_UNIT syntax must not answer here.
    """
    if "LENGTH_UNIT" not in statement:
        return None
    conversion = _CONVERSION_RE.search(statement)
    if conversion is not None:
        # A conversion-based length unit names itself; the SI_UNIT it may also
        # mention is the base it converts *from*, not what it is.
        name = "".join(c for c in conversion.group(1).upper() if c.isalpha())
        return _CONVERSION_NAME_TO_UNIT.get(name)
    si = _SI_LENGTH_RE.search(statement)
    if si is not None:
        return _SI_PREFIX_TO_UNIT.get(si.group(1))
    return None


class ScanTimeout(Exception):
    """The scan ran past its time limit (internal: ``detect_step_unit`` turns it into None)."""


def detect_step_unit(step_path: str, *, time_limit_s: float | None = None) -> str | None:
    """The length unit a STEP file's geometry is expressed in, or None.

    Returns one of ``SUPPORTED_UNITS``. None means "not declared, declared in a
    unit this extractor cannot convert from, or declared ambiguously" — in
    every case the caller must fall back to an explicit assumption, never to a
    silent guess.

    ``time_limit_s`` bounds the scan itself: the service runs it in a thread,
    which cannot be cancelled, so the scan checks the clock between slices and
    answers None ("not detected") once the limit has passed.
    """
    try:
        return _detect(step_path, time_limit_s)
    except ScanTimeout:
        return None


def _detect(step_path: str, time_limit_s: float | None) -> str | None:
    # Entity id → unit, for every LENGTH_UNIT entity seen. Context id → the
    # refs it assigns, resolved after the scan so entity order does not matter
    # (writers usually emit units before contexts before representations, but
    # nothing in the standard promises it).
    length_units: dict[str, str] = {}
    defined: dict[str, int] = {}
    context_refs: dict[str, list[str]] = {}
    # (tier, context_id) per representation, in file order; tier is
    # solid | surface | placement — see _rep_tier.
    representations: list[tuple[str, str]] = []
    n_geometry_reps = 0

    for statement in _statements(step_path, time_limit_s=time_limit_s):
        unit = unit_from_statement(statement)
        entity = _ENTITY_ID_RE.match(statement)
        if unit is not None:
            defined[unit] = defined.get(unit, 0) + 1
            if entity is not None:
                length_units[entity.group(1)] = unit
        context = _find_unit_context(statement)
        if context is not None and entity is not None:
            context_refs[entity.group(1)] = _REF_RE.findall(context.group(1))
        rep = _find_shape_rep(statement)
        if rep is not None:
            kind, context_id = rep.group(1), rep.group(2)
            tier = _rep_tier(kind)
            representations.append((tier, context_id))
            if tier != "placement":
                n_geometry_reps += 1
        # Counted as we go rather than re-summed here. Once 25 contexts are
        # seen this condition is tested on every remaining statement, so the
        # old `sum(... for ... in representations)` rescanned a growing list
        # once per statement — quadratic on exactly the big assemblies that
        # reach 25 contexts without reaching 25 geometry reps.
        if len(context_refs) >= _MAX_CONTEXTS and n_geometry_reps >= _MAX_GEOMETRY_REPS:
            break

    context_units: dict[str, str] = {}
    for context_id, refs in context_refs.items():
        for ref in refs:
            assigned = length_units.get(ref)
            if assigned is not None:
                context_units[context_id] = assigned
                break

    def _units_for(tier: str) -> list[str]:
        return [context_units[c] for t, c in representations if t == tier and c in context_units]

    solids = _units_for("solid")
    surfaces = _units_for("surface")
    placement = _units_for("placement")
    # The body first, and only then the reference geometry hanging off it.
    if solids:
        return _majority(solids, tie_break=solids[0])
    if surfaces:
        return _majority(surfaces, tie_break=surfaces[0])
    if placement:
        return _majority(placement)
    if context_units:
        return _majority(list(context_units.values()))
    # No unit-assigned context at all (non-conformant, but readable): what the
    # file defines is all there is to go on.
    return _majority([unit for unit, n in defined.items() for _ in range(n)])


def _majority(units: list[str], *, tie_break: str | None = None) -> str | None:
    """The unit seen most; on a tie, ``tie_break`` if given, else None.

    A tie with no stated tie-break is an ambiguous file, and ambiguity must
    reach the caller as None — the earlier alphabetical tie-break turned an
    unresolved file into a confident ``in``.
    """
    if not units:
        return None
    counts: dict[str, int] = {}
    for unit in units:
        counts[unit] = counts.get(unit, 0) + 1
    best = max(counts.values())
    leaders = [unit for unit, n in counts.items() if n == best]
    if len(leaders) == 1:
        return leaders[0]
    return tie_break


# Text up to the next ';' that is outside a quoted string. Possessive, so it
# never backtracks; it stops at the ';', at the end, or at a quote that opens
# a string the slice does not close.
_QUOTED_RUN = re.compile(r"[^';]*+(?:'[^']*+'[^';]*+)*+")
_NONE = -1  # no boundary in the slice
_UNDECIDED = -2  # too many candidates to settle cheaply: split the slice exactly
_BOUNDARY_TRIES = 64


def _first_boundary(chunk: str, in_string: bool) -> int:
    """Index of the first ';' outside a quoted string, ``_NONE`` or ``_UNDECIDED``."""
    pos = chunk.find(";")
    seen = 0
    inside = in_string
    for _ in range(_BOUNDARY_TRIES):
        if pos < 0:
            return _NONE
        inside ^= chunk.count("'", seen, pos) % 2 == 1
        if not inside:
            return pos
        seen = pos
        pos = chunk.find(";", pos + 1)
    return _UNDECIDED


def _last_boundary(chunk: str, in_string: bool) -> int:
    """Index of the last ';' outside a quoted string (same contract)."""
    pos = chunk.rfind(";")
    if pos < 0:
        return _NONE
    inside = in_string ^ (chunk.count("'", 0, pos) % 2 == 1)
    for _ in range(_BOUNDARY_TRIES):
        if not inside:
            return pos
        prev = chunk.rfind(";", 0, pos)
        if prev < 0:
            return _NONE
        inside ^= chunk.count("'", prev, pos) % 2 == 1
        pos = prev
    return _UNDECIDED


class _Splitter:
    """The state of one scan through a file's statements (see ``iter_statements``)."""

    def __init__(self, keywords: tuple[str, ...], quote_aware: bool) -> None:
        self.keywords = keywords
        self.quote_aware = quote_aware
        self.pieces: list[str] = []
        self.size = 0
        self.skipping = False
        self.in_string = False

    def _has_keyword(self, text: str) -> bool:
        return any(k in text for k in self.keywords)

    def keep(self, text: str) -> None:
        """Extend the open statement; past the budget, stop keeping it."""
        if self.skipping:
            return
        self.size += len(text)
        if self.size > MAX_STATEMENT_CHARS:
            self.pieces, self.skipping = [], True
        else:
            self.pieces.append(text)

    def end(self, extra: str = "") -> str | None:
        """Close the open statement (``extra`` is its last piece, not yet
        kept) and start the next one; the closed one if kept and useful."""
        out = None
        if not self.skipping and self.size + len(extra) <= MAX_STATEMENT_CHARS:
            text = "".join(self.pieces) + extra
            if self._has_keyword(text):
                out = text
        self.pieces, self.size, self.skipping = [], 0, False
        return out

    def exact(self, chunk: str):
        """Every statement in the slice, one by one."""
        if not self.quote_aware:
            for index, part in enumerate(chunk.split(";")):
                if index:  # a ';' came before this part: the statement ended
                    done = self.end()
                    if done is not None:
                        yield done
                self.keep(part)
            return
        yield from self._exact_quoted(chunk)

    def _exact_quoted(self, chunk: str):
        pos, size = 0, len(chunk)
        if self.in_string:  # finish the string the previous slice opened
            close = chunk.find("'")
            if close < 0:
                self.keep(chunk)
                return
            self.keep(chunk[: close + 1])
            self.in_string = False
            pos = close + 1
        while pos < size:
            end = _QUOTED_RUN.match(chunk, pos).end()
            if end < size and chunk[end] == ";":
                self.keep(chunk[pos:end])
                done = self.end()
                if done is not None:
                    yield done
                pos = end + 1
            else:  # the slice ends here, or inside a string it does not close
                self.keep(chunk[pos:])
                self.in_string = end < size
                return

    def skim(self, chunk: str):
        """A slice with no keyword in it: only the statement it closes (which
        may have started earlier) can matter, so find its first and last
        boundary instead of walking the ones between. Returns None when the
        slice has to be split exactly, else a list of statements to yield."""
        if self.quote_aware:
            first = _first_boundary(chunk, self.in_string)
            last = _last_boundary(chunk, self.in_string)
        else:
            first, last = chunk.find(";"), chunk.rfind(";")
            first, last = (first, last) if first >= 0 else (_NONE, _NONE)
        if _UNDECIDED in (first, last):
            return None
        if first == _NONE:
            self.keep(chunk)
            if self.quote_aware:
                self.in_string ^= chunk.count("'") % 2 == 1
            return []
        done = self.end(chunk[:first])
        tail = chunk[last + 1 :]
        self.keep(tail)
        if self.quote_aware:
            self.in_string = tail.count("'") % 2 == 1
        return [done] if done is not None else []


def iter_statements(
    step_path: str,
    keywords: tuple[str, ...],
    *,
    quote_aware: bool = False,
    time_limit_s: float | None = None,
):
    """Yield the ';'-terminated STEP statements that contain one of ``keywords``.

    Read in slices, never holding the file. A slice with no keyword in it is
    not split statement by statement (only its first and last boundary are
    found), so ``;`` repeated for 20 MB costs one pass over each slice, not
    twenty million loop turns. A statement continuing across slices is kept as
    pieces and joined once. One past ``MAX_STATEMENT_CHARS`` is dropped and
    skipped to its ';'.

    ``quote_aware`` ignores a ';' inside a quoted string (a doubled quote
    reads as close-then-open and leaves the state unchanged). Raises
    ``ScanTimeout`` between slices once ``time_limit_s`` has passed.
    """
    deadline = None if time_limit_s is None else time.monotonic() + time_limit_s
    splitter = _Splitter(keywords, quote_aware)
    with open(step_path, encoding="utf-8", errors="replace") as fh:
        while chunk := fh.read(_CHUNK_BYTES):
            if deadline is not None and time.monotonic() > deadline:
                raise ScanTimeout
            skimmed = None if splitter._has_keyword(chunk) else splitter.skim(chunk)
            if skimmed is None:
                yield from splitter.exact(chunk)
            else:
                yield from skimmed
    done = splitter.end()
    if done is not None:
        yield done


_UNIT_KEYWORDS = ("LENGTH_UNIT", _UNIT_CONTEXT_LITERAL, "SHAPE_REPRESENTATION")


def _statements(step_path: str, *, time_limit_s: float | None = None):
    """The statements ``detect_step_unit`` reads: those naming a length unit, a
    unit-assigned context or a shape representation. A quoted name containing
    ';' would split one entity in two, which is harmless here: only unit and
    context entities are inspected and neither carries free text beyond the
    unit name."""
    return iter_statements(step_path, _UNIT_KEYWORDS, time_limit_s=time_limit_s)
