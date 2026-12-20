"""A request the reader declines, as an answer rather than a crash.

A refusal carries a machine-readable ``code`` and a human-readable ``detail``
and serialises to ``{"refusal": {"code", "detail"}}``. The allowed codes start
as ``contract.READ_REFUSAL_CODES``; code that extends the reader may
register more with ``allow_codes``, together with the suggestion fields its
refusals may carry.

A refusal may carry a ``suggestion``: request fields to change, and to what,
for a request the reader would accept. It is only an offer.
"""

from __future__ import annotations

from collections.abc import Iterable

from .contract import READ_REFUSAL_CODES

_codes: set[str] = set(READ_REFUSAL_CODES)
_suggestion_fields: set[str] = set()


def allow_codes(codes: Iterable[str], suggestion_fields: Iterable[str] = ()) -> None:
    """Accept more refusal codes, and more suggestion field names, from now on."""
    _codes.update(codes)
    _suggestion_fields.update(suggestion_fields)


class Refused(Exception):
    """Raised with a registered refusal code and a human-readable detail."""

    def __init__(
        self,
        code: str,
        detail: str,
        suggestion: dict[str, float] | None = None,
    ):
        if code not in _codes:
            raise ValueError(f"unknown refusal code {code!r}")
        unknown = set(suggestion or ()) - _suggestion_fields
        if unknown:
            raise ValueError(f"unknown suggestion fields {sorted(unknown)}")
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail
        self.suggestion = suggestion or None

    def suggesting(self, suggestion: dict[str, float] | None) -> Refused:
        """The same refusal, offering ``suggestion`` (None: it stands as it is)."""
        return Refused(self.code, self.detail, suggestion)

    def to_payload(self) -> dict:
        """``{"refusal": {"code", "detail"[, "suggestion"]}}``: what the command
        line writes for a refusal (``ops.main`` calls only this), so a subclass
        that adds fields of its own overrides this method to include them."""
        refusal: dict = {"code": self.code, "detail": self.detail}
        if self.suggestion:
            refusal["suggestion"] = dict(self.suggestion)
        return {"refusal": refusal}
