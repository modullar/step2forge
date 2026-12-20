#!/usr/bin/env bash
# Run the test suite against the real OpenCASCADE kernel, in Docker.
# Extra arguments go to pytest:  tools/kernel-test.sh tests/test_package.py -k version
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

docker build -t step2forge-env -f "$root/tools/kernel-env.Dockerfile" "$root"

docker run --rm -v "$root":/work -w /work step2forge-env \
    bash -c 'pip install -q -e ".[dev]" --no-deps && pytest -q -rs "$@"' _ "$@"
