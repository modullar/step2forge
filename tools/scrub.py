"""Find text that should not be published, in the tree or anywhere in git history.

Not shipped in the package. ``tests/test_tree_is_clean.py`` runs the tree scan
on every test run; ``tools/prepublish_check.sh`` runs both scans::

    python3 tools/scrub.py tree      [--extra-rules FILE]
    python3 tools/scrub.py history   [--extra-rules FILE]

The rules here are generic: paths from a developer's machine, e-mail addresses,
literal credentials, internal ticket-style codes and files over 5 MB. A project
can keep rules of its own in a file outside the repository and pass it with
``--extra-rules`` or ``STEP2FORGE_SCRUB_EXTRA_RULES``. The file is JSON::

    {"rules": [{"name": "...", "pattern": "...", "flags": "i", "why": "..."}],
     "allow": {"path/in/repo": ["rule name", ...]}}

``flags`` takes the letters ``i``, ``m``, ``s`` and ``x``; ``allow`` is optional.

Every tracked file that decodes as UTF-8 is scanned. STEP files are scanned in
their header only (up to its ``ENDSEC;``, at most ``STEP_HEADER_LINES`` lines):
the data section is geometry, where an entity name can match a short pattern
by accident, while the header is where an exporting tool records the author,
the organisation and the original file path. The header's author and
organisation fields are also checked against the values the sample models carry.

The exit status is 0 when nothing is found, 1 otherwise. Standard library only,
so it runs on a bare ``python3``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXTRA_RULES_ENV = "STEP2FORGE_SCRUB_EXTRA_RULES"
STEP_SUFFIXES = (".step", ".stp")
STEP_HEADER_LINES = 40
MAX_FILE_BYTES = 5 * 1024 * 1024
# Tracked files allowed past MAX_FILE_BYTES, each with its reason. None today.
LARGE_FILES: dict[str, str] = {}
# Addresses that may appear anywhere: the co-author trailer of commits made with
# an AI assistant, and GitHub's own no-reply forms.
ALLOWED_ADDRESSES = re.compile(
    r"noreply@anthropic\.com|[\w.+-]+@users\.noreply\.github\.com|noreply@github\.com"
)
# What the sample models' exporters write into FILE_NAME's author and
# organisation lists: OCCT's placeholders, or nothing (the NIST files).
ALLOWED_STEP_AUTHORS = frozenset({"", "Author"})
ALLOWED_STEP_ORGANISATIONS = frozenset({"", "Open CASCADE"})


@dataclass(frozen=True)
class Rule:
    name: str
    pattern: re.Pattern[str]
    why: str


RULES = (
    Rule(
        "ticket code",
        # A capital letter and a digit, or two capitals, then a dash and two
        # digits, as one word. Part numbers such as P-100 and standards such
        # as ISO-10303 do not match, and STEP data is never scanned.
        re.compile(r"\b(?:[A-Z]\d-\d\d|[A-Z]{2}-\d\d)\b"),
        "an internal ticket-style code means nothing to a reader",
    ),
    Rule(
        "machine path",
        re.compile(r"/Users/[^/\s]+|/home/[^/\s]+|\b[A-Za-z]:\\Users\\"),
        "an absolute path from a developer's machine names a person and a layout",
    ),
    Rule(
        "e-mail address",
        re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"),
        "a personal address should be published only on purpose",
    ),
    Rule(
        "secret-like assignment",
        re.compile(r"(?i)(?:api[_-]?key|secret|token|password)\s*[:=]\s*['\"][^'\"]{8,}"),
        "a literal credential must never be committed",
    ),
)

# Lines that must contain what a rule looks for: (path, rule, text on the line,
# reason). A file named with rule "*" and text "" is exempt from every rule.
# Each entry must still match something, or the tree test reports it as stale.
ALLOWED: tuple[tuple[str, str, str, str], ...] = (
    ("tools/scrub.py", "*", "", "defines the patterns"),
    ("tests/test_tree_is_clean.py", "*", "", "checks that each pattern catches an example"),
    (
        "tests/test_service_limits.py",
        "secret-like assignment",
        'TOKEN = "test-token-not-a-secret"',
        "the made-up token the limit tests configure the service with",
    ),
)


@dataclass(frozen=True)
class RuleSet:
    rules: tuple[Rule, ...]
    allowed: tuple[tuple[str, str, str, str], ...]

    @property
    def names(self) -> frozenset[str]:
        return frozenset(rule.name for rule in self.rules)


GENERIC = RuleSet(RULES, ALLOWED)

_FLAGS = {"i": re.IGNORECASE, "m": re.MULTILINE, "s": re.DOTALL, "x": re.VERBOSE}


def load_extra_rules(path: str | os.PathLike[str]) -> RuleSet:
    """Rules and allowances from a JSON file (format in the module docstring)."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    rules = []
    for entry in data.get("rules", []):
        flags = 0
        for letter in entry.get("flags", ""):
            if letter not in _FLAGS:
                raise ValueError(f"rule {entry['name']!r}: unknown flag {letter!r}")
            flags |= _FLAGS[letter]
        rules.append(Rule(entry["name"], re.compile(entry["pattern"], flags), entry["why"]))
    allowed = tuple(
        (file, rule, "", "allowed by the extra rule file")
        for file, names in data.get("allow", {}).items()
        for rule in names
    )
    return RuleSet(tuple(rules), allowed)


def rule_set(extra: str | os.PathLike[str] | None = None) -> RuleSet:
    """The generic rules, plus those of ``extra`` (or of the file the
    environment names) when there is one."""
    extra = extra or os.environ.get(EXTRA_RULES_ENV) or None
    if extra is None:
        return GENERIC
    more = load_extra_rules(extra)
    return RuleSet(GENERIC.rules + more.rules, GENERIC.allowed + more.allowed)


@dataclass(frozen=True)
class Hit:
    rule: str
    where: str
    line: int
    text: str

    def __str__(self) -> str:
        return f"{self.where}:{self.line}: [{self.rule}] {self.text}"


def _allowed(rules: RuleSet, path: str, rule: str, line: str) -> bool:
    return any(
        path == file and name in ("*", rule) and text in line
        for file, name, text, _why in rules.allowed
    )


def is_step(path: str) -> bool:
    return path.lower().endswith(STEP_SUFFIXES)


def step_header(text: str) -> list[str]:
    """A STEP file's header lines: up to its first ``ENDSEC;``, and never more
    than ``STEP_HEADER_LINES``."""
    lines = text.splitlines()[:STEP_HEADER_LINES]
    for number, line in enumerate(lines):
        if "ENDSEC" in line:
            return lines[: number + 1]
    return lines


def scan_text(
    where: str, text: str, path: str | None = None, rules: RuleSet = GENERIC
) -> Iterator[Hit]:
    """Every rule's matches in ``text``. ``path`` (default ``where``) picks the
    allowances and whether only a STEP header is read."""
    path = where if path is None else path
    lines = step_header(text) if is_step(path) else text.splitlines()
    for number, line in enumerate(lines, 1):
        for rule in rules.rules:
            for match in rule.pattern.finditer(line):
                if rule.name == "e-mail address" and ALLOWED_ADDRESSES.fullmatch(match.group()):
                    continue
                if _allowed(rules, path, rule.name, line):
                    continue
                yield Hit(rule.name, where, number, line.strip()[:160])
                break


_FILE_NAME = re.compile(
    r"FILE_NAME\s*\(\s*'[^']*'\s*,\s*'[^']*'\s*,\s*\(([^)]*)\)\s*,\s*\(([^)]*)\)", re.DOTALL
)
_QUOTED = re.compile(r"'([^']*)'")


def step_header_people(text: str) -> tuple[list[str], list[str]] | None:
    """The author and organisation lists of a STEP header's FILE_NAME, or None
    when the header has none."""
    match = _FILE_NAME.search("\n".join(step_header(text)))
    if match is None:
        return None
    authors = [a.strip() for a in _QUOTED.findall(match.group(1))]
    organisations = [o.strip() for o in _QUOTED.findall(match.group(2))]
    return authors, organisations


def scan_step_header(where: str, text: str) -> Iterator[Hit]:
    people = step_header_people(text)
    if people is None:
        return
    authors, organisations = people
    for author in authors:
        if author not in ALLOWED_STEP_AUTHORS:
            yield Hit("step header author", where, 0, f"author {author!r}")
    for organisation in organisations:
        if organisation not in ALLOWED_STEP_ORGANISATIONS:
            yield Hit("step header organisation", where, 0, f"organisation {organisation!r}")


def scan_file(
    where: str, data: bytes, path: str | None = None, rules: RuleSet = GENERIC
) -> list[Hit]:
    """Hits in one file's bytes. Size is checked for every file; the text
    rules only for a file that is UTF-8 text."""
    path = where if path is None else path
    hits = []
    if len(data) > MAX_FILE_BYTES and path not in LARGE_FILES:
        hits.append(Hit("file over 5 MB", where, 0, f"{len(data)} bytes"))
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return hits
    hits += scan_text(where, text, path, rules)
    if is_step(path):
        hits += scan_step_header(where, text)
    return hits


def _git(*args: str, data: bytes | None = None) -> bytes:
    # safe.directory: the tree may be mounted into a container under another
    # owner (tools/kernel-test.sh), where git would otherwise refuse to read it.
    return subprocess.run(
        ["git", "-c", "safe.directory=*", *args],
        cwd=ROOT,
        input=data,
        capture_output=True,
        check=True,
    ).stdout


def tracked_files() -> list[str]:
    return [p for p in _git("ls-files", "-z").decode("utf-8").split("\0") if p]


def scan_tree(rules: RuleSet = GENERIC) -> list[Hit]:
    hits: list[Hit] = []
    for path in tracked_files():
        file = ROOT / path
        if file.is_file():
            hits += scan_file(path, file.read_bytes(), rules=rules)
    return hits


def stale_allowances(rules: RuleSet = GENERIC) -> list[str]:
    """Allowances that no longer match anything (or name a file that is gone),
    so an exemption cannot outlive its reason."""
    tracked = set(tracked_files())
    stale = []
    for file, name, text, _why in rules.allowed:
        if file not in tracked:
            stale.append(f"{file}: not a tracked file")
            continue
        if name != "*" and name not in rules.names:
            stale.append(f"{file}: no rule named {name!r}")
            continue
        checked = rules.rules if name == "*" else [r for r in rules.rules if r.name == name]
        lines = (ROOT / file).read_text(encoding="utf-8").splitlines()
        if not any(text in line and r.pattern.search(line) for line in lines for r in checked):
            stale.append(f"{file}: [{name}] {text!r} matches nothing")
    return stale


# ── history ─────────────────────────────────────────────────────────────────


def people_in_history() -> list[str]:
    out = _git("log", "--all", "--format=%an <%ae>%n%cn <%ce>").decode("utf-8")
    return sorted(set(out.splitlines()) - {""})


def _blobs() -> Iterator[tuple[str, str]]:
    """(blob sha, a path it was committed under) for every blob reachable from
    any ref, each blob once."""
    seen: set[str] = set()
    for line in _git("rev-list", "--all", "--objects").decode("utf-8").splitlines():
        sha, _, path = line.partition(" ")
        if path and sha not in seen:
            seen.add(sha)
            yield sha, path


def _read_blobs(shas: Iterable[str]) -> dict[str, bytes]:
    """Object contents by sha, in one ``git cat-file --batch`` call."""
    wanted = list(shas)
    raw = _git("cat-file", "--batch", data="".join(f"{s}\n" for s in wanted).encode())
    out: dict[str, bytes] = {}
    pos = 0
    for _ in wanted:
        end = raw.index(b"\n", pos)
        sha, kind, size = raw[pos:end].decode().split()
        start = end + 1
        if kind == "blob":
            out[sha] = raw[start : start + int(size)]
        pos = start + int(size) + 1
    return out


def scan_history(rules: RuleSet = GENERIC) -> list[Hit]:
    hits: list[Hit] = []
    for person in people_in_history():
        address = person[person.rfind("<") + 1 : -1]
        if not ALLOWED_ADDRESSES.fullmatch(address):
            hits.append(Hit("author or committer address", "git log", 0, person))
        hits += [
            h
            for h in scan_text("git log author", person, path="", rules=rules)
            if h.rule != "e-mail address"
        ]
    log = _git("log", "--all", "--format=%H%x00%B%x01").decode("utf-8", errors="replace")
    for entry in log.split("\x01"):
        sha, _, message = entry.strip("\n").partition("\x00")
        if sha:
            hits += scan_text(f"commit {sha[:8]} message", message, path="", rules=rules)
    blobs = dict(_blobs())
    contents = _read_blobs(blobs)
    for sha, path in blobs.items():
        if sha in contents:
            hits += scan_file(f"{path}@{sha[:8]}", contents[sha], path=path, rules=rules)
    return hits


def summarise(hits: list[Hit], examples: int = 3) -> list[str]:
    """Hit counts per rule, each with its first few examples."""
    by_rule: dict[str, list[Hit]] = {}
    for hit in hits:
        by_rule.setdefault(hit.rule, []).append(hit)
    lines = []
    for rule, group in sorted(by_rule.items()):
        lines.append(f"  {rule}: {len(group)}")
        lines += [f"      {hit}" for hit in group[:examples]]
    return lines


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("scope", choices=("tree", "history"))
    parser.add_argument("--extra-rules", default=None, help=f"rule file (or ${EXTRA_RULES_ENV})")
    args = parser.parse_args(argv)
    rules = rule_set(args.extra_rules)
    extra = len(rules.rules) - len(RULES)
    more = f" + {extra} from the extra rule file" if extra else ""
    print(f"rules: {len(RULES)} generic{more}")
    if args.scope == "tree":
        hits = scan_tree(rules)
        stale = stale_allowances(rules)
        for line in [str(h) for h in hits] + [f"stale allowance: {s}" for s in stale]:
            print(line)
        print(f"tree: {len(hits)} hits in {len(tracked_files())} tracked files")
        return 1 if hits or stale else 0
    print("authors and committers in history:")
    for person in people_in_history():
        print(f"  {person}")
    hits = scan_history(rules)
    print(f"history: {len(hits)} hits")
    for line in summarise(hits):
        print(line)
    return 1 if hits else 0


if __name__ == "__main__":
    sys.exit(main())
