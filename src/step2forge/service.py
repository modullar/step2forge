"""HTTP service around the STEP reading commands.

``pythonocc-core`` is conda-only and LGPL, and the OpenCASCADE kernel can abort
the whole *process* (not raise) on a malformed solid. So this service never
imports the kernel: every request runs the reading command in a child process,
exactly as a shell user would. A crash or a hang in the kernel ends that child
(a hung one is killed after the timeout) and the service answers 422 or 504
while it goes on serving other requests. With ``STEP2FORGE_CHILD_MEMORY_MB``
set, a child that grows past that ceiling is stopped by the kernel and the
request is a 422 too, so one file cannot take the host's memory. Bytes travel
in the request rather than over a shared volume, for platforms that give
services no shared filesystem, and each request works in its own temporary
directory that is removed afterwards: the upload in an ``upload/``
subdirectory, the command's outputs beside it, so no upload name can stand in
for an output.

    POST /extract   multipart: file=<STEP bytes>, unit=<auto|mm|cm|m|in|ft>,
                    glb=<true|false>, basis=<""|mm|cm|m|in|ft>
      200 {"schema":1,"unit":...,"unit_source":...,"declared_unit":...,
           "extraction":{...},"glb_b64":... | "glb_omitted":...}
      (200 whenever the extraction JSON was written: a failed 3D export only
       leaves the GLB out, with "glb_omitted" saying so)
      422 {"detail":{"reason":"extraction_failed","detail":...}}
      504 {"detail":{"reason":"extraction_timeout","detail":...}}

    POST /features, /heal   multipart: file, unit, basis, part=<""|part name>
      200 the command's payload plus "declared_unit"
      422 {"detail":{"reason":"<op>_failed","detail":...[,"refusal":{...}]}}
      504 {"detail":{"reason":"<op>_timeout","detail":...}}

    GET /health     {"status":"ok","version":...}; never touches the kernel
                    and never waits for a request slot.

Run it with ``uvicorn step2forge.service:app``; the module-level ``app`` is
built from the environment the first time it is looked up, not at import. At most ``max_concurrent``
requests read a file at once; the rest queue, because a kernel read is CPU- and
memory-hungry and queueing is cheaper than an out-of-memory kill that drops
every request in flight. ``create_app`` builds a fresh state on each call, so
two apps in one process do not share slots.

``run_op`` is public: an application that extends this service calls it to
run its own commands in the same one-process-per-request way (see
``docs/extending.md``).
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import shutil
import signal
import sys
import tempfile
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

import step2forge
from step2forge.guard import GUARDED_PATHS, LimitsMiddleware, path_matcher
from step2forge.limits import InFlight, RateLimiter, Settings, time_limit_for
from step2forge.step_units import detect_step_unit

log = logging.getLogger("step2forge.service")

# step2forge.ops.EXIT_REFUSED, restated: the service never imports the commands.
EXIT_REFUSED = 3

REASON_FAILED = "extraction_failed"
REASON_TIMEOUT = "extraction_timeout"
# ``glb_omitted`` when a GLB was asked for and the 3D export produced none.
GLB_EXPORT_FAILED = "3D export failed"
SCHEMA = 1


def _default_extract_cmd() -> list[str]:
    return [sys.executable, "-m", "step2forge.step_bom"]


@dataclass
class ServiceState:
    """Everything one app shares between its requests.

    ``extract_cmd`` and ``ops_cmd`` are the command prefixes that get the
    request's arguments appended. ``ops_cmd`` of ``None`` means "run the
    ``ops_module`` that ``run_op`` is given"; setting either lets a test point
    the service at a throwaway script.
    """

    settings: Settings
    extract_cmd: list[str] = field(default_factory=_default_extract_cmd)
    ops_cmd: list[str] | None = None
    inflight: InFlight = field(default_factory=InFlight)
    slots: asyncio.Semaphore = field(init=False)

    def __post_init__(self) -> None:
        self.slots = asyncio.Semaphore(self.settings.max_concurrent)


def _fail(status: int, reason: str, detail: str, **extra) -> HTTPException:
    return HTTPException(status_code=status, detail={"reason": reason, "detail": detail, **extra})


# Run by the child's own interpreter after fork and exec, so no Python runs in
# the forked copy of the (threaded) service: set the address-space ceiling,
# then replace itself with the real command (same process, so the timeout and
# cancellation still kill the right pid). A hard limit already below the
# ceiling is kept rather than raised, which the kernel would refuse.
_CAP_AND_EXEC = (
    "import os, resource, sys\n"
    "n = int(sys.argv[1])\n"
    "hard = resource.getrlimit(resource.RLIMIT_AS)[1]\n"
    "if hard != resource.RLIM_INFINITY:\n"
    "    n = min(n, hard)\n"
    "resource.setrlimit(resource.RLIMIT_AS, (n, n))\n"
    "os.execvp(sys.argv[2], sys.argv[2:])\n"
)
_MB = 1024 * 1024


def memory_cap_supported() -> bool:
    """Whether ``STEP2FORGE_CHILD_MEMORY_MB`` can be applied here: Linux, whose
    kernel enforces ``RLIMIT_AS``. Elsewhere it is reported once at start-up
    and not applied."""
    if not sys.platform.startswith("linux"):
        return False
    try:
        import resource
    except ImportError:  # pragma: no cover - every Linux Python has it
        return False
    return hasattr(resource, "RLIMIT_AS")


def capped_command(cmd: list[str], memory_mb: int) -> list[str]:
    """``cmd`` run under an address-space ceiling of ``memory_mb`` megabytes,
    or ``cmd`` itself when the ceiling is off or cannot be applied here.

    The ceiling is set by a tiny program the child runs before exec'ing the
    command, rather than by a ``preexec_fn``: Python code between fork and
    exec in a process with threads (the service runs file copies and scans on
    worker threads) can deadlock on a lock some other thread held at fork.
    """
    if memory_mb <= 0 or not memory_cap_supported():
        return cmd
    return [sys.executable, "-I", "-S", "-c", _CAP_AND_EXEC, str(memory_mb * _MB), *cmd]


async def _spawn(
    cmd: list[str],
    *,
    timeout_s: float,
    stderr_path: Path,
    op: str = "extraction",
    limit_s: float | None = None,
    memory_mb: int = 0,
) -> int | None:
    """Run a command to completion, reaping it on timeout; its exit code.

    Nothing the command prints is held in memory: stdin and stdout are
    ``/dev/null`` (the commands answer in files) and stderr goes to
    ``stderr_path``, of which only the tail is ever read. Never raises for a
    nonzero exit; the caller decides.
    """
    with stderr_path.open("wb") as err:
        proc = await asyncio.create_subprocess_exec(
            *capped_command(cmd, memory_mb),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=err,
        )
        try:
            await asyncio.wait_for(proc.wait(), timeout=timeout_s)
        except TimeoutError as exc:
            proc.kill()
            await proc.wait()
            raise _timeout_error(op, timeout_s if limit_s is None else limit_s) from exc
        except asyncio.CancelledError:
            # The client went away: do not leave a kernel process running (or
            # hold its slot) for a request nobody is waiting on.
            proc.kill()
            await proc.wait()
            raise
    return proc.returncode


STDERR_TAIL_BYTES = 4096


def _stderr_tail(path: Path) -> str:
    """The last ``STDERR_TAIL_BYTES`` of what a child wrote to stderr."""
    try:
        with path.open("rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - STDERR_TAIL_BYTES))
            return fh.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def _client_text(stderr: str, workdir: Path) -> str:
    """The tail of a child's stderr as a client may see it: the request's
    temporary directory is the server's business, so paths in it become bare
    file names (and the directory itself, named alone, disappears)."""
    for prefix in (f"{workdir / UPLOAD_DIR}/", f"{workdir}/", str(workdir)):
        stderr = stderr.replace(prefix, "")
    return stderr.strip()[-500:]


_MEMORY_MARKERS = ("MemoryError", "Standard_OutOfMemory", "bad_alloc", "Cannot allocate memory")
_MEMORY_SIGNALS = (signal.SIGSEGV, signal.SIGBUS, signal.SIGKILL)


def failure_text(returncode: int | None, stderr: str, memory_mb: int) -> str:
    """Why a child failed, for the 422's ``detail``.

    With a memory ceiling in force, a child that says it could not allocate,
    or that died of a signal an allocation the ceiling refuses inside the
    kernel typically ends in (a segmentation fault, a bus error, a kill), is
    reported as out of memory, followed by whatever it printed; any other end,
    an abort included, is the exit code and the stderr tail.
    """
    if memory_mb > 0 and memory_cap_supported():
        said = f": {stderr}" if stderr else ""
        if any(marker in stderr for marker in _MEMORY_MARKERS):
            return f"ran out of memory (limit {memory_mb} MB){said}"
        if returncode is not None and -returncode in _MEMORY_SIGNALS:
            name = signal.Signals(-returncode).name
            return f"stopped by {name}, most likely out of memory (limit {memory_mb} MB){said}"
    return f"rc={returncode}: {stderr}"


def _hide_from_schema(app: FastAPI, paths: Iterable[str]) -> None:
    """Leave the routes on ``paths`` out of the generated API description.

    ``/openapi.json`` and ``/docs`` are served to everyone, so a route listed
    there is not hidden. The description is built on first request, after an
    application has added its routes, so the routes are marked then.
    """
    hidden = path_matcher(frozenset(paths))
    describe = app.openapi

    def openapi() -> dict:
        for route in app.routes:
            if hidden(getattr(route, "path", "")):
                route.include_in_schema = False
        return describe()

    app.openapi = openapi  # type: ignore[method-assign]


def _read_json(path: Path, reason: str, what: str) -> dict:
    """The command's JSON, or a 422 saying why there is none."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise _fail(422, reason, f"{what} wrote invalid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise _fail(422, reason, f"{what} wrote JSON that is not an object")
    return payload


MAX_NAME_BYTES = 200
DEFAULT_NAME = "upload.step"
# The subdirectory of a request's directory the upload is stored in; the
# command's outputs are written outside it.
UPLOAD_DIR = "upload"


def _cut_to_bytes(text: str, limit: int) -> str:
    """The longest prefix of ``text`` whose UTF-8 form fits in ``limit`` bytes."""
    return text.encode("utf-8")[:limit].decode("utf-8", errors="ignore")


def safe_upload_name(filename: str | None) -> str:
    """A plain file name for a client-supplied one.

    The basename only (either kind of separator); a name that is empty, ``.``,
    ``..`` or holds a NUL falls back to ``upload.step``; a long name is cut to
    ``MAX_NAME_BYTES`` bytes of UTF-8 (filesystems limit a name to 255
    bytes, not characters) with its suffix kept, so the reader still
    recognises ``.step``/``.stp``.
    """
    name = (filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    if name in ("", ".", "..") or "\x00" in name:
        return DEFAULT_NAME
    if len(name.encode("utf-8")) > MAX_NAME_BYTES:
        suffix = Path(name).suffix
        if len(suffix.encode("utf-8")) > 16:
            suffix = ""
        stem = name[: len(name) - len(suffix)] if suffix else name
        name = _cut_to_bytes(stem, MAX_NAME_BYTES - len(suffix.encode("utf-8"))) + suffix
    return name


_COPY_BYTES = 1024 * 1024


def _copy_upload(upload: UploadFile, path: Path) -> int:
    """Copy the upload to ``path`` in slices; the bytes written."""
    upload.file.seek(0)
    with path.open("wb") as out:
        shutil.copyfileobj(upload.file, out, _COPY_BYTES)
        return out.tell()


async def _store_upload(workdir: Path, upload: UploadFile, reason: str) -> Path:
    """Stream the upload into ``<workdir>/upload/``, off the event loop.

    The parsed upload is already spooled by the web framework (to disk past a
    small size), so nothing here holds the file in memory. It goes into a
    directory of its own so that whatever it is called (``extraction.json``,
    ``out``), it cannot be mistaken for an output. A name the filesystem still
    refuses is the client's problem (422), never a 500, and so is an empty
    file.
    """
    upload_dir = workdir / UPLOAD_DIR
    upload_dir.mkdir()
    path = upload_dir / safe_upload_name(upload.filename)
    try:
        written = await asyncio.to_thread(_copy_upload, upload, path)
    except (OSError, ValueError) as exc:
        raise _fail(422, reason, f"uploaded file cannot be stored: {exc}") from exc
    if written == 0:
        raise _fail(422, reason, "uploaded STEP file is empty")
    return path


def _limit(state: ServiceState, timeout_s: int | None) -> int:
    return state.settings.extract_timeout_s if timeout_s is None else timeout_s


def _timeout_error(op: str, limit_s: float) -> HTTPException:
    return _fail(504, f"{op}_timeout", f"{op} timed out after {limit_s:g}s")


# The parent's text scan for the declared unit gets its own small budget, so a
# hostile file costs at most this much CPU in the service process whatever the
# request's limit; past it the declared unit is "not detected".
SCAN_BUDGET_S = 5.0
# What the child gets at least when anything is left of the request's limit.
MIN_CHILD_S = 0.1


async def _declared_unit(step_path: Path, limit: float) -> str | None:
    """What the file itself says, independent of how it was read: shown beside
    an override, and suggested when a read comes out implausible. A text scan,
    off the event loop, under ``min(SCAN_BUDGET_S, limit)``."""
    return await asyncio.to_thread(
        detect_step_unit, str(step_path), time_limit_s=min(SCAN_BUDGET_S, limit)
    )


def time_left(started: float, limit: float, op: str, now: float | None = None) -> float:
    """What a request has left of its one time limit: ``limit`` seconds from
    ``started`` (a ``time.monotonic`` reading), shared by storing the upload,
    the parent's scan and the child. None left is the endpoint's 504, with no
    child spawned; otherwise at least ``MIN_CHILD_S``."""
    left = limit - ((time.monotonic() if now is None else now) - started)
    if left <= 0:
        raise _timeout_error(op, limit)
    return max(left, MIN_CHILD_S)


async def _run_extraction(
    state: ServiceState,
    upload: UploadFile,
    *,
    unit: str,
    want_glb: bool,
    basis: str | None,
    timeout_s: int | None = None,
    max_glb_mb: int = 0,
) -> dict:
    memory_mb = state.settings.child_memory_mb
    glb_omitted = None
    async with state.slots:
        started = time.monotonic()
        limit = _limit(state, timeout_s)
        with tempfile.TemporaryDirectory(prefix="step-extract-") as tmp:
            workdir = Path(tmp)
            step_path = await _store_upload(workdir, upload, REASON_FAILED)
            json_path = workdir / "extraction.json"
            glb_path = workdir / "model.glb"
            cmd = [
                *state.extract_cmd,
                str(step_path),
                "--json",
                str(json_path),
                "--unit",
                unit,
                "--quiet",
                "-o",
                str(workdir / "extraction.bom.csv"),
            ]
            if want_glb:
                cmd += ["--glb", str(glb_path)]
            if basis:
                cmd += ["--basis", basis]

            declared_unit = await _declared_unit(step_path, limit)
            stderr_path = workdir / "stderr.txt"
            returncode = await _spawn(
                cmd,
                timeout_s=time_left(started, limit, "extraction"),
                stderr_path=stderr_path,
                limit_s=limit,
                memory_mb=memory_mb,
            )

            # The command writes its JSON before the best-effort 3D export, and
            # the upload lives in a directory of its own, so a JSON here was
            # written by the child: the bill of materials stands even if the
            # child then failed (in the GLB step, say). No JSON means the BOM
            # itself failed.
            if not json_path.exists():
                text = _client_text(_stderr_tail(stderr_path), workdir)
                raise _fail(
                    422,
                    REASON_FAILED,
                    f"extractor failed: {failure_text(returncode, text, memory_mb)}",
                )
            extraction = _read_json(json_path, REASON_FAILED, "extractor")
            glb_b64 = None
            if want_glb:
                # A GLB left by a child that did not exit cleanly may be
                # truncated, so it is not returned.
                if returncode != 0 or not glb_path.exists():
                    glb_omitted = GLB_EXPORT_FAILED
                elif max_glb_mb > 0 and glb_path.stat().st_size > max_glb_mb * _MB:
                    glb_omitted = f"larger than {max_glb_mb} MB"
                else:
                    glb_b64 = base64.b64encode(glb_path.read_bytes()).decode("ascii")

    payload = {
        "schema": SCHEMA,
        "unit": extraction.get("unit"),
        "unit_source": extraction.get("unit_source"),
        "declared_unit": declared_unit,
        "extraction": extraction,
    }
    if glb_b64 is not None:
        payload["glb_b64"] = glb_b64
    if glb_omitted is not None:
        payload["glb_omitted"] = glb_omitted
    return payload


async def run_op(
    command: str,
    upload: UploadFile,
    *,
    unit: str,
    basis: str,
    extra: list[str],
    state: ServiceState,
    ops_module: str = "step2forge.ops",
    refused_reason: str | None = None,
    workdir_arg: bool = False,
    timeout_s: int | None = None,
) -> dict:
    """Run ``python -m <ops_module> <command>`` on the upload and map its outcome.

    The command is called as ``<command> <file> --json <out> --unit <unit>
    [--basis <basis>] <extra...> [--workdir <dir>]``.

    * Exit 0 with a JSON object: the payload, returned with ``declared_unit``
      added.
    * Exit 3 (``ops.EXIT_REFUSED``) with ``{"refusal": {...}}``: an answer, 422
      ``{"reason": refused_reason, "refusal"}`` when ``refused_reason`` is
      given, otherwise 422 ``<command>_failed`` with the refusal riding along.
    * Anything else, whatever files were left: 422 ``<command>_failed`` with
      the reason (the stderr tail, or "ran out of memory" under the memory
      ceiling). A command that outlives the time limit: 504
      ``<command>_timeout``.

    ``state`` is the app's ``ServiceState``: ``create_app`` stores it as
    ``app.state.service``, so a route reaches it as
    ``request.app.state.service``; it carries the settings, the request slots
    and the command prefixes. ``ops_module`` is the module run with
    ``python -m`` (unless ``state.ops_cmd`` replaces it). ``workdir_arg``
    appends ``--workdir <request dir>/out`` for a command that writes files of
    its own; that directory, like the whole request directory, is deleted
    when this returns, so a command must put everything the caller needs in
    its JSON. ``upload`` is the framework's ``UploadFile``; it is streamed into
    the request's directory, never read whole. ``timeout_s`` replaces the
    state's extract timeout for this call, one limit for the whole request
    (storing the upload, the declared-unit scan and the child share it). A
    caller gives an untrusted request the shorter public limit, see
    ``limits.time_limit_for``; ``0`` is not "unset".
    """
    failed = f"{command}_failed"
    memory_mb = state.settings.child_memory_mb
    async with state.slots:
        started = time.monotonic()
        limit = _limit(state, timeout_s)
        with tempfile.TemporaryDirectory(prefix=f"step-{command}-") as tmp:
            workdir = Path(tmp)
            step_path = await _store_upload(workdir, upload, failed)
            json_path = workdir / f"{command}.json"
            cmd = [
                *(state.ops_cmd or [sys.executable, "-m", ops_module]),
                command,
                str(step_path),
                "--json",
                str(json_path),
                "--unit",
                unit,
                *(["--basis", basis] if basis else []),
                *extra,
            ]
            if workdir_arg:
                cmd += ["--workdir", str(workdir / "out")]
            declared_unit = await _declared_unit(step_path, limit)
            stderr_path = workdir / "stderr.txt"
            returncode = await _spawn(
                cmd,
                timeout_s=time_left(started, limit, command),
                stderr_path=stderr_path,
                op=command,
                limit_s=limit,
                memory_mb=memory_mb,
            )
            answered = returncode in (0, EXIT_REFUSED) and json_path.exists()
            if not answered:
                text = _client_text(_stderr_tail(stderr_path), workdir)
                raise _fail(
                    422,
                    failed,
                    f"{command} failed: {failure_text(returncode, text, memory_mb)}",
                )
            payload = _read_json(json_path, failed, command)
            stderr_text = _client_text(_stderr_tail(stderr_path), workdir)

    refusal = payload.get("refusal")
    if returncode == EXIT_REFUSED and isinstance(refusal, dict):
        if refused_reason:
            detail = {"reason": refused_reason, "refusal": refusal}
        else:
            detail = {
                "reason": failed,
                "detail": f"{refusal.get('code')}: {refusal.get('detail')}",
                "refusal": refusal,
            }
        raise HTTPException(status_code=422, detail=detail)
    if returncode != 0:
        raise _fail(422, failed, f"{command} failed: rc={returncode}: {stderr_text}")
    payload["declared_unit"] = declared_unit
    return payload


def _readable_validation_errors(exc: RequestValidationError) -> str:
    """``file: Field required; glb: Input should be a valid boolean`` from the
    framework's list of errors."""
    parts = []
    for error in exc.errors():
        where = ".".join(str(p) for p in error.get("loc", ()) if p not in ("body", "query"))
        message = error.get("msg", "invalid value")
        parts.append(f"{where}: {message}" if where else message)
    return "; ".join(parts) or "the request is not valid"


def _install_error_shapes(app: FastAPI) -> None:
    """Every error a request's content causes answers
    ``{"detail": {"reason", "detail"}}``, the service's own shape: a missing
    or malformed form field (422) and a multipart body the parser refuses (400,
    e.g. "Too many fields") become ``reason: "invalid_request"``. A path or
    method that does not exist keeps the framework's ``{"detail": "Not Found"}``
    and ``{"detail": "Method Not Allowed"}``."""

    async def invalid_form(request: Request, exc: RequestValidationError) -> JSONResponse:
        detail = {"reason": "invalid_request", "detail": _readable_validation_errors(exc)}
        return JSONResponse({"detail": detail}, status_code=422)

    async def http_error(request: Request, exc: StarletteHTTPException):
        if exc.status_code == 400 and isinstance(exc.detail, str):
            detail = {"reason": "invalid_request", "detail": exc.detail}
            return JSONResponse({"detail": detail}, status_code=400, headers=exc.headers)
        return await http_exception_handler(request, exc)

    app.add_exception_handler(RequestValidationError, invalid_form)
    app.add_exception_handler(StarletteHTTPException, http_error)


def create_app(
    settings: Settings | None = None,
    *,
    extract_cmd: list[str] | None = None,
    ops_cmd: list[str] | None = None,
    clock: Callable[[], float] = time.monotonic,
    trusted_only_paths: Iterable[str] = (),
    guarded_paths: Iterable[str] = (),
) -> FastAPI:
    """A new app with its own request slots and its own rate-limit counts.

    ``extract_cmd`` and ``ops_cmd`` replace the default commands (see
    ``ServiceState``); a test passes a throwaway script here, and ``clock``
    for the rate limiter.

    An application that adds routes of its own (see ``docs/extending.md``)
    names them here: a path in ``trusted_only_paths`` answers every request
    without the trusted token exactly as a path that does not exist, before
    its body is read, and serves a trusted one without the public limits but
    counted in flight; its routes are also left out of ``/openapi.json`` and
    ``/docs``, which anyone can read; a path in ``guarded_paths`` gets the same public limits
    as ``/extract``. With no trusted token configured nobody is trusted, so a
    trusted-only path is not found for everyone.

    Middleware, outermost first: CORS (so a 413 or 429 is still readable by
    the allowed browser page), then the limits (``step2forge.guard``), then
    the routes.
    """
    state = ServiceState(
        settings or Settings.from_env(),
        extract_cmd=extract_cmd or _default_extract_cmd(),
        ops_cmd=ops_cmd,
    )
    app = FastAPI(title="step2forge service", version=step2forge.__version__)
    app.state.service = state
    _install_error_shapes(app)
    _hide_from_schema(app, trusted_only_paths)
    limits = state.settings
    if limits.child_memory_mb > 0 and not memory_cap_supported():
        log.warning(
            "STEP2FORGE_CHILD_MEMORY_MB=%d is not applied: %s has no enforced RLIMIT_AS",
            limits.child_memory_mb,
            sys.platform,
        )
    limiter = (
        RateLimiter(limits.rate_limit_per_hour, clock=clock)
        if limits.rate_limit_per_hour > 0
        else None
    )
    app.add_middleware(
        LimitsMiddleware,
        settings=limits,
        limiter=limiter,
        inflight=state.inflight,
        guarded_paths=GUARDED_PATHS | frozenset(guarded_paths),
        trusted_only_paths=frozenset(trusted_only_paths),
    )
    if limits.allowed_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(limits.allowed_origins),
            allow_methods=["GET", "POST"],
            allow_headers=["*"],
            allow_credentials=False,
        )

    def _time_limit(request: Request) -> int:
        return time_limit_for(limits, trusted=getattr(request.state, "trusted", False))

    @app.get("/health")
    def health() -> dict:
        """Liveness only: it must not touch the kernel or wait for a slot, or a
        wedged read would fail the probe."""
        return {"status": "ok", "version": step2forge.__version__}

    @app.post("/extract")
    async def extract(
        request: Request,
        file: UploadFile = File(...),  # noqa: B008 - FastAPI parameter declaration
        unit: str = Form("auto"),
        glb: bool = Form(False),
        # Read the file's numbers AS this unit, whatever it declares: the
        # recovery for a header that is wrong by a unit. Empty means no override.
        basis: str = Form(""),
    ) -> dict:
        trusted = getattr(request.state, "trusted", False)
        return await _run_extraction(
            state,
            file,
            unit=unit,
            want_glb=glb,
            basis=basis or None,
            timeout_s=_time_limit(request),
            max_glb_mb=0 if trusted else limits.max_glb_mb,
        )

    async def _part_op(
        command: str,
        request: Request,
        file: UploadFile,
        unit: str,
        basis: str,
        part: str,
    ) -> dict:
        return await run_op(
            command,
            file,
            unit=unit,
            basis=basis,
            extra=["--part", part] if part else [],
            state=state,
            timeout_s=_time_limit(request),
        )

    @app.post("/features")
    async def features(
        request: Request,
        file: UploadFile = File(...),  # noqa: B008
        unit: str = Form("auto"),
        basis: str = Form(""),
        part: str = Form(""),
    ) -> dict:
        return await _part_op("features", request, file, unit, basis, part)

    @app.post("/heal")
    async def heal(
        request: Request,
        file: UploadFile = File(...),  # noqa: B008
        unit: str = Form("auto"),
        basis: str = Form(""),
        part: str = Form(""),
    ) -> dict:
        """Diagnostic: every repair level's report per part, and the level chosen."""
        return await _part_op("heal", request, file, unit, basis, part)

    return app


_app: FastAPI | None = None


def __getattr__(name: str) -> FastAPI:
    """``step2forge.service:app``, built from the environment on first lookup.

    Lazy so that importing this module (a test, a tool, an application that
    calls ``create_app`` itself) never reads ``STEP2FORGE_*``; a malformed
    value still fails at start-up, when the server looks ``app`` up.
    """
    global _app
    if name != "app":
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    if _app is None:
        _log_to_stderr()
        _app = create_app()
    return _app


def _log_to_stderr() -> None:
    """Show the service's own log lines under a server that configures only
    its own loggers (uvicorn does): one stderr handler on ``step2forge.service``
    at INFO, unless something already gave it one. An application calling
    ``create_app`` itself configures logging its own way."""
    if log.handlers:
        return
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(levelname)s:     %(name)s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
