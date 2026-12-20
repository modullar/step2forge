# Output schema

Every key the service and the command line return, with its type, its unit and
what it means. All examples are real responses from the service image on the
sample models in `models/`, trimmed where marked `…`.
`tests/test_output_schema_doc.py` extracts a sample model on the real kernel and
fails if a key in the output is missing from this page.

Types are JSON types. `null` means "not measured" or "does not apply"; it is
never a stand-in for zero.

## Units

The unit is part of the key name wherever a value has one:

| Suffix | Unit | Used for |
| --- | --- | --- |
| `_cm3` | cubic centimetres | volumes in the bill of materials |
| `_cm2` | square centimetres | areas in `geometry` |
| `_cm` | centimetres | lengths in `geometry` |
| `_mm`, `_mm2` | millimetres, square millimetres | everything about holes, walls and faces |
| `_kg` | kilograms | masses |

These output units are the same whatever unit the file declares. `unit` only
says how the file's numbers were read, not what the output is in. `sa_to_vol` is in
1/cm. Direction vectors (`axis`, `normal`, `u_axis`, …) are unit vectors in
the part's own coordinate frame.

## `POST /extract`

The bill of materials. Form fields: `file` (the STEP file), `unit`
(`auto`, `mm`, `cm`, `m`, `in`, `ft`; default `auto`), `basis` (one of the
units, or empty) and `glb` (`true` to include the 3D model).

| Key | Type | Meaning |
| --- | --- | --- |
| `schema` | integer | Layout version of the response, `1`. |
| `unit` | string | The length unit the file's numbers were read in. |
| `unit_source` | string | How `unit` was chosen (see below). |
| `declared_unit` | string or null | The unit the file's header declares, from a text scan; `null` when it declares none the reader understands. Reported even when `basis` overrides it. |
| `extraction` | object | The extraction itself, as the command line writes it with `--json`. |
| `glb_b64` | string | Only with `glb=true`: the model as binary glTF (GLB), base64-encoded. Absent when `glb_omitted` is present. |
| `glb_omitted` | string | Only with `glb=true`, when no GLB is returned, and why: `"3D export failed"` when the export made no GLB or the process did not exit cleanly after writing the bill of materials (which is still returned, with status 200), or `"larger than N MB"` when the GLB is over `STEP2FORGE_MAX_GLB_MB` for a caller without the trusted token. Absent when `glb` was not asked for. |

`unit_source` is one of:

| Value | Meaning |
| --- | --- |
| `declared` | `unit=auto`, and the file declares a unit. |
| `assumed_mm` | `unit=auto`, and the file declares none: read as millimetres, with a `unit_undeclared` note on the top row. |
| `explicit` | A `unit` was named. OpenCASCADE converts the file's declared unit into it, so volumes come out the same for every `unit`. |
| `override` | A `basis` was named: the file's numbers are read as that unit whatever the header says. This is the fix for a header that is wrong. |

Example: the inch-modelled plate, as declared and with its header overridden
to millimetres (`basis=mm`). The second reading is 16,387 (25.4³) times smaller.

```
unit=in  unit_source=declared  declared_unit=in  net_volume_cm3=24.17839693846635
unit=mm  unit_source=override  declared_unit=in  net_volume_cm3=0.0014754563073938291
```

### `extraction`

| Key | Type | Meaning |
| --- | --- | --- |
| `schema` | integer | Layout version of the extraction, `1`. |
| `source_file` | string | The uploaded file's name (base name only). |
| `unit` | string | As above. |
| `unit_source` | string | As above. |
| `rows` | array | The assembly tree, one row per component under each parent, depth first. |
| `rollup` | array | One entry per distinct component, with its total quantity over the whole tree. |

### `rows[]`

| Key | Type | Unit | Meaning |
| --- | --- | --- | --- |
| `level` | integer | | Depth in the tree; `0` is a top-level component. |
| `component` | string | | The component's name from the file. |
| `parent` | string | | The parent component's name; empty at level 0. |
| `quantity` | integer | | How many times the component occurs in one instance of its parent. |
| `net_volume_cm3` | number or null | cm³ | Volume of one instance. An assembly's is the sum of its children's. |
| `material` | string or null | | The material name the CAD file carries, if any. |
| `net_mass_kg` | number or null | kg | Mass of one instance: volume times the density of `material` in `materials_density.csv`. `null` when there is no material, the material is not in the table, or there is no volume. Never guessed. |
| `notes` | array of strings | | Flags about this row, in plain words (examples below). |
| `geometry` | object or null | | Per-part geometry signals; `null` for an assembly, and for a part whose measurement failed as a whole. |

Notes the reader writes include `no material in CAD`,
`material '<name>' not in density table: no mass`,
`rolled mass incomplete (a sub-part lacks mass/density)`,
`non-solid geometry (shell/surface): no volume`,
`unit_undeclared: no length unit declared in the STEP file; assumed mm`,
`reference_geometry_ignored: …` and `duplicate_geometry_ignored: …`. The last
two go on the top row of a file that describes a single product:

- `reference_geometry_ignored: N non-solid shape(s) in the STEP file was/were
  not priced — it carries / they carry no volume (…)`: the file holds
  surfaces or wireframes (construction geometry) beside its solids. They get
  no row of their own and add nothing to the volume. "Not priced" means only
  that: no row and no volume.
- `duplicate_geometry_ignored: the file repeats already-priced solid geometry
  N time(s); each body was counted once`: the same solid, at the same place,
  appears more than once in the file (for example a body on its own and again
  inside a compound). "Already-priced" means already counted in a row's
  volume: the repeat adds no row and no volume, so the body is not counted
  twice.

### `rows[].geometry`

Measured on the part's solid. Each signal is measured on its own; if one
fails it is `null` and the reason goes into this object's `notes`.

| Key | Type | Unit | Meaning |
| --- | --- | --- | --- |
| `bbox_cm` | array of 3 numbers | cm | Bounding-box extents along the part's X, Y and Z axes. OpenCASCADE pads the box by the shape tolerance (here 2e-8 cm). |
| `fill_ratio` | number or null | | Net volume over bounding-box volume. A solid block is near 1. |
| `surface_area_cm2` | number or null | cm² | Total surface area. |
| `sa_to_vol` | number or null | 1/cm | Surface area over volume. |
| `face_type_histogram` | object | | Face count per surface type: `plane`, `cylinder`, `cone`, `sphere`, `torus`, `bspline`, `other`. |
| `uniform_thickness` | boolean or null | | A plausibility flag that the part is a thin, even-walled part: the estimate below is at most the smallest extent (with 5% slack) and at most 10% of the largest. A hint, not a measurement. |
| `est_thickness_cm` | number or null | cm | Wall estimate from a thin-sheet model: 2 × volume / surface area. Meaningless for chunky parts. |
| `hole_count` | integer or null | | Distinct (axis, diameter) groups of concave cylindrical faces. A counterbore counts once per diameter. |
| `notes` | array of strings | | Signals that could not be measured, and why. |
| `cut_length_cm` | number or null | cm | Total edge length around the largest flat face, holes included; `null` with no flat face. |
| `flat_face_area_cm2` | number or null | cm² | Area of the largest flat face. |
| `blank_thickness_cm` | number or null | cm | Volume over the largest flat face's area. Exact for a part prismatic through its thickness; large for a rod or a tube, which is the useful answer there. |
| `hole_groups` | array | | Full-turn holes, grouped (below). |

### `rows[].geometry.hole_groups[]`

Holes with the same diameter, axis, open sides and depth form one group. Every full-turn hole is counted; partial arcs (bend radii, fillets) are not holes.

| Key | Type | Unit | Meaning |
| --- | --- | --- | --- |
| `diameter_mm` | number | mm | Hole diameter. |
| `axis` | array of 3 numbers | | The hole axis, a unit vector. |
| `directions` | array of strings | | The sides a tool reaches the hole from: `+X` … `-Z` for an axis-aligned hole, `other` for any other axis. A through hole has two. |
| `direction_vectors` | array of vectors | | The same directions as unit vectors, so an `other` stays countable. |
| `quantity` | integer | | How many holes are in this group. |
| `through` | boolean | | Open at both ends: a tool of the hole's diameter can leave through each end. |
| `depth_mm` | number or null | mm | Depth of a blind hole; `null` when `through`. |

An excerpt from `hero_assembly_mm.step` (the bearing block; the Collar occurs
twice in the Shaft Assembly):

```json
{
  "level": 2,
  "component": "Collar",
  "parent": "Shaft Assembly",
  "quantity": 2,
  "net_volume_cm3": 3.3175218421908963,
  "material": null,
  "net_mass_kg": null,
  "notes": ["no material in CAD"],
  "geometry": {
    "bbox_cm": [0.8000000199999999, 2.80000002, 2.80000002],
    "fill_ratio": 0.5289415994674243,
    "surface_area_cm2": 19.352210746113855,
    "sa_to_vol": 5.833333333333422,
    "face_type_histogram": {"plane": 2, "cylinder": 2, "cone": 0, "sphere": 0, "torus": 0, "bspline": 0, "other": 0},
    "uniform_thickness": false,
    "est_thickness_cm": 0.34285714285713764,
    "hole_count": 1,
    "notes": [],
    "cut_length_cm": 13.82300767579509,
    "flat_face_area_cm2": 4.146902302738527,
    "blank_thickness_cm": 0.8000000000000181,
    "hole_groups": [
      {"diameter_mm": 16.0, "axis": [1.0, 0.0, 0.0], "directions": ["+X", "-X"],
       "direction_vectors": [[1.0, 0.0, 0.0], [-1.0, 0.0, 0.0]],
       "quantity": 1, "through": true, "depth_mm": null}
    ]
  }
}
```

### `rollup[]`

| Key | Type | Unit | Meaning |
| --- | --- | --- | --- |
| `component` | string | | The component's name. |
| `kind` | string | | `part` or `assembly`. |
| `total_qty` | integer | | Occurrences in the whole tree: quantities multiplied down from the top. |
| `unit_net_volume_cm3` | number or null | cm³ | Volume of one instance. |
| `unit_net_mass_kg` | number or null | kg | Mass of one instance, when it resolves. |
| `material` | string or null | | As in `rows`. |

```json
{"component": "Collar", "kind": "part", "total_qty": 2, "unit_net_volume_cm3": 3.3175218421908963, "unit_net_mass_kg": null, "material": null}
```

## `POST /features`

The holes, walls and faces of each part. Form fields: `file`, `unit`, `basis`
as for `/extract`, and `part` (a part name; empty means every part).

| Key | Type | Meaning |
| --- | --- | --- |
| `schema` | integer | `1`. |
| `unit`, `unit_source`, `declared_unit` | | As for `/extract`. |
| `parts` | array | One entry per distinct part (leaf) of the assembly. |

### `parts[]`

| Key | Type | Meaning |
| --- | --- | --- |
| `part` | string | The part's name. |
| `readable` | boolean | Whether its solid could be read and, if needed, repaired. |
| `reason` | string or null | When not `readable`: the refusal code (`multi_solid_leaf`, `not_a_solid`, `invalid_geometry`). |
| `n_faces` | integer | Faces on the solid (`0` when not readable). |
| `heal_level` | string | The repair level the solid was read at, `L0` to `L2` (see `/heal`). |
| `features` | array | The part's features, sorted by `id`: at most 40 holes and walls, and at most 12 faces, largest first. |

### `parts[].features[]`

Every feature carries every key; the ones that do not apply to its `kind` are `null`.

| Key | Type | Unit | Applies to | Meaning |
| --- | --- | --- | --- | --- |
| `id` | string | | all | `<kind>-` and 10 hex digits of a hash of the feature's geometry in mm. The same feature gets the same id after a re-read or a unit change. |
| `kind` | string | | all | `hole`, `wall` or `face`. |
| `diameter_mm` | number | mm | hole | Diameter. |
| `depth_mm` | number | mm | hole | Length of the bore along its axis. |
| `through` | boolean | | hole | No floor or drill point was found. A counterbore is through here and blind in `hole_groups`, which asks whether a tool can leave at each end. |
| `thickness_mm` | number | mm | wall | Distance between the wall's two sides. |
| `surface` | string | | wall, face | `plane` or `cylinder`. |
| `sides` | array of strings | | wall | The wall's two sides: `["neg", "pos"]` for a plane wall, `["inner", "outer"]` for a cylinder wall. |
| `default_side` | string | | wall | The side `area_mm2` is measured on. |
| `area_mm2` | number | mm² | wall, face | Area of the default side, or of the face. |
| `normal` | vector | | flat face | Outward normal. |
| `origin_mm` | array of 3 numbers | mm | flat face | Corner of the face's frame. |
| `u_axis`, `v_axis` | vector | | flat face | In-face axes, as close to the world axes as the face allows. |
| `u_extent_mm`, `v_extent_mm` | number | mm | flat face | Extent of the face along `u_axis` and `v_axis` from `origin_mm`. |

A cylindrical outer face is listed with `surface` `cylinder` and no frame.

From the Collar of `hero_assembly_mm.step`:

```json
{"part": "Collar", "readable": true, "reason": null, "n_faces": 4, "heal_level": "L0", "features": [
  {"id": "face-0391a1ee26", "kind": "face", "surface": "plane", "area_mm2": 414.6902302738526,
   "normal": [-1.0, -0.0, -0.0], "origin_mm": [0.0, -14.0, -14.0], "u_axis": [0.0, 1.0, 0.0],
   "v_axis": [0.0, 0.0, 1.0], "u_extent_mm": 28.0, "v_extent_mm": 28.0, …},
  …
  {"id": "hole-6e5d70a29b", "kind": "hole", "diameter_mm": 16.0, "depth_mm": 8.0, "through": true, …},
  {"id": "wall-0f128ba05d", "kind": "wall", "thickness_mm": 6.0, "surface": "cylinder",
   "sides": ["inner", "outer"], "default_side": "inner", "area_mm2": 402.12385965952, …}
]}
```

## `POST /heal`

A diagnostic: what each repair level does to each part. Same form fields as
`/features`. The levels, cheapest first:

* `L0`: the solid as uploaded, checked only.
* `L1`: OpenCASCADE's `ShapeFix_Shape` (orientation, small gaps, wire order).
* `L2`: L1 plus sewing and `ShapeFix_Solid`, for faces that arrived unsewn.

A part valid at `L0` is not run through L1 or L2.

| Key | Type | Meaning |
| --- | --- | --- |
| `schema`, `unit`, `unit_source`, `declared_unit` | | As for `/features`. |
| `parts` | array | One entry per distinct part. |

### `parts[]` (heal)

| Key | Type | Meaning |
| --- | --- | --- |
| `part` | string | The part's name. |
| `level` | string or null | The lowest level that gives one valid solid within the drift limits; `null` when none does. |
| `reports` | array | One report per level tried, in order. |

### `parts[].reports[]`

| Key | Type | Meaning |
| --- | --- | --- |
| `level` | string | `L0`, `L1` or `L2`. |
| `valid` | boolean | OpenCASCADE's validity check on the result. |
| `n_solids` | integer | Distinct solids in the result; one is wanted. |
| `drift` | object or null | Relative change against the upload: `volume`, `area`, and `bbox` (the largest change of one extent). `0.0` throughout at L0. `null` when it could not be measured. A level is accepted only when `area` and `bbox` drift are at most 0.001. Volume is reported but not judged, because an invalid shape's volume is no measurement. |
| `error` | string or null | The exception a level raised, if it failed outright. |

Every sample model is valid as exported:

```json
{"part": "Base Plate", "level": "L0", "reports": [
  {"level": "L0", "valid": true, "n_solids": 1, "drift": {"volume": 0.0, "area": 0.0, "bbox": 0.0}, "error": null}]}
```

A cube with one face flipped (built by `step2forge.samples.make_defect_fixtures`,
and reported by `step2forge.heal` directly): L0 is invalid, L1 repairs it.
The volume drift is 0.5 because the flipped cube measured half its volume.

```json
[{"level": "L0", "valid": false, "n_solids": 1, "drift": {"volume": 0.0, "area": 0.0, "bbox": 0.0}, "error": null},
 {"level": "L1", "valid": true, "n_solids": 1, "drift": {"volume": 0.5, "area": 0.0, "bbox": 0.0}, "error": null},
 {"level": "L2", "valid": true, "n_solids": 1, "drift": {"volume": 0.5, "area": 0.0, "bbox": 0.0}, "error": null}]
```

## `GET /health`

```json
{"status": "ok", "version": "0.1.0"}
```

It never touches the kernel and never waits for a request slot.

## Errors

Every error the service itself answers, and every error caused by what a
request contains, is `{"detail": {...}}` with at least `reason` (a code) and
`detail` (a sentence):

| Status | `reason` | Extra keys | When |
| --- | --- | --- | --- |
| 422 | `extraction_failed`, `features_failed`, `heal_failed` | `refusal` (features, heal) | The file could not be read, the reader declined a request, or its process failed: a nonzero exit, a crash, or (with `STEP2FORGE_CHILD_MEMORY_MB`) running out of memory, when `detail` reads `extractor failed: ran out of memory (limit N MB)` or `… stopped by SIGSEGV, most likely out of memory (limit N MB)`, each followed by `: ` and the tail of what the process printed, if anything. |
| 504 | `extraction_timeout`, `features_timeout`, `heal_timeout` | | The request ran past its time limit and its process was killed. |
| 422 | `invalid_request` | | A form field is missing or has a value of the wrong type, e.g. no `file`, or `glb=perhaps`. `detail` names the field: `file: Field required`. |
| 400 | `invalid_request` | | The multipart body cannot be parsed, or holds more than 1000 fields (`Too many fields. Maximum number of fields is 1000.`). |
| 408 | `upload_too_slow` | `timeout_s` | The body did not arrive within `STEP2FORGE_BODY_TIMEOUT_S`. |
| 413 | `file_too_large` | `max_mb` | The upload is over `STEP2FORGE_MAX_UPLOAD_MB`. |
| 429 | `rate_limited` | `retry_after_s` | Over `STEP2FORGE_RATE_LIMIT_PER_HOUR`. Also sends `Retry-After`. |
| 429 | `too_many_concurrent` | `retry_after_s` | Over `STEP2FORGE_MAX_CONCURRENT_PER_CLIENT` requests in flight from one address. Also sends `Retry-After`. |
| 503 | `busy` | `retry_after_s` | The queue is full (`STEP2FORGE_MAX_QUEUED`). Also sends `Retry-After`. |

A path that does not exist and a method a path does not take keep the web
framework's own body, where `detail` is a string: 404
`{"detail": "Not Found"}` and 405 `{"detail": "Method Not Allowed"}` (with an
`Allow` header).

A refusal is the reader declining rather than guessing. It carries `code` and
`detail`; the codes are `part_not_found`, `ambiguous_part`,
`multi_solid_leaf`, `not_a_solid` and `invalid_geometry`.

```json
{"detail": {"reason": "features_failed",
  "detail": "part_not_found: no part named 'Gearbox'; parts: Base Plate, Bracket, Collar, Cover, Shaft",
  "refusal": {"code": "part_not_found",
              "detail": "no part named 'Gearbox'; parts: Base Plate, Bracket, Collar, Cover, Shaft"}}}
```

The other shapes, as the service returned them:

```json
{"detail": {"reason": "extraction_failed", "detail": "extractor failed: rc=1: ERROR: STEP read failed (status=3) for: notastep.step"}}
{"detail": {"reason": "extraction_failed", "detail": "extractor failed: stopped by SIGSEGV, most likely out of memory (limit 1536 MB)"}}
{"detail": {"reason": "invalid_request", "detail": "file: Field required"}}
{"detail": {"reason": "upload_too_slow", "detail": "the upload did not arrive within 120s", "timeout_s": 120}}
{"detail": {"reason": "extraction_timeout", "detail": "extraction timed out after 1s"}}
{"detail": {"reason": "file_too_large", "detail": "the upload is larger than the 1 MB limit", "max_mb": 1}}
{"detail": {"reason": "rate_limited", "detail": "too many requests; try again in 3599s", "retry_after_s": 3599}}
{"detail": {"reason": "too_many_concurrent", "detail": "you already have 1 uploads in progress; try again in 15s", "retry_after_s": 15}}
{"detail": {"reason": "busy", "detail": "the service is busy; try again in 15s", "retry_after_s": 15}}
```

## Command line

`step2forge FILE --json OUT.json` writes the `extraction` object above.
It also writes the bill of materials as CSV (`FILE.bom.csv`, or the path given
with `-o`) and a rollup CSV beside it (`….rollup.csv`); `--glb OUT.glb` writes
the 3D model and `--xlsx` a workbook. The CSV columns are fixed:

```
Level,Component,Parent,Quantity,Net volume (cm3),Material (from CAD),Net mass (kg),Make/Buy,Material grade,Buy-part price,Wear-part flag,Replacement interval,Notes
```

The first seven come from the CAD file. The next five are left blank, for a
person or an ERP system to fill in. `Notes` joins the row's notes with `; `.

`step2forge-ops features FILE --json OUT.json` and `step2forge-ops heal …` write
the `/features` and `/heal` payloads (without `declared_unit`). A refusal is
written as `{"refusal": {"code", "detail"}}` with exit status 3.
