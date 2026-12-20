# Extending step2forge

An application built on this package can add commands of its own to the
command line and routes of its own to the HTTP service, and still get the
one-process-per-request isolation, the time limit, the memory ceiling and the
error shapes. The working example below lives in `tests/extension/` and is
driven end to end by `tests/test_extension.py`: a `measure` command that
reports each part's longest edge.

## A command with its own arguments

`step2forge.ops` exposes the command table `OPS` (name → function taking the
parsed arguments, returning the payload dict), `build_parser(ops)` (the shared
arguments: `command FILE --json OUT [--unit] [--basis] [--part]`) and
`main(argv=None, *, ops=, parser=)`. Your module extends all three:

```python
from step2forge import ops, refusal
from step2forge.refusal import Refused

refusal.allow_codes(["edge_too_short"], suggestion_fields=["min_mm"])


def run_measure(args) -> dict:
    ...  # open_model(args.file, args.unit, args.basis), measure, or
    raise Refused("edge_too_short", "…", {"min_mm": 12.5})


OPS = {**ops.OPS, "measure": run_measure}


def build_parser():
    parser = ops.build_parser(OPS)
    parser.add_argument("--min-mm", type=float, default=0.0)
    return parser


if __name__ == "__main__":
    sys.exit(ops.main(ops=OPS, parser=build_parser()))
```

`main` writes the payload with exit 0, or `exc.to_payload()` with exit 3 for a
`Refused` (a subclass may override `to_payload`). `refusal.allow_codes`
registers the codes, and the suggestion field names, your refusals use.

## Annotating the feature listing

`ops.run_features(args, annotate=fn)` (and `Detected.payload(unit_cm,
annotate=fn)` below it) calls `fn(kind, feature, payload, n_faces)` once per
listed feature: `kind` is `"hole"`, `"wall"` or `"face"`, `feature` the
detected object (`features.Hole`, `Wall` or `Face`, raw model units),
`payload` the entry as documented and `n_faces` the part's face count. It
returns the dict to list instead; order and caps are unchanged. Put it in your
table as `"features": lambda args: ops.run_features(args, annotate=fn)`.

## An HTTP route

```python
from step2forge.limits import time_limit_for
from step2forge.service import create_app, run_op

app = create_app(trusted_only_paths=("/measure",))


@app.post("/measure")
async def measure(request: Request, file: UploadFile = File(...), min_mm: float = Form(0.0)):
    state = request.app.state.service
    return await run_op(
        "measure",
        file,
        unit="auto",
        basis="",
        extra=["--min-mm", str(min_mm)],
        state=state,
        ops_module="measure_ops",
        refused_reason="measure_refused",
        timeout_s=time_limit_for(state.settings, trusted=request.state.trusted),
    )
```

- `state` is the app's `ServiceState`, which `create_app` stores as
  `app.state.service`: settings, request slots, command prefixes.
- `run_op` runs `python -m <ops_module> <command> <upload> --json … --unit …
  [--basis …] <extra>` in a fresh temporary directory, under the slots, the
  time limit and the memory ceiling. `workdir_arg=True` adds `--workdir
  <dir>/out` for a command that writes files; the whole directory is deleted
  when the request ends, so a command must return everything in its JSON.
- A refusal is 422 `{"reason": refused_reason, "refusal": {...}}`; any other
  failure is 422 `<command>_failed`, a timeout 504 `<command>_timeout`.
- `trusted_only_paths` makes a path answer exactly like a missing one (404,
  before the body is read) unless the request carries
  `X-Step2forge-Token: <STEP2FORGE_TRUSTED_TOKEN>`; with no token configured
  it is hidden from everyone. Its routes are left out of `/openapi.json` and
  `/docs` as well. Trusted calls skip the public limits but count in flight. Use `guarded_paths=` instead for a public route that should get
  the same limits as `/extract`.
