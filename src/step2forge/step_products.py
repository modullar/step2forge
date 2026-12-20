#!/usr/bin/env python3
"""Product structure of a STEP file — pure text, no OCCT.

Kept beside ``step_units`` for the same reason: what a file *says* about its
products is a scan of the DATA section, not a geometry operation, so it can be
read — and tested — without the pythonocc bindings.

Why it exists. A single-product AP242 export (NIST's ``stc_08`` is the case
that reached a user) carries one ``PRODUCT``, one ``PRODUCT_DEFINITION`` and no
``NEXT_ASSEMBLY_USAGE_OCCURRENCE`` at all — but a dozen shape representations:
the B-rep body (``'PartBody'``), a fill surface (``'Fill.5'``), a wireframe
(``'wire'``), and placement compounds hung off shape aspects. OCCT's reader
turns those into several free shapes (or a wrapper assembly it synthesises
itself), names the nameless ones by type — ``SOLID``, ``SHELL``, ``COMPOUND`` —
and the BOM walker listed each as a part: the surface as a purchased part with
no volume, and the compound's interior solid a second time. The extractor now
recognises a single-product file from its text and collapses it to one part
named after the product (``step_bom.normalise_single_product``); this module
is the text half of that, and the home of the two note prefixes a reader can
key on to say what was left out.

The scan stops early: at the second ``PRODUCT`` or the first assembly
occurrence the gate is closed and nothing else here matters, so a 60 MB
assembly costs a few thousand statements, not a full pass.

Names are returned as written in the file: STEP's ``\\X2\\…\\X0\\`` escapes are
left encoded (OCCT decodes them on its side; a product name that needs them is
rare enough that decoding here would be untested code).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .step_units import iter_statements

# What the scan reads: products, assembly occurrences, non-solid representations.
_KEYWORDS = ("PRODUCT", "NEXT_ASSEMBLY_USAGE_OCCURRENCE", "SHAPE_REPRESENTATION")


def _statements(step_path: str):
    """Yield ';'-terminated STEP statements, ignoring a ';' inside a string.

    Deliberately NOT ``step_units._statements``. That one splits on every ';'
    and its docstring licenses the shortcut explicitly — "only LENGTH_UNIT and
    unit-context entities are inspected and neither carries free text beyond
    the unit name". This module reads PRODUCT names and representation names,
    which ARE free text, so the licence does not extend to it:
    ``#12=PRODUCT('P-100','Bracket; rev B',…)`` split at that semicolon leaves
    an unterminated string, ``_PRODUCT_RE`` (which needs a closing quote) does
    not match, ``products`` stays empty, the gate closes — and a single-product
    file silently goes back to listing three rows for one part, with nothing
    said to anyone. The same split truncates a representation name into the
    user-visible note.

    STEP escapes a literal quote by doubling it, and that needs no special
    case here: the pair reads as close-then-open and leaves the scanner in the
    state it started in.

    Only statements that name a keyword the scan reads are built (see
    ``step_units.iter_statements``, which also bounds one statement and keeps
    the scan linear on a file with no ';' or one giant statement).
    """
    return iter_statements(step_path, _KEYWORDS, quote_aware=True)


# The two machine-keyable note prefixes a single-product extraction may carry
# on its part row. A consumer can key on them to tell a reader what was left
# out of the part's volume.
REFERENCE_GEOMETRY_NOTE_PREFIX = "reference_geometry_ignored"
DUPLICATE_GEOMETRY_NOTE_PREFIX = "duplicate_geometry_ignored"
NOTE_PREFIXES: tuple[str, ...] = (
    f"{REFERENCE_GEOMETRY_NOTE_PREFIX}:",
    f"{DUPLICATE_GEOMETRY_NOTE_PREFIX}:",
)

# ``#12=PRODUCT('id','name',…)``, also inside a complex entity ``#12=(PRODUCT(…``.
# Anchored on the ``=`` so PRODUCT_DEFINITION(, PRODUCT_CONTEXT( and the rest of
# the PRODUCT_* family never match.
_PRODUCT_RE = re.compile(r"=\s*(?:\(\s*)?PRODUCT\s*\(\s*'((?:[^']|'')*)'\s*,\s*'((?:[^']|'')*)'")
# A statement is searched at most this many "PRODUCT" occurrences deep. The
# pattern is anchored on the '=' before the word, but a search tries every '='
# of a long statement, and each failing attempt reads a quoted string: a
# 50 KB statement of unclosed ``=PRODUCT('`` costs a second on its own.
_MAX_PRODUCT_TRIES = 16


def _find_product(statement: str) -> re.Match[str] | None:
    """The first ``=PRODUCT('id','name'`` in a statement, if one of its first
    ``_MAX_PRODUCT_TRIES`` occurrences of the word is well formed."""
    pos = -1
    for _ in range(_MAX_PRODUCT_TRIES):
        pos = statement.find("PRODUCT", pos + 1)
        if pos < 0:
            return None
        start = pos
        while start > 0 and (statement[start - 1].isspace() or statement[start - 1] == "("):
            start -= 1
        if start == 0 or statement[start - 1] != "=":
            continue
        match = _PRODUCT_RE.match(statement, start - 1)
        if match is not None:
            return match
    return None


_NAUO_RE = re.compile(r"\bNEXT_ASSEMBLY_USAGE_OCCURRENCE\s*\(")
# Representations whose items are geometry a BOM cannot give a volume: a surface model
# has no volume, a wireframe has no faces. Their names are what the note shows.
_REFERENCE_REP_RE = re.compile(
    r"(MANIFOLD_SURFACE_|GEOMETRICALLY_BOUNDED_SURFACE_|GEOMETRICALLY_BOUNDED_WIREFRAME_"
    r"|EDGE_BASED_WIREFRAME_)SHAPE_REPRESENTATION\s*\(\s*'((?:[^']|'')*)'"
)
_REFERENCE_KIND = {
    "MANIFOLD_SURFACE_": "surface",
    "GEOMETRICALLY_BOUNDED_SURFACE_": "surface",
    "GEOMETRICALLY_BOUNDED_WIREFRAME_": "wireframe",
    "EDGE_BASED_WIREFRAME_": "wireframe",
}


@dataclass(frozen=True)
class ProductScan:
    """What the file says about its products, in file order."""

    products: tuple[tuple[str, str], ...]  # (id, name)
    n_nauo: int  # assembly occurrences seen before the scan stopped
    reference_reps: tuple[tuple[str, str], ...]  # (kind, name) of non-solid representations

    @property
    def is_single_product(self) -> bool:
        """One product and no assembly structure: the gate for the collapse."""
        return len(self.products) == 1 and self.n_nauo == 0

    @property
    def product_name(self) -> str | None:
        """The name the one part should carry — the product's name, else its
        id (CATIA writes the id and leaves the name empty). None when the file
        is not a single product, or names nothing at all."""
        if not self.is_single_product:
            return None
        product_id, name = self.products[0]
        return name.strip() or product_id.strip() or None


def _unescape(text: str) -> str:
    """STEP doubles a quote inside a string."""
    return text.replace("''", "'")


def scan_products(step_path: str) -> ProductScan:
    """Scan the DATA section for products, assembly occurrences and the
    non-solid representations, stopping as soon as the gate is closed."""
    products: list[tuple[str, str]] = []
    n_nauo = 0
    reference_reps: list[tuple[str, str]] = []
    for statement in _statements(step_path):
        product = _find_product(statement)
        if product is not None:
            products.append((_unescape(product.group(1)), _unescape(product.group(2))))
        if _NAUO_RE.search(statement):
            n_nauo += 1
        rep = _REFERENCE_REP_RE.search(statement) if "SHAPE_REPRESENTATION" in statement else None
        if rep is not None:
            reference_reps.append((_REFERENCE_KIND[rep.group(1)], _unescape(rep.group(2))))
        if len(products) > 1 or n_nauo > 0:
            break
    return ProductScan(tuple(products), n_nauo, tuple(reference_reps))


def reference_geometry_note(
    n_ignored: int, classes: list[str], reps: tuple[tuple[str, str], ...]
) -> str:
    """The note for shapes the kernel found and gave no volume.

    The count is the kernel's: what was actually dropped is what the bill of
    materials leaves out, and that is the number the sentence has to carry.

    The names come from the text scan, which is a DIFFERENT source — and the
    two can disagree. The scan reads representations; the kernel reads free
    shapes, and it may fold several representations into one shape or expose
    none for a reader-synthesised placement compound. Printing every scanned
    name beside the kernel's count produced sentences that contradicted
    themselves — "1 non-solid shape ... (surface 'Fill.5', wireframe 'wire')",
    one shape with two names — and the note is shown verbatim to whoever reads
    the bill of materials. Names are therefore used only when there are exactly as many as
    were dropped; otherwise the shapes are described by class, which comes
    from the kernel and so cannot disagree with the count.
    """
    named = [f"{kind} '{name}'" for kind, name in reps if name]
    if named and len(named) == n_ignored:
        detail = ", ".join(named)
    else:
        counts: dict[str, int] = {}
        for cls in classes:
            counts[cls] = counts.get(cls, 0) + 1
        detail = ", ".join(f"{n} {cls}" for cls, n in counts.items()) or "no geometry"
    shapes = "shape" if n_ignored == 1 else "shapes"
    verb = "was" if n_ignored == 1 else "were"
    carries = "it carries" if n_ignored == 1 else "they carry"
    return (
        f"{REFERENCE_GEOMETRY_NOTE_PREFIX}: {n_ignored} non-solid {shapes} in the STEP "
        f"file {verb} not priced — {carries} no volume ({detail})"
    )


def duplicate_geometry_note(n_repeats: int) -> str:
    """The note for solid geometry the file carries more than once."""
    times = "time" if n_repeats == 1 else "times"
    return (
        f"{DUPLICATE_GEOMETRY_NOTE_PREFIX}: the file repeats already-priced solid geometry "
        f"{n_repeats} {times}; each body was counted once"
    )
