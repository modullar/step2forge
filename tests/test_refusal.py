import pytest

from step2forge import contract, refusal
from step2forge.refusal import Refused


def test_read_codes_are_accepted():
    for code in contract.READ_REFUSAL_CODES:
        assert Refused(code, "x").to_payload() == {"refusal": {"code": code, "detail": "x"}}


def test_unknown_code_is_a_programming_error():
    with pytest.raises(ValueError, match="unknown refusal code"):
        Refused("not_a_code", "x")


def test_a_caller_can_register_its_own_codes(monkeypatch):
    monkeypatch.setattr(refusal, "_codes", set(contract.READ_REFUSAL_CODES))
    monkeypatch.setattr(refusal, "_suggestion_fields", set())
    refusal.allow_codes(["too_thin"], suggestion_fields=["value_mm"])
    r = Refused("too_thin", "x", {"value_mm": 1.2})
    assert r.to_payload()["refusal"]["suggestion"] == {"value_mm": 1.2}


def test_unregistered_suggestion_field_is_rejected():
    with pytest.raises(ValueError, match="unknown suggestion fields"):
        Refused(contract.READ_REFUSAL_CODES[0], "x", {"value_mm": 1.0})


def test_suggesting_keeps_the_refusal(monkeypatch):
    monkeypatch.setattr(refusal, "_codes", set(contract.READ_REFUSAL_CODES))
    monkeypatch.setattr(refusal, "_suggestion_fields", set())
    refusal.allow_codes([], suggestion_fields=["value_mm"])
    code = contract.READ_REFUSAL_CODES[0]
    base = Refused(code, "why")
    offered = base.suggesting({"value_mm": 2.0})
    assert (offered.code, offered.detail, offered.suggestion) == (
        code,
        "why",
        {"value_mm": 2.0},
    )
    assert offered.to_payload()["refusal"] == {
        "code": code,
        "detail": "why",
        "suggestion": {"value_mm": 2.0},
    }
    assert offered.suggesting(None).suggestion is None


def test_registering_extends_without_dropping_the_read_codes(monkeypatch):
    monkeypatch.setattr(refusal, "_codes", set(contract.READ_REFUSAL_CODES))
    refusal.allow_codes(("another",))
    for code in (*contract.READ_REFUSAL_CODES, "another"):
        Refused(code, "x")
