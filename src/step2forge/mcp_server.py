"""MCP server: an assistant reads the STEP files on your disk.

It speaks the Model Context Protocol over stdin and stdout, so an MCP client
(Claude, Cursor and others) starts it as a command, and it offers four
read-only tools: the bill of materials, one part's geometry, one part's
features and the healing report.

It adds no reading of its own. Every tool sends the file to the routes of
``step2forge.service``:

* by default to an app inside this process, so files stay on the machine. That
  needs pythonocc-core, and each read still runs in a child process with the
  service's time limit, so a file that crashes the kernel costs one call;
* with ``--service URL`` to a running service. That needs no kernel here, but
  every file a tool is pointed at is uploaded there, and the tools say so.

    step2forge-mcp [--service URL]

Nothing but protocol messages may go to stdout; logs go to stderr.
"""

from __future__ import annotations

import argparse
import importlib.util
import sys
from collections import OrderedDict
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import Field

import step2forge

SUFFIXES = (".step", ".stp")
# Every STEP file starts with this; a comment may come before it.
MAGIC = b"ISO-10303-21"
MAGIC_WITHIN_BYTES = 4096
# Extractions kept, so asking about several parts of one file reads it once.
KEPT_EXTRACTIONS = 4
# Part names listed in an error.
MAX_NAMES = 50
# Longer than the service's own default limit, so its answer arrives first.
SERVICE_TIMEOUT = httpx.Timeout(300.0, connect=15.0)

NO_KERNEL = (
    "pythonocc-core, the CAD kernel step2forge reads with, is not installed here. Run "
    "step2forge-mcp from the Docker image or the conda environment, or start it with "
    "--service URL to send files to a running step2forge service."
)

StepPath = Annotated[
    str, Field(description="Absolute path of a .step or .stp file on the machine running this.")
]
PartName = Annotated[
    str, Field(description="A component name exactly as the bill of materials gives it.")
]
Basis = Annotated[
    Literal["mm", "cm", "m", "in", "ft"] | None,
    Field(
        description="Only for a file whose header declares the wrong unit: "
        "read its numbers as this unit instead."
    ),
]


def kernel_installed() -> bool:
    """Whether pythonocc-core is here, without loading it into this process."""
    return importlib.util.find_spec("OCC") is not None


def step_file(path: str) -> Path:
    """``path`` as a file worth reading, or a ``ToolError`` saying why not.

    The path comes from a model and the file may be about to leave the
    machine, so only something that is a STEP file by name and by content is
    accepted.
    """
    file = Path(path).expanduser()
    if not file.is_absolute():
        raise ToolError(f"give an absolute path, not {path!r}")
    if file.suffix.lower() not in SUFFIXES:
        raise ToolError(f"{path} is not named .step or .stp")
    if not file.is_file():
        raise ToolError(
            f"no file at {path} (a server running in a container sees only the folders "
            "mounted into it)"
        )
    try:
        with file.open("rb") as fh:
            head = fh.read(MAGIC_WITHIN_BYTES)
    except OSError as exc:
        raise ToolError(f"cannot open {path}: {exc.strerror}") from exc
    if MAGIC not in head:
        raise ToolError(f"{path} is not a STEP file: it does not start with ISO-10303-21")
    return file


def _error_text(response: httpx.Response) -> str:
    """What the service said went wrong, in one line."""
    try:
        detail = response.json()["detail"]
    except (ValueError, KeyError, TypeError):
        detail = None
    if not isinstance(detail, dict):
        return f"the service answered {response.status_code}: {detail or response.text[:200]}"
    text = f"{detail.get('reason')}: {detail.get('detail', 'request refused')}"
    if "retry_after_s" in detail:
        text += f" (retry after {detail['retry_after_s']} s)"
    return text


class Reader:
    """Sends files to a step2forge service: ``app`` in this process, or the
    one at ``service_url``."""

    def __init__(self, service_url: str | None, app: Any) -> None:
        self.service_url = service_url
        self._app = app
        self._extractions: OrderedDict[tuple, dict] = OrderedDict()

    def _client(self) -> httpx.AsyncClient:
        if self.service_url:
            return httpx.AsyncClient(base_url=self.service_url, timeout=SERVICE_TIMEOUT)
        if self._app is None:
            if not kernel_installed():
                raise ToolError(NO_KERNEL)
            from step2forge.service import create_app

            self._app = create_app()
        transport = httpx.ASGITransport(app=self._app, raise_app_exceptions=False)
        return httpx.AsyncClient(base_url="http://step2forge", transport=transport, timeout=None)

    async def post(self, route: str, file: Path, fields: dict[str, str | None]) -> dict:
        data = {name: value for name, value in fields.items() if value}
        async with self._client() as client:
            try:
                with file.open("rb") as fh:
                    response = await client.post(route, data=data, files={"file": (file.name, fh)})
            except httpx.TimeoutException as exc:
                raise ToolError(f"{self.service_url} did not answer in time") from exc
            except httpx.TransportError as exc:
                raise ToolError(f"could not reach {self.service_url}: {exc}") from exc
        if response.status_code != 200:
            raise ToolError(_error_text(response))
        return response.json()

    async def extraction(self, path: str, basis: str | None) -> dict:
        """``/extract`` for a file, kept until the file changes on disk."""
        file = step_file(path)
        stat = file.stat()
        key = (file, stat.st_mtime_ns, stat.st_size, basis)
        if key not in self._extractions:
            self._extractions[key] = await self.post("/extract", file, {"basis": basis})
            if len(self._extractions) > KEPT_EXTRACTIONS:
                self._extractions.popitem(last=False)
        return self._extractions[key]


def _units(answer: dict) -> dict:
    return {key: answer.get(key) for key in ("unit", "unit_source", "declared_unit")}


def _part_variants(extraction: dict, part: str) -> list[dict]:
    """The part's measurements, once per distinct geometry, each with the
    places it is used: a part repeated across an assembly is one entry."""
    variants: list[dict] = []
    for row in extraction["rows"]:
        if row["component"] != part:
            continue
        place = {"parent": row["parent"], "quantity": row["quantity"]}
        measured = {k: v for k, v in row.items() if k not in ("level", "parent", "quantity")}
        for variant in variants:
            if {k: v for k, v in variant.items() if k != "used_in"} == measured:
                variant["used_in"].append(place)
                break
        else:
            variants.append({**measured, "used_in": [place]})
    return variants


def _check_is_part(extraction: dict, part: str) -> None:
    kinds = {entry["component"]: entry["kind"] for entry in extraction["rollup"]}
    if kinds.get(part) == "assembly":
        raise ToolError(f"{part!r} is an assembly; ask for one of the parts in it")
    if part not in kinds:
        names = [name for name, kind in kinds.items() if kind == "part"]
        more = f" and {len(names) - MAX_NAMES} more" if len(names) > MAX_NAMES else ""
        raise ToolError(f"no part named {part!r}; parts: {', '.join(names[:MAX_NAMES])}{more}")


def create_server(service_url: str | None = None, *, app: Any = None) -> MCPServer:
    """The server, reading through ``service_url`` when given, otherwise
    through ``app`` (by default ``service.create_app()``, built from the
    environment on the first read)."""
    service_url = service_url.rstrip("/") if service_url else None
    reader = Reader(service_url, app)
    server = MCPServer(
        "step2forge",
        version=step2forge.__version__,
        website_url="https://github.com/modullar/step2forge",
        instructions=(
            "Reads STEP (.step, .stp) CAD files. Start with read_bill_of_materials: the other "
            "tools take part names from it. Units are in the key names (_cm3, _cm2, _cm, _mm, "
            "_kg). null means not measured, never zero."
        ),
    )
    where = f" The file is uploaded to {service_url} to be read." if service_url else ""

    def tool(title: str, description: str):
        return server.tool(
            title=title,
            description=description + where,
            annotations=ToolAnnotations(
                read_only_hint=True, idempotent_hint=True, open_world_hint=bool(service_url)
            ),
        )

    @tool(
        "Read bill of materials",
        "The bill of materials of a STEP file: `rows` is the assembly tree, depth first, with "
        "each component's quantity per parent, volume, material and mass; `rollup` has one entry "
        "per distinct component with its total quantity. Mass is null unless the file names a "
        "known material. When a list is shorter than its `_total`, raise max_rows.",
    )
    async def read_bill_of_materials(
        path: StepPath,
        basis: Basis = None,
        max_rows: Annotated[int, Field(ge=1, description="Longest list returned.")] = 200,
    ) -> dict[str, Any]:
        answer = await reader.extraction(path, basis)
        extraction = answer["extraction"]
        rows, rollup = extraction["rows"], extraction["rollup"]
        return {
            "file": Path(path).name,
            **_units(answer),
            "rows_total": len(rows),
            "rows": [{k: v for k, v in r.items() if k != "geometry"} for r in rows[:max_rows]],
            "rollup_total": len(rollup),
            "rollup": rollup[:max_rows],
        }

    @tool(
        "Read part geometry",
        "One part's measurements: volume, bounding box, surface area, face types, thickness "
        "estimates, and its holes grouped by diameter, axis, depth and the sides a tool reaches "
        "them from, with where the part is used. Several `variants` means different parts share "
        "the name.",
    )
    async def read_part_geometry(
        path: StepPath, part: PartName, basis: Basis = None
    ) -> dict[str, Any]:
        answer = await reader.extraction(path, basis)
        _check_is_part(answer["extraction"], part)
        return {**_units(answer), "variants": _part_variants(answer["extraction"], part)}

    @tool(
        "List features",
        "One part's individual holes, walls and largest faces, each with its dimensions in "
        "millimetres, its position and an id that stays the same when the file is read again. "
        "Pockets, slots, threads and bends are not recognised.",
    )
    async def list_features(path: StepPath, part: PartName, basis: Basis = None) -> dict[str, Any]:
        return await reader.post("/features", step_file(path), {"part": part, "basis": basis})

    @tool(
        "Check solids",
        "Whether each part is one valid solid, the repair levels tried (L0 as exported, L1 "
        "fixed, L2 sewn) and how far each moved the geometry. Without `part`, every part. "
        "The file itself is never changed.",
    )
    async def check_solids(path: StepPath, part: PartName | None = None) -> dict[str, Any]:
        return await reader.post("/heal", step_file(path), {"part": part})

    return server


def _service_url(text: str) -> str:
    url = urlsplit(text)
    if url.scheme not in ("http", "https") or not url.hostname:
        raise argparse.ArgumentTypeError(f"{text!r} must start with http:// or https://")
    return text


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="step2forge-mcp", description="An MCP server that reads STEP files, over stdio."
    )
    parser.add_argument(
        "--service",
        metavar="URL",
        type=_service_url,
        help="upload files to this step2forge service instead of reading them on this machine",
    )
    args = parser.parse_args(argv)
    create_server(args.service).run("stdio")
    return 0


if __name__ == "__main__":
    sys.exit(main())
