# Contributing

## Scope

step2forge reads STEP files and reports what is in them. Changes that keep it
a reader are welcome: better measurements, more refusal cases, more sample
models, faster scans. Changes that modify geometry or write a changed model,
and cost models, are out of scope for this repository.

## The two test lanes

The tests run twice, and the second run is the one that proves the geometry.

**Plain lane, no kernel.** `tests/conftest.py` stubs the OpenCASCADE bindings
when pythonocc-core is not installed, so the pure logic runs on any Python
3.11 or later. Every test that needs the real kernel skips here by design.

```sh
uv run --extra dev --extra service --extra mcp pytest -q
```

**Real-kernel lane.** The whole suite against pythonocc-core 7.8.1. Here a
skipped test is a failure: it would mean the kernel or a sample model was
missing and the run proved less than it claims. CI's `real-kernel` job fails
on any skip. Run it in Docker (it builds `tools/kernel-env.Dockerfile` from
`environment.yml`; extra arguments go to pytest):

```sh
tools/kernel-test.sh -rs
```

or in a conda environment:

```sh
conda env create -f environment.yml
conda activate step2forge
pip install --no-deps -e .
pytest -rs
```

The last line of the output must show no `skipped`.

## Lint and format

```sh
uv run --extra dev --extra service --extra mcp ruff check
uv run --extra dev --extra service --extra mcp ruff format --check
```

## Adding a sample model

Only files we generated or that are freely redistributable go in `models/`.

1. Check the licence or terms of the file, and the credit its source asks for.
2. Add the file to `models/` and a row for it in `models/MODELS.md`: what it
   is, where it comes from, its terms and the credit line.
   `tools/prepublish_check.sh` fails on a model that is not listed.
3. A generated model is built by a script in `src/step2forge/samples/`, so it
   can be rebuilt.
4. Check its STEP header: `tests/test_tree_is_clean.py` fails on a header that
   names a person or an organisation the other samples do not.

## Comparing against reference extractions

`tools/compare_extractions.py` re-extracts every model in a directory and
compares the result with a reference set of extraction JSON files, key order
included. Run it where the real kernel is, for example in the test image:

```sh
docker run --rm -v "$PWD":/work -w /work step2forge-env bash -c \
  'pip install -q --no-deps -e . && python tools/compare_extractions.py --models models --expected <reference dir>'
```

`--float-rel-tol 1e-12` absorbs last-digit differences between CPU
architectures, and `--also nodes,csv,rollup` compares the GLB node names and
the CSVs as well. Every output goes to a temporary directory, so nothing is
written beside the models. The tool's docstring has the details.

## Before publishing a fork or a release

Run `tools/prepublish_check.sh`. It checks the tracked tree for text that
should not be published (ticket-style codes, personal addresses, machine
paths, secrets, unlisted or oversized files), the same scan CI runs with
`--tree-only` on every push. Without `--tree-only` it also scans every commit
message, author address and blob in the git history. Rules of your own can be
added from a JSON file kept outside the repository, with `--extra-rules FILE`
or `STEP2FORGE_SCRUB_EXTRA_RULES`; the format is in `tools/scrub.py`. What to
do about a history hit is in the script's header comment.
