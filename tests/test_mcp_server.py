"""The MCP server, driven by a real MCP client.

Most tests connect the client to the server in this process and swap a
throwaway script in for the reading command, so they run on a plain runner.
The ``needs_occt`` test at the end starts the server the way an assistant
does, over stdin and stdout, and reads a sample model on the real kernel.
"""

import asyncio
import json
import sys
import textwrap
import threading
import time
from contextlib import contextmanager

import pytest
import uvicorn
from marks import MODELS, needs_model, needs_occt
from mcp import Client, StdioServerParameters

from step2forge import mcp_server
from step2forge import service as svc
from step2forge.limits import Settings

HERO = MODELS / "hero_assembly_mm.step"
TOOLS = {"read_bill_of_materials", "read_part_geometry", "list_features", "check_solids"}

# Stands in for both reading commands: logs each run, then answers like them.
_READER = """
    import json, sys
    argv = sys.argv[1:]
    open(LOG, "a").write(json.dumps(argv) + "\\n")
    out = argv[argv.index("--json") + 1]
    basis = argv[argv.index("--basis") + 1] if "--basis" in argv else None
    head = {"schema": 1, "unit": basis or "mm", "unit_source": "override" if basis else "declared"}
    if argv[0] in ("features", "heal"):
        part = argv[argv.index("--part") + 1] if "--part" in argv else ""
        if part == "Gearbox":
            refusal = {"code": "part_not_found", "detail": "no part named 'Gearbox'"}
            json.dump({"refusal": refusal}, open(out, "w"))
            sys.exit(3)
        json.dump({**head, "parts": [{"part": part, "op": argv[0]}]}, open(out, "w"))
        sys.exit(0)
    def row(level, name, parent, quantity, geometry):
        return {"level": level, "component": name, "parent": parent, "quantity": quantity,
                "net_volume_cm3": 1.5, "material": None, "net_mass_kg": None, "notes": [],
                "geometry": geometry}
    pin = {"hole_count": 0}
    rows = [row(0, "Asm", "", 1, None), row(1, "Pin", "Asm", 2, pin), row(1, "Sub", "Asm", 1, None),
            row(2, "Pin", "Sub", 3, pin)]
    rollup = [{"component": "Pin", "kind": "part", "total_qty": 5},
              {"component": "Sub", "kind": "assembly", "total_qty": 1},
              {"component": "Asm", "kind": "assembly", "total_qty": 1}]
    json.dump({**head, "source_file": "x.step", "rows": rows, "rollup": rollup}, open(out, "w"))
"""


@pytest.fixture()
def step_file(tmp_path):
    path = tmp_path / "x.step"
    path.write_bytes(b"ISO-10303-21;\nHEADER;\n")
    return path


@pytest.fixture()
def reader(tmp_path):
    """An app whose reads run the stub, and a function listing those runs."""
    log = tmp_path / "runs.log"
    script = tmp_path / "fake_reader.py"
    script.write_text(textwrap.dedent(_READER).replace("LOG", repr(str(log))))
    cmd = [sys.executable, str(script)]

    def runs():
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def app(**settings):
        return svc.create_app(Settings(**settings), extract_cmd=cmd, ops_cmd=cmd)

    app.runs = runs
    return app


def _calls(server, *calls):
    """Each call's result, all over one client session."""

    async def go():
        async with Client(server) as client:
            return [await client.call_tool(name, args) for name, args in calls]

    return asyncio.run(go())


def _ok(result):
    assert not result.is_error, result.content
    return result.structured_content


def _error(result):
    assert result.is_error
    return result.content[0].text


def _tools(server):
    async def go():
        async with Client(server) as client:
            return {tool.name: tool for tool in (await client.list_tools()).tools}

    return asyncio.run(go())


def test_the_tools_are_listed_as_read_only(reader):
    tools = _tools(mcp_server.create_server(app=reader()))
    assert set(tools) == TOOLS
    for tool in tools.values():
        assert tool.annotations.read_only_hint is True
        assert tool.annotations.open_world_hint is False
        assert "uploaded" not in tool.description


def test_the_bill_of_materials_leaves_the_geometry_out(reader, step_file):
    server = mcp_server.create_server(app=reader())
    [result] = _calls(server, ("read_bill_of_materials", {"path": str(step_file)}))
    bom = _ok(result)
    assert (bom["file"], bom["unit"], bom["unit_source"]) == ("x.step", "mm", "declared")
    assert bom["declared_unit"] is None
    assert [r["component"] for r in bom["rows"]] == ["Asm", "Pin", "Sub", "Pin"]
    assert all("geometry" not in r for r in bom["rows"])
    assert bom["rollup"][0] == {"component": "Pin", "kind": "part", "total_qty": 5}
    assert (bom["rows_total"], bom["rollup_total"]) == (4, 3)


def test_a_long_bill_of_materials_is_cut_and_says_so(reader, step_file):
    server = mcp_server.create_server(app=reader())
    args = {"path": str(step_file), "max_rows": 2}
    [result] = _calls(server, ("read_bill_of_materials", args))
    bom = _ok(result)
    assert (len(bom["rows"]), bom["rows_total"]) == (2, 4)
    assert (len(bom["rollup"]), bom["rollup_total"]) == (2, 3)


def test_a_part_used_in_two_places_is_one_geometry(reader, step_file):
    server = mcp_server.create_server(app=reader())
    [result] = _calls(server, ("read_part_geometry", {"path": str(step_file), "part": "Pin"}))
    answer = _ok(result)
    [variant] = answer["variants"]
    assert variant["geometry"] == {"hole_count": 0}
    assert variant["used_in"] == [
        {"parent": "Asm", "quantity": 2},
        {"parent": "Sub", "quantity": 3},
    ]


def test_an_unknown_part_is_answered_with_the_names_there_are(reader, step_file):
    server = mcp_server.create_server(app=reader())
    unknown, assembly = _calls(
        server,
        ("read_part_geometry", {"path": str(step_file), "part": "Gearbox"}),
        ("read_part_geometry", {"path": str(step_file), "part": "Sub"}),
    )
    assert "no part named 'Gearbox'; parts: Pin" in _error(unknown)
    assert "'Sub' is an assembly" in _error(assembly)


def test_one_file_is_read_once_until_it_changes(reader, step_file):
    app = reader()
    server = mcp_server.create_server(app=app)
    bom = ("read_bill_of_materials", {"path": str(step_file)})
    _calls(server, bom, ("read_part_geometry", {"path": str(step_file), "part": "Pin"}))
    assert len(reader.runs()) == 1
    _calls(server, ("read_bill_of_materials", {"path": str(step_file), "basis": "in"}))
    assert len(reader.runs()) == 2
    step_file.write_bytes(b"ISO-10303-21;\nHEADER;\n/* saved again */\n")
    _calls(server, bom)
    assert len(reader.runs()) == 3


def test_basis_and_part_reach_the_commands(reader, step_file):
    server = mcp_server.create_server(app=reader())
    path = str(step_file)
    features, heal, everything = _calls(
        server,
        ("list_features", {"path": path, "part": "Pin", "basis": "in"}),
        ("check_solids", {"path": path, "part": "Pin"}),
        ("check_solids", {"path": path}),
    )
    assert _ok(features)["unit"] == "in"
    assert _ok(features)["parts"] == [{"part": "Pin", "op": "features"}]
    assert _ok(heal)["parts"] == [{"part": "Pin", "op": "heal"}]
    assert _ok(everything)["parts"] == [{"part": "", "op": "heal"}]


def test_a_refusal_reaches_the_assistant_as_the_reader_worded_it(reader, step_file):
    server = mcp_server.create_server(app=reader())
    [result] = _calls(server, ("list_features", {"path": str(step_file), "part": "Gearbox"}))
    assert "part_not_found: no part named 'Gearbox'" in _error(result)


def test_only_an_absolute_path_to_a_step_file_is_opened(reader, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("hello")
    disguised = tmp_path / "link.step"
    disguised.symlink_to(secret)
    server = mcp_server.create_server(app=reader())
    paths = ["x.step", str(tmp_path / "none.step"), str(secret), str(disguised), str(tmp_path)]
    results = _calls(server, *(("read_bill_of_materials", {"path": p}) for p in paths))
    wanted = ["absolute path", "no file at", ".step or .stp", "not a STEP file", ".step or .stp"]
    for result, text in zip(results, wanted, strict=True):
        assert text in _error(result)
    assert reader.runs() == []


def test_without_the_kernel_the_error_names_the_ways_out(monkeypatch, step_file):
    monkeypatch.setattr(mcp_server, "kernel_installed", lambda: False)
    server = mcp_server.create_server()
    [result] = _calls(server, ("read_bill_of_materials", {"path": str(step_file)}))
    assert "pythonocc-core" in _error(result)
    assert "--service" in _error(result)


@contextmanager
def _listening(app):
    server = uvicorn.Server(uvicorn.Config(app, port=0, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "the service did not start"
        time.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def test_a_service_reads_the_file_and_the_tools_say_it_is_uploaded(reader, step_file):
    with _listening(reader(rate_limit_per_hour=1)) as url:
        server = mcp_server.create_server(service_url=url + "/")
        for tool in _tools(server).values():
            assert f"uploaded to {url}" in tool.description
            assert tool.annotations.open_world_hint is True
        path = str(step_file)
        first, limited = _calls(
            server,
            ("read_bill_of_materials", {"path": path}),
            ("list_features", {"path": path, "part": "Pin"}),
        )
    assert _ok(first)["rows_total"] == 4
    assert "rate" in _error(limited) and "retry after" in _error(limited)


def test_a_service_that_is_down_is_an_error_not_a_crash(step_file):
    server = mcp_server.create_server(service_url="http://127.0.0.1:9")
    [result] = _calls(server, ("read_bill_of_materials", {"path": str(step_file)}))
    assert "could not reach http://127.0.0.1:9" in _error(result)


@pytest.mark.parametrize("url", ["extract.example.com", "ftp://example.com", "https://"])
def test_a_service_address_must_be_a_web_address(url, capsys):
    with pytest.raises(SystemExit):
        mcp_server.main(["--service", url])
    assert "http:// or https://" in capsys.readouterr().err


_STDIO = StdioServerParameters(command=sys.executable, args=["-m", "step2forge.mcp_server"])


def test_the_command_speaks_mcp_over_stdio():
    assert set(_tools(_STDIO)) == TOOLS


@needs_occt
@needs_model(HERO)
def test_a_sample_model_over_stdio_on_the_real_kernel():
    path = str(HERO)
    bom, collar, features, heal = _calls(
        _STDIO,
        ("read_bill_of_materials", {"path": path}),
        ("read_part_geometry", {"path": path, "part": "Collar"}),
        ("list_features", {"path": path, "part": "Collar"}),
        ("check_solids", {"path": path}),
    )
    assert _ok(bom)["rows_total"] == 7
    assert _ok(bom)["declared_unit"] == "mm"
    [variant] = _ok(collar)["variants"]
    assert variant["used_in"] == [{"parent": "Shaft Assembly", "quantity": 2}]
    assert variant["geometry"]["hole_groups"][0]["diameter_mm"] == 16.0
    assert "hole" in {f["kind"] for f in _ok(features)["parts"][0]["features"]}
    assert {p["level"] for p in _ok(heal)["parts"]} == {"L0"}
