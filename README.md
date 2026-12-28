# step2forge

STEP assemblies in, a bill of materials and per-part geometry out.

[![ci](https://github.com/modullar/step2forge/actions/workflows/ci.yml/badge.svg)](https://github.com/modullar/step2forge/actions/workflows/ci.yml)
[![licence: Apache-2.0](https://img.shields.io/badge/licence-Apache--2.0-blue.svg)](LICENSE)

![The bearing-block sample assembly with its five parts numbered, beside the bill of materials step2forge reads from it: seven rows with quantities and volumes](docs/images/hero.svg)

**Try it in the browser, no install: [loopforgelab.com/step2forge](https://loopforgelab.com/step2forge/)**. Drop a STEP file and see its bill of materials, the 3D model and each part's geometry.

step2forge reads a STEP file, walks its assembly tree and measures every part
with the OpenCASCADE kernel. It returns the bill of materials with quantities,
plus the geometry a cost engineer asks about: volume, area, bounding box,
holes and where they open, wall thickness, and the length unit the file
declares, with how that unit was established and an override for a header that
is wrong. It runs as a command line, as an HTTP service, or as an
[MCP server](#use-it-from-an-ai-assistant-mcp) for AI assistants.

This is the bill of materials for `models/hero_assembly_mm.step`, a small
bearing block in this repository (the columns after the volume are left out
here):

```
Level,Component,Parent,Quantity,Net volume (cm3),…
0,Bearing Block,,1,195.777078,…
1,Base Plate,Bearing Block,1,91.727434,…
1,Bracket,Bearing Block,2,19.884514,…
1,Shaft Assembly,Bearing Block,1,28.751856,…
2,Shaft,Shaft Assembly,1,22.116812,…
2,Collar,Shaft Assembly,2,3.317522,…
1,Cover,Bearing Block,1,35.528761,…
```

And part of what it reports for the Base Plate, a 120 × 80 × 10 mm plate with
four vertical holes and one cross hole. The box is 2 × 10⁻⁸ cm larger than the
plate on each axis because OpenCASCADE pads every bounding box by its
tolerance:

```json
"geometry": {
  "bbox_cm": [12.00000002, 8.00000002, 1.0000000199999999],
  "surface_area_cm2": 252.54601595447892,
  "face_type_histogram": {"plane": 6, "cylinder": 5, "cone": 0, "sphere": 0, "torus": 0, "bspline": 0, "other": 0},
  "hole_count": 5,
  "cut_length_cm": 50.05309649148735,
  "hole_groups": [
    {"diameter_mm": 8.0, "axis": [0.0, 0.0, 1.0], "directions": ["+Z", "-Z"], …, "quantity": 4, "through": true, "depth_mm": null},
    {"diameter_mm": 6.0, "axis": [0.0, 1.0, 0.0], "directions": ["+Y", "-Y"], …, "quantity": 1, "through": true, "depth_mm": null}
  ],
  …
}
```

## What you get

<!-- graphic: what you get — the bearing block beside its BOM tree and numbers -->

### The assembly as a bill of materials

Each row is a component under its parent, with how many times it occurs
there. A part used twice under one parent is one row with quantity 2. The
rollup counts each component over the whole tree, and an assembly's volume is
the sum of its children's:

```
Component,Kind,Total quantity,Unit net volume (cm3),Total net volume (cm3),…
Collar,part,2,3.317522,6.635044,…
Shaft Assembly,assembly,1,28.751856,28.751856,…
Bearing Block,assembly,1,195.777078,195.777078,…
…
```

Mass is computed only when the CAD file names a material that is in
`src/step2forge/data/materials_density.csv`, a table you can edit (`Steel,7850`,
`SS304,8000`, … in kg/m³). Otherwise the mass is left empty and the row says
why. No density is guessed. None of the sample models names a material, so
their rows say `no material in CAD`.

### Units: what the file declares, and an override when it is wrong

OpenCASCADE converts every file into the unit it is asked for, so the volume
does not depend on `--unit`. What can be wrong is the file's own header. The
response states the unit, how it was established (`unit_source`) and what the
header declared (`declared_unit`), and `basis` reads the numbers as a given
unit whatever the header says. The inch-modelled sample plate, read normally
and then with its header overridden to millimetres:

```
unit=in  unit_source=declared  declared_unit=in  net_volume_cm3=24.17839693846635
unit=mm  unit_source=override  declared_unit=in  net_volume_cm3=0.0014754563073938291
```

The second number is 25.4³ ≈ 16,387 times smaller. A file that declares no
unit is read as millimetres and says so (`unit_source: assumed_mm`).

<!-- graphic: unit basis — the inch plate read as inches and as millimetres -->

### Geometry signals per part

Every part row carries a `geometry` object: bounding box, fill ratio (volume
over box volume), surface area, surface-to-volume ratio, a face-type
histogram, a hole count, the cut length and area of the largest flat face, and
two thickness estimates: `est_thickness_cm` from a thin-sheet model and
`blank_thickness_cm`, volume over the largest flat face. The inch plate is
0.125 in (= 0.3175 cm) thick, and its `blank_thickness_cm` is
`0.31749999999999984`.

### Holes, and where a tool reaches them

`hole_groups` lists every full-turn hole, grouped by diameter, axis, open
sides and depth. `directions` names the side a tool comes from: a through hole
has two, a blind hole has one and a `depth_mm`. Two of the groups on NIST's
CTC 04 test part, twelve blind holes reached from −Z and four on an inclined
axis:

```json
{"diameter_mm": 6.647, "axis": [0.0, 0.0, 1.0], "directions": ["-Z"], …, "quantity": 12, "through": false, "depth_mm": 25.0}
{"diameter_mm": 10.106, "axis": [0.0, 0.374607, -0.927184], "directions": ["other"], …, "quantity": 4, "through": false, "depth_mm": 30.0}
```

The Base Plate's two groups, each hole coloured by its group, with an arrow
for every side a tool can enter from:

![The Base Plate with four vertical holes and one cross hole, arrows marking the +Z, -Z, +Y and -Y sides they open on, beside the two hole groups step2forge reports](docs/images/hole-access.svg)

And all 58 holes of CTC 04 in their seven groups:

![NIST test part CTC 04 from above and turned over, every hole coloured by the group step2forge puts it in, with each group's diameter, quantity, depth and tool direction](docs/images/nist-ctc04-holes.svg)

And a housing as someone planning its machining reads it, NIST's FTC 07:
its 27 holes coloured by the sides a tool reaches them from, five ways in
all, on the one 5.08 mm wall the part is made of:

![NIST test part FTC 07 from the front and from the back, each hole coloured by the sides a tool reaches it from, with an arrow on every side it opens on and the faces of its one thin wall tinted](docs/images/ftc07-tool-sides.svg)

The four figures are drawn from the package's own output by
`tools/make_readme_graphics.py`.

### Feature listing (`/features`)

Per part, its holes, walls and largest faces (the three kinds are `hole`,
`wall` and `face`). Each feature has an id that hashes its geometry, so it
stays the same across re-reads and unit changes. A wall is a pair of parallel
planes or coaxial cylinders, with its thickness; a flat face comes with a u/v
frame and its extents. From the Collar of the bearing block:

```json
{"id": "hole-6e5d70a29b", "kind": "hole", "diameter_mm": 16.0, "depth_mm": 8.0, "through": true, …}
{"id": "wall-0f128ba05d", "kind": "wall", "thickness_mm": 6.0, "surface": "cylinder", "sides": ["inner", "outer"], …}
```

### Healing report (`/heal`)

Before a part is measured for features, its solid is checked and, if needed,
repaired. `L0` is the shape as uploaded, `L1` runs OpenCASCADE's `ShapeFix`,
and `L2` adds sewing. The report shows each level tried, whether it gave one
valid solid and how far it moved the geometry. Every sample model is valid as
exported:

```json
{"part": "Collar", "level": "L0", "reports": [{"level": "L0", "valid": true, "n_solids": 1, "drift": {"volume": 0.0, "area": 0.0, "bbox": 0.0}, "error": null}]}
```

### A 3D model for viewers

`--glb` (or `glb=true` over HTTP) writes the model as binary glTF. Its node
names are the component names of the bill of materials, so a viewer can link a
row to its part. The 3D export is best effort: if it fails, the bill of
materials is still returned, and over HTTP `glb_omitted` says the GLB is
missing.

### Refusals instead of guesses

When a request cannot be answered properly, the reader declines and says why,
with a code a program can act on:

```json
{"detail": {"reason": "features_failed",
  "detail": "part_not_found: no part named 'Gearbox'; parts: Base Plate, Bracket, Collar, Cover, Shaft",
  "refusal": {"code": "part_not_found", "detail": "no part named 'Gearbox'; parts: Base Plate, Bracket, Collar, Cover, Shaft"}}}
```

The other codes are `ambiguous_part`, `multi_solid_leaf`, `not_a_solid` and
`invalid_geometry`.

## Run it

| Way | Needs | Gives |
| --- | --- | --- |
| Docker | Docker | the HTTP service, and the command line inside the image |
| Conda | conda or mamba | the package in a local environment |
| Command line | either of the above | JSON, CSV and GLB files |
| HTTP | the service running | the same JSON over `POST` |
| MCP | either of the above, or a service address | tools for an AI assistant |

**Docker.** Build the image from this repository and start the service:

```sh
docker build -t step2forge .
docker run --rm -p 8100:8100 step2forge
```

<!-- docker pull line: added at the first tagged release -->

**HTTP.** From the repository root, with the service running:

```sh
curl -s localhost:8100/health
curl -s -F file=@models/hero_assembly_mm.step localhost:8100/extract -o hero.json
curl -s -F file=@models/hero_assembly_mm.step -F part=Collar localhost:8100/features
curl -s -F file=@models/hero_assembly_mm.step -F part=Collar localhost:8100/heal
curl -s -F file=@models/hero_assembly_mm.step -F glb=true localhost:8100/extract \
  | python3 -c "import json, base64, sys; open('hero.glb', 'wb').write(base64.b64decode(json.load(sys.stdin)['glb_b64']))"
```

`/health` answers `{"status":"ok","version":"0.1.0"}`. The form fields are
`unit` (`auto`, `mm`, `cm`, `m`, `in`, `ft`), `basis` (a unit, to override the
header), `glb` (`/extract` only) and `part` (`/features` and `/heal` only).

**Command line, through the image:**

```sh
docker run --rm -v "$PWD":/work -w /work step2forge \
  step2forge models/hero_assembly_mm.step --json hero.json --glb hero.glb -o hero.bom.csv
docker run --rm -v "$PWD":/work -w /work step2forge \
  step2forge-ops features models/hero_assembly_mm.step --json features.json
```

The first prints a summary and writes four files:

```
Parsed 7 BOM rows (7 unique components).
Model unit: mm (declared; volume reported in cm3).
…
Rows with no material in CAD: 5; rows with no volume: 0.
Wrote: hero.bom.csv, hero.bom.rollup.csv, hero.json, hero.glb
```

**Conda.** pythonocc-core is published on conda-forge only:

```sh
conda env create -f environment.yml
conda activate step2forge
pip install --no-deps -e .
step2forge models/hero_assembly_mm.step --json hero.json
uvicorn step2forge.service:app --port 8100
```

## Use it from an AI assistant (MCP)

`step2forge-mcp` is a [Model Context Protocol](https://modelcontextprotocol.io)
server. An assistant that speaks MCP (Claude, Cursor and others) starts it as
a command and can then answer questions such as "which parts in
`/path/to/gearbox.step` have blind holes?" from the file itself. Give it the
file's absolute path.

| Tool | Gives |
| --- | --- |
| `read_bill_of_materials` | the assembly tree and the rollup, with quantities, volumes and masses |
| `read_part_geometry` | one part's box, areas, thickness estimates and grouped holes |
| `list_features` | one part's holes, walls and largest faces, each with an id |
| `check_solids` | the healing report, per part |

All four only read.

**In Claude Code, as a plugin.** Two lines install the server and a skill that
tells Claude how to answer from it. It needs [uv](https://docs.astral.sh/uv/):

```
/plugin marketplace add modullar/step2forge
/plugin install step2forge@step2forge
```

The plugin asks which step2forge service to use, and every file Claude reads
is uploaded to it. The default is the hosted reader behind
[loopforgelab.com/step2forge](https://loopforgelab.com/step2forge/), which
deletes a file once it has answered and reads up to 20 an hour per visitor. To
keep files on your machine, start the Docker service from [Run it](#run-it)
and answer `http://localhost:8100`.

**In any other client**, add the server yourself and choose where the reading
happens:

**On your machine, with Docker.** Files stay on it. Build the image as above,
then mount the folder that holds your models at the same path, so the paths
you give the assistant are the paths the server sees. In Claude Code:

```sh
claude mcp add step2forge -- docker run -i --rm -v "$HOME/cad:$HOME/cad:ro" step2forge step2forge-mcp
```

**On your machine, with conda.** In the environment from [Run it](#run-it),
the command is `step2forge-mcp`, with no arguments.

**Through a service, with nothing to install but
[uv](https://docs.astral.sh/uv/).** Every file the assistant reads is uploaded
to the address you give. The one below is the hosted reader behind
[loopforgelab.com/step2forge](https://loopforgelab.com/step2forge/), which
deletes a file once it has answered and reads up to 20 an hour per visitor:

```sh
claude mcp add step2forge -- uvx --from "step2forge[mcp] @ git+https://github.com/modullar/step2forge" \
  step2forge-mcp --service https://extract.loopforgelab.com
```

If the first start stalls on `Building cryptography` (an Intel build of uv on a
Mac does this), add `--no-build-package cryptography` after `uvx`.

Clients configured with a JSON file take the same command:

```json
{"mcpServers": {"step2forge": {
  "command": "uvx",
  "args": ["--from", "step2forge[mcp] @ git+https://github.com/modullar/step2forge",
           "step2forge-mcp", "--service", "https://extract.loopforgelab.com"]
}}}
```

## Output

`/extract` returns `schema`, `unit`, `unit_source`, `declared_unit`, the
`extraction` (its `rows` and `rollup`) and, when asked, `glb_b64`. Every key,
its type and its unit are in [docs/output-schema.md](docs/output-schema.md). A
test extracts the sample bearing block, lists its features and heals it, and
fails if any key in those outputs, or in the service's error bodies, is
missing from that page.

## How it works

<!-- graphic: pipeline — STEP file, XCAF read, unit basis, assembly tree, per-part measurement, JSON and GLB -->

```
STEP file
  ├─ text scan: the declared unit, the products       (no kernel)
  └─ STEPCAFControl_Reader → XCAF document            (assembly structure kept)
       └─ product tree: components, parents, quantities
            └─ per part: volume, area, box, faces, holes, walls
                 └─ JSON + CSV, and GLB from the same document
```

The reader uses OpenCASCADE's XCAF document, which keeps the product
structure that a plain STEP read flattens into one shape. The HTTP service
never loads the kernel itself: each request runs the reader in a child
process, because OpenCASCADE can abort the whole process on a malformed solid.
A file that crashes or hangs the kernel costs that one request, which gets a
422 or a 504, while the service goes on serving the others. A file that makes
the kernel allocate without end is the one case the process boundary alone
does not cover: set `STEP2FORGE_CHILD_MEMORY_MB` (Linux) and the child is
stopped at that ceiling and the request gets a 422; without it, such a file
can use up the host's memory.

## Limits

- **Install.** pythonocc-core comes from conda-forge only, so there is no
  plain `pip install`. Use the Docker image or the conda environment. It runs
  on Linux (x86-64 in CI, arm64 in Docker on Apple silicon); Windows is not
  tested.
- **Licences.** step2forge's own code is Apache-2.0. The kernel it runs on,
  Open CASCADE Technology 7.8.1, is LGPL-2.1-only with the Open CASCADE
  exception 1.0, and pythonocc-core 7.8.1 is LGPL-3.0-or-later. Neither is in
  this source tree; the Docker image contains both, with the other
  conda-forge packages under their own licences. See [NOTICE](NOTICE).
- **Three feature kinds.** Holes (full turns only), walls and faces. Pockets,
  slots, bosses, threads and bends are not recognised as such.
- **Heuristics are hints.** `uniform_thickness` and `est_thickness_cm` come
  from a thin-sheet model. The sample Shaft, a solid rod, is flagged
  `uniform_thickness: true`.
- **No cost model, no changes to the geometry.** It reports geometry and the
  bill of materials. Turning those into a price is up to you.
- **Parts it cannot repair** are reported with `readable: false` and a reason,
  and get no features. They are not dropped silently.
- **Limits are per process.** The rate limit and the in-flight counts live in
  the service's memory: a restart forgets them, and several replicas each
  count on their own.
- **Very long STEP statements.** The unit and product scans read a statement
  up to 64 KB; past that it is not inspected for a unit. None of the sample
  files comes near it.

Measured on an Apple M1 with 4 CPUs given to Docker: the service image, warm,
the median of three requests.

| Model | Size | `/extract` with GLB | `/features` |
| --- | --- | --- | --- |
| `hero_assembly_mm.step` (5 distinct parts) | 112 KB | 0.46 s | 0.39 s |
| `nist_ctc_01_asme1_rd.stp` (139 faces) | 235 KB | 0.79 s | 1.21 s |
| `nist_ftc_08_asme1_rc.stp` (270 faces) | 451 KB | 1.05 s | 2.17 s |
| `nist_ctc_04_asme1_rd.stp` (517 faces) | 793 KB | 1.85 s | 5.93 s |

## When to use something else

If you need broad feature recognition on single parts without OpenCascade,
look at [quiddity](https://github.com/pzfreo/quiddity), which recognises dozens
of manufacturing feature families in pure Rust. step2forge does not use
quiddity. It is built for the assembly, the bill of materials and the numbers
per part.

## Service settings

The time limit (240 s) and the concurrency limit (2) always apply. The
`STEP2FORGE_*` settings, meant for a service on a public address, are off
unless set, so a service on a private network behaves the same without them.
All are read once at start-up, and a malformed value stops the service with
the variable's name.

| Environment variable | Default | Meaning |
| --- | --- | --- |
| `EXTRACT_TIMEOUT_S` | `240` | Seconds a request may run before its child process is killed (504). |
| `MAX_CONCURRENT_EXTRACTIONS` | `2` | Requests reading a file at once; the rest queue. |
| `STEP2FORGE_ALLOWED_ORIGINS` | empty | Comma-separated browser origins allowed to call the service (CORS). |
| `STEP2FORGE_MAX_UPLOAD_MB` | `0` | Largest request body in MB (413 above it); `0` is no cap. |
| `STEP2FORGE_RATE_LIMIT_PER_HOUR` | `0` | Requests per client address per hour over the three upload endpoints (429); `0` is off. |
| `STEP2FORGE_PUBLIC_TIMEOUT_S` | `0` | A shorter time limit for every request without the trusted token; `0` is none. |
| `STEP2FORGE_MAX_QUEUED` | `0` | Requests allowed to wait beyond the concurrency limit (503 `busy` above it); `0` is unbounded. |
| `STEP2FORGE_MAX_CONCURRENT_PER_CLIENT` | `0` | Requests one address may have in flight (429); `0` is off. |
| `STEP2FORGE_TRUSTED_PROXY_HOPS` | `0` | Reverse proxies in front that append to `X-Forwarded-For`; `0` ignores the header. |
| `STEP2FORGE_TRUSTED_TOKEN` | empty | A secret a trusted caller sends as `X-Step2forge-Token` to skip the limits above. |
| `STEP2FORGE_CHILD_MEMORY_MB` | `0` | Memory (address space) each child process may use, in MB; past it the request is a 422. Linux only; elsewhere it is logged as not applied. Applies to trusted callers too. `0` is off. |
| `STEP2FORGE_MAX_GLB_MB` | `0` | Largest GLB returned without the trusted token; a bigger one is left out and `glb_omitted` says so. `0` is off. |
| `STEP2FORGE_BODY_TIMEOUT_S` | `0` | Seconds an upload without the trusted token may take to arrive (408 `upload_too_slow` after it). `0` is off. |
| `PORT` | `8100` | The port the Docker image listens on. |

Each refusal is a JSON body with a `reason`, and the ones that ask you to wait
also send `Retry-After`. The shapes are in
[docs/output-schema.md](docs/output-schema.md#errors). Each guarded request is
logged once (logger `step2forge.service`, INFO): path, status, bytes, seconds,
reason, and the visitor as a salted hash, never its address or file name.

Every sample model reads, with its GLB, its features and its healing report,
under a child memory limit of 704 MB (measured on arm64 Linux); 2048 MB
leaves room for larger real assemblies.

### Public deployment

A starting point for an instance anyone can upload to:

```sh
STEP2FORGE_ALLOWED_ORIGINS=https://example.com   # the page that calls the service
STEP2FORGE_MAX_UPLOAD_MB=101                     # the cap counts multipart framing: admits a 100 MB file
STEP2FORGE_RATE_LIMIT_PER_HOUR=20                # uploads per visitor per hour
STEP2FORGE_PUBLIC_TIMEOUT_S=60                   # a visitor's request may run 60 s
STEP2FORGE_MAX_QUEUED=4                          # beyond the 2 running, at most 4 wait; then 503 busy
STEP2FORGE_MAX_CONCURRENT_PER_CLIENT=2           # one visitor cannot take every slot
STEP2FORGE_TRUSTED_PROXY_HOPS=1                  # one proxy (the platform's) in front
STEP2FORGE_TRUSTED_TOKEN=<random>                # e.g. openssl rand -hex 32; for your own back end
STEP2FORGE_CHILD_MEMORY_MB=2048                  # one file cannot take the host's memory
STEP2FORGE_BODY_TIMEOUT_S=120                    # a stalled upload releases its place
STEP2FORGE_MAX_GLB_MB=50                         # bounds the response a visitor can ask for
```

- **With a memory limit, set the maths library to one thread.** On a host
  with many cores, OpenBLAS reserves memory per core at start-up and every
  read fails under `STEP2FORGE_CHILD_MEMORY_MB` (`OpenBLAS error: Memory
  allocation still failed`). Set `OPENBLAS_NUM_THREADS=1` and
  `OMP_NUM_THREADS=1`; `MALLOC_ARENA_MAX=2` keeps glibc's own reservations
  small as well. Seen on a 2048 MB limit on x86_64; the hosted page runs
  with all three.

- **The proxy hop count must be right.** Too low and every visitor shares the
  proxy's address; too high and a visitor can fake `X-Forwarded-For`. To
  check it, send two requests through the public address with different
  made-up `X-Forwarded-For` values (`203.0.113.9`, then `203.0.113.10`): with
  the right count, both log the same `client=` hash and use up the same rate
  limit, because both are counted under your real address.
- **One replica.** The rate limit and the in-flight counts live in one
  process's memory; several replicas each count on their own.
- **Memory.** Give the container at least 2 × `STEP2FORGE_CHILD_MEMORY_MB`
  + 1 GB (two children run at once, plus the service).
- **Disk.** Each request in flight holds its upload twice for a moment (the
  parser's spool and the request's copy) plus the outputs: allow about
  2 × the upload cap per request in flight, on ephemeral disk.
- **Spend.** Set a spend cap on the host; the limits bound abuse per visitor,
  not in total.

## Sample models and credits

`models/` holds the STEP files used by the tests and the examples above. Their
origin and terms are in [models/MODELS.md](models/MODELS.md).

- **NIST test models** (`nist_*`). Test models courtesy of the National
  Institute of Standards and Technology (NIST), MBE PMI Validation and
  Conformance Testing project. NIST has not reviewed, recommended or endorsed
  step2forge. The files are provided as is, without warranty of any kind.
- **Generated models** (the bearing block, the bent bracket and channel, the
  inch plate), built by this project's own scripts in
  `src/step2forge/samples/` and released under Apache-2.0 with the rest of the
  repository.
- **[pythonocc-core](https://github.com/tpaviot/pythonocc-core)**
  (LGPL-3.0-or-later) and **[Open CASCADE Technology](https://dev.opencascade.org)**
  (LGPL-2.1-only with the Open CASCADE exception 1.0) do the geometry.

### What comes from elsewhere

Everything step2forge measures rests on other people's work, and none of it is
copied into this repository:

| From | What it does here | Licence |
|---|---|---|
| [Open CASCADE Technology](https://dev.opencascade.org) 7.8.1 | The CAD kernel: reads the STEP file, holds the assembly tree, computes volumes, areas and boxes, classifies faces, meshes the 3D model | LGPL-2.1-only with the Open CASCADE exception 1.0 |
| [pythonocc-core](https://github.com/tpaviot/pythonocc-core) 7.8.1 | The Python bindings to that kernel | LGPL-3.0-or-later |
| [FastAPI](https://fastapi.tiangolo.com), [Starlette](https://www.starlette.io), [Uvicorn](https://www.uvicorn.org), [python-multipart](https://github.com/Kludex/python-multipart) | The HTTP service (optional) | MIT, BSD-3-Clause, BSD-3-Clause, Apache-2.0 |
| [openpyxl](https://openpyxl.readthedocs.io) | The spreadsheet output (optional) | MIT |
| [NumPy](https://numpy.org) | Rendering this README's figures only | BSD-3-Clause |
| NIST MBE PMI test models | Four of the sample models in `models/` | Published by NIST without a formal licence, as is |

What is written here is what sits on top of the kernel: the walk that turns
the assembly tree into a bill of materials with quantities, the unit
detection and its override, the per-part signals, the hole grouping and tool
directions, the feature listing, the healing report, the refusals, and the
service with its limits.

[quiddity](https://github.com/pzfreo/quiddity) is the project that showed how
a geometry reader can be published well; step2forge uses none of its code or
data.

## Contributing and licence

To add commands or routes of your own on top of this package, see
[docs/extending.md](docs/extending.md).

[CONTRIBUTING.md](CONTRIBUTING.md) covers the two test lanes and how to add a
sample model; [CHANGELOG.md](CHANGELOG.md) lists what changed. Apache-2.0: see
[LICENSE](LICENSE) and [NOTICE](NOTICE).

## Made by LoopForge Lab

step2forge is made by [LoopForge Lab](https://loopforgelab.com), which builds
cost-estimation tools for manufactured products and uses step2forge to read the
CAD files they start from.
