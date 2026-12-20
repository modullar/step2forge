#!/usr/bin/env bash
# Is this repository fit to be made public? Run it from anywhere:
#
#   tools/prepublish_check.sh              # the tree, then the whole git history
#   tools/prepublish_check.sh --tree-only  # the tree only (what CI runs)
#   tools/prepublish_check.sh --extra-rules FILE [--tree-only]
#
# --extra-rules (or STEP2FORGE_SCRUB_EXTRA_RULES) adds a project's own rule
# file to the scans in 1 and 6; the format is in tools/scrub.py.
#
# Tree checks (any failure exits non-zero):
#   1. text that must not be published (tools/scrub.py tree, the same scan
#      tests/test_tree_is_clean.py runs), STEP headers included;
#   2. a secrets scan: gitleaks when installed, otherwise a pattern search;
#   3. every file in models/ is listed in models/MODELS.md;
#   4. no tracked file over 5 MB, except those tools/scrub.py's LARGE_FILES names.
# History checks (skipped with --tree-only; any hit exits non-zero):
#   5. every author and committer name and address;
#   6. the same scan as 1 over every commit message and every blob ever committed.
#
# A history hit is in a commit that is already made, and a public repository
# serves every commit it has. To publish anyway, publish a single fresh commit
# of the clean tree (for example an orphan branch whose one commit is the
# current tree, made with an address you are happy to publish) rather than
# rewriting a shared branch.
set -uo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$root" || exit 2

usage() { echo "usage: $0 [--tree-only] [--extra-rules FILE]" >&2; exit 2; }
tree_only=0
extra="${STEP2FORGE_SCRUB_EXTRA_RULES:-}"
while [ $# -gt 0 ]; do
    case "$1" in
        --tree-only) tree_only=1 ;;
        --extra-rules) [ $# -ge 2 ] || usage; extra="$2"; shift ;;
        *) usage ;;
    esac
    shift
done
scrub_args=()
if [ -n "$extra" ]; then
    [ -f "$extra" ] || { echo "extra rule file not found: $extra" >&2; exit 2; }
    scrub_args=(--extra-rules "$extra")
    echo "extra rule file: $extra"
else
    echo "no extra rule file given; generic rules only"
fi

failed=0
section() { printf '\n== %s\n' "$1"; }
fail() { echo "FAIL: $1"; failed=1; }

section "1. text that must not be published (tracked files)"
python3 tools/scrub.py tree ${scrub_args[@]+"${scrub_args[@]}"} || fail "the tree carries text that must not be published"

section "2. secrets"
if command -v gitleaks >/dev/null 2>&1; then
    gitleaks detect --no-banner --redact --source . || fail "gitleaks found a secret"
else
    echo "gitleaks not installed; searching for literal credentials instead"
    # The scan in step 1 holds the same pattern, with its allow-list; this is
    # the raw search, so a reader sees every candidate. One line is allowed: the
    # made-up token the limit tests configure the service with.
    allowed_line='^tests/test_service_limits\.py:[0-9]*:TOKEN = .test-token-not-a-secret.$'
    found="$(git grep -nIEi "(api[_-]?key|secret|token|password)[[:space:]]*[:=][[:space:]]*['\"][^'\"]{8,}" \
        -- ':!tools/scrub.py' ':!tests/test_tree_is_clean.py')"
    status=$?
    if [ "$status" -gt 1 ]; then
        fail "git grep could not run the search (exit $status)"
    else
        found="$(printf '%s\n' "$found" | grep -v -e "$allowed_line" -e '^$')"
        if [ -n "$found" ]; then
            printf '%s\n' "$found"
            fail "a literal credential is committed"
        else
            echo "none found (the limit tests' made-up token is allowed)"
        fi
    fi
fi

section "3. every sample model is listed in models/MODELS.md"
unlisted=0
while IFS= read -r model; do
    name="$(basename "$model")"
    [ "$name" = "MODELS.md" ] && continue
    if ! grep -qF "\`$name\`" models/MODELS.md; then
        echo "not listed: $model"
        unlisted=1
    fi
done < <(git ls-files models)
if [ "$unlisted" -eq 0 ]; then
    echo "all $(git ls-files models | grep -vc '^models/MODELS.md$') models listed"
else
    fail "a model in models/ is not in models/MODELS.md"
fi

section "4. tracked files over 5 MB"
allowed_large="$(python3 -c 'import sys; sys.path.insert(0, "tools"); import scrub; print("\n".join(scrub.LARGE_FILES))')"
large=0
while IFS= read -r -d '' path; do
    [ -f "$path" ] || continue
    size=$(wc -c <"$path" | tr -d ' ')
    if [ "$size" -gt $((5 * 1024 * 1024)) ]; then
        if printf '%s\n' "$allowed_large" | grep -qxF -- "$path"; then
            echo "over 5 MB, allowed by name: $path ($size bytes)"
        else
            echo "too large: $path ($size bytes)"
            large=1
        fi
    fi
done < <(git ls-files -z)
[ "$large" -eq 0 ] && echo "none not allowed by name" || fail "a tracked file is over 5 MB"

if [ "$tree_only" -eq 1 ]; then
    section "history checks skipped (--tree-only)"
else
    section "5-6. git history: authors, commit messages, every blob ever committed"
    if ! python3 tools/scrub.py history ${scrub_args[@]+"${scrub_args[@]}"}; then
        cat <<'EOF'

==================================================================
History is not publishable as-is.
The hits above are in commits that are already made, and a public
repository serves every one of them. Publish a single fresh commit
of the current (clean) tree instead of this history: see the header
comment of this script. Do not rewrite or force-push a shared
branch to fix it.
==================================================================
EOF
        failed=1
    fi
fi

echo
if [ "$failed" -eq 0 ]; then
    echo "prepublish check: clean"
else
    echo "prepublish check: NOT clean"
fi
exit "$failed"
