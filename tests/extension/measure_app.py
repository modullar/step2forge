"""An application's HTTP service, built on step2forge's (docs/extending.md).

``/measure`` runs ``measure_ops measure`` through ``run_op`` and is reachable
only with the trusted token; everything else is the stock service.
"""

from __future__ import annotations

from fastapi import File, Form, Request, UploadFile

from step2forge.limits import Settings, time_limit_for
from step2forge.service import create_app, run_op


def build_app(settings: Settings | None = None):
    app = create_app(settings, trusted_only_paths=("/measure",))

    @app.post("/measure")
    async def measure(
        request: Request,
        file: UploadFile = File(...),  # noqa: B008
        part: str = Form(""),
        min_mm: float = Form(0.0),
    ) -> dict:
        state = request.app.state.service
        return await run_op(
            "measure",
            file,
            unit="auto",
            basis="",
            extra=[*(["--part", part] if part else []), "--min-mm", str(min_mm)],
            state=state,
            ops_module="measure_ops",
            refused_reason="measure_refused",
            timeout_s=time_limit_for(state.settings, trusted=request.state.trusted),
        )

    return app
