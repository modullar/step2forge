"""Nothing in the tracked tree is unfit to publish (rules in tools/scrub.py)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[1] / "tools" / "scrub.py"
_spec = importlib.util.spec_from_file_location("scrub", _PATH)
scrub = importlib.util.module_from_spec(_spec)
# Registered before it runs: dataclasses look their module up by name.
sys.modules["scrub"] = scrub
_spec.loader.exec_module(scrub)


# The generic rules, plus a project's own when STEP2FORGE_SCRUB_EXTRA_RULES
# names a rule file.
RULES = scrub.rule_set()

# "Tracked" means tracked by git: in an unpacked source distribution there is
# no repository to ask, and these checks belong to the repository anyway.
needs_git_checkout = pytest.mark.skipif(
    not (scrub.ROOT / ".git").exists(), reason="not a git checkout (an unpacked sdist)"
)


@needs_git_checkout
def test_no_tracked_file_carries_text_that_must_not_be_published():
    hits = [str(hit) for hit in scrub.scan_tree(RULES)]
    assert hits == []


@needs_git_checkout
def test_every_allow_list_entry_still_suppresses_something():
    assert scrub.stale_allowances(RULES) == []


@needs_git_checkout
def test_every_sample_step_header_names_no_person_or_organisation():
    steps = [p for p in scrub.tracked_files() if scrub.is_step(p)]
    assert steps, "no STEP file is tracked"
    for path in steps:
        people = scrub.step_header_people((scrub.ROOT / path).read_text(encoding="utf-8"))
        assert people is not None, f"{path} has no FILE_NAME in its header"
        authors, organisations = people
        assert set(authors) <= scrub.ALLOWED_STEP_AUTHORS, path
        assert set(organisations) <= scrub.ALLOWED_STEP_ORGANISATIONS, path


@pytest.mark.parametrize(
    ("rule", "line"),
    [
        ("ticket code", "landed in AB-12"),
        ("ticket code", "see Q7-31 for the reason"),
        ("machine path", "/Users/someone/project"),
        ("machine path", "/home/someone/project"),
        ("machine path", r"C:\Users\someone"),
        ("e-mail address", "write to someone@example.com"),
        ("secret-like assignment", "API_KEY = 'abcdefgh12345'"),
    ],
)
def test_each_rule_catches_its_example(rule, line):
    hits = list(scrub.scan_text("example.py", line))
    assert [h.rule for h in hits] == [rule]


@pytest.mark.parametrize(
    "line",
    [
        "step2forge reads STEP files",
        "Made by LoopForge Lab, https://loopforgelab.com",
        "#12=PRODUCT('P-100','Bracket',…) per ISO-10303-21, UTF-8",
        "Co-Authored-By: Claude <noreply@anthropic.com>",
        "someone@users.noreply.github.com",
        "TOKEN = os.environ['TOKEN']",
    ],
)
def test_ordinary_text_is_not_caught(line):
    assert list(scrub.scan_text("example.py", line)) == []


def test_a_step_body_is_not_scanned_but_its_header_is():
    header = (
        "ISO-10303-21;\nHEADER;\n"
        "FILE_NAME('a','t',('Jane Doe'),('Acme'),'','','');\nENDSEC;\nDATA;\n"
    )
    body = "".join(f"#{i}=CARTESIAN_POINT('AB-12',(0.,0.,0.));\n" for i in range(100))
    hits = scrub.scan_file("part.step", (header + body).encode())
    assert sorted(h.rule for h in hits) == ["step header author", "step header organisation"]


def test_a_binary_file_is_not_scanned_but_its_size_is_checked():
    assert scrub.scan_file("model.glb", b"\xff\xfe someone@example.com \x00") == []
    big = b"\xff" * (scrub.MAX_FILE_BYTES + 1)
    assert [h.rule for h in scrub.scan_file("model.glb", big)] == ["file over 5 MB"]


def test_an_allow_list_entry_exempts_only_its_line_and_rule():
    rules = scrub.RuleSet(scrub.RULES, (("a.py", "e-mail address", "x@example.com", "why"),))
    assert list(scrub.scan_text("a.py", "x@example.com", rules=rules)) == []
    other = list(scrub.scan_text("a.py", "y@example.com", rules=rules))
    assert [h.rule for h in other] == ["e-mail address"]
    both = list(scrub.scan_text("a.py", "x@example.com /home/someone", rules=rules))
    assert [h.rule for h in both] == ["machine path"]


def _rule_file(tmp_path, data):
    path = tmp_path / "rules.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_extra_rules_load_from_a_file_with_their_flags(tmp_path):
    path = _rule_file(
        tmp_path,
        {"rules": [{"name": "fruit", "pattern": r"\bbanana\b", "flags": "i", "why": "test"}]},
    )
    rules = scrub.rule_set(path)
    assert rules.rules[: len(scrub.RULES)] == scrub.RULES
    assert [h.rule for h in scrub.scan_text("a.py", "one BANANA", rules=rules)] == ["fruit"]
    assert list(scrub.scan_text("a.py", "bananas", rules=rules)) == []
    assert list(scrub.scan_text("a.py", "one BANANA")) == [], "the generic set is unchanged"


def test_extra_rules_are_read_from_the_environment(tmp_path, monkeypatch):
    path = _rule_file(tmp_path, {"rules": [{"name": "fruit", "pattern": "kiwi", "why": "test"}]})
    monkeypatch.setenv(scrub.EXTRA_RULES_ENV, str(path))
    assert "fruit" in scrub.rule_set().names
    monkeypatch.delenv(scrub.EXTRA_RULES_ENV)
    assert scrub.rule_set() is scrub.GENERIC


def test_an_extra_rule_file_can_exempt_a_file_from_its_rules(tmp_path):
    path = _rule_file(
        tmp_path,
        {
            "rules": [{"name": "fruit", "pattern": "kiwi", "why": "test"}],
            "allow": {"a.py": ["fruit"]},
        },
    )
    rules = scrub.rule_set(path)
    assert list(scrub.scan_text("a.py", "kiwi", rules=rules)) == []
    assert [h.rule for h in scrub.scan_text("b.py", "kiwi", rules=rules)] == ["fruit"]


def test_an_unknown_flag_is_refused(tmp_path):
    rule = {"name": "f", "pattern": "x", "flags": "q", "why": "t"}
    path = _rule_file(tmp_path, {"rules": [rule]})
    with pytest.raises(ValueError, match="unknown flag"):
        scrub.load_extra_rules(path)


def test_history_summary_counts_each_rule_with_its_first_examples():
    hits = [scrub.Hit("machine path", f"f@{i}", i, "/home/x") for i in range(5)]
    lines = scrub.summarise(hits, examples=2)
    assert lines[0] == "  machine path: 5"
    assert len(lines) == 3
