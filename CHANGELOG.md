# Changelog

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and the version numbers follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- MCP server (`step2forge-mcp`): an AI assistant reads the bill of materials,
  a part's geometry and features, and the healing report from STEP files on
  disk, on the local kernel or through a step2forge service (`--service URL`).
- Claude Code plugin (`plugin/`, listed by `.claude-plugin/marketplace.json`):
  installs the MCP server and a skill for answering from it.

## [0.1.0] - 2026-12-19

The first release.

### Added

- Bill of materials from a STEP assembly: the component tree with quantities
  per parent, a rollup with total quantities, volume per part and per
  assembly, and mass where the CAD material resolves in an editable density
  table. Written as JSON, CSV, a rollup CSV and, optionally, an XLSX workbook.
- The length unit as declared, explicit, assumed or overridden
  (`unit_source`), with `--basis` to read a file whose header is wrong.
- Geometry signals per part: bounding box, fill ratio, surface area,
  surface-to-volume ratio, face-type histogram, hole count, cut length and
  area of the largest flat face, and two thickness estimates.
- Hole groups per part: diameter, axis, the sides a tool reaches each hole
  from, through or blind, and depth.
- Feature listing (`step2forge-ops features`, `/features`): holes, walls and
  faces with ids that hash their geometry.
- Healing report (`step2forge-ops heal`, `/heal`) over repair levels L0 to L2.
- GLB export whose node names match the bill of materials.
- HTTP service (`/health`, `/extract`, `/features`, `/heal`) that runs each
  request in its own process, with optional limits for a public address:
  allowed origins, upload size, rate limit, a shorter time limit for untrusted
  callers, a queue bound, a per-client cap, a trusted token, a memory ceiling
  per child process, a GLB size cap and an upload deadline. One log line per
  request.
- Extension points for an application built on the package: its own
  commands and arguments on the ops command line, feature annotations, extra
  refusal codes, and HTTP routes that reuse `run_op`, optionally reachable
  only with the trusted token (docs/extending.md).
- Docker image, conda environment and CI with a plain lane and a real-kernel
  lane that fails on any skipped test.
- Sample models: four NIST MBE PMI test models and four generated ones,
  including a bearing-block assembly.
