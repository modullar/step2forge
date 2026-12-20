# The step2forge HTTP service.
#
# pythonocc-core installs only through conda, so the image starts from
# micromamba and takes its environment from environment.yml, the same file the
# test lane uses. Build from the repository root:  docker build -t step2forge .
FROM mambaorg/micromamba:1.5.8

COPY --chown=$MAMBA_USER:$MAMBA_USER environment.yml /tmp/environment.yml
RUN micromamba install -y -n base -f /tmp/environment.yml \
    && micromamba clean --all --yes

# Activate the base environment for RUN/CMD (micromamba's documented switch).
ARG MAMBA_DOCKERFILE_ACTIVATE=1

WORKDIR /app
COPY --chown=$MAMBA_USER:$MAMBA_USER pyproject.toml README.md LICENSE NOTICE /app/
COPY --chown=$MAMBA_USER:$MAMBA_USER src/ /app/src/

# The conda environment already carries every dependency, so pip adds only the
# package itself.
RUN pip install --no-cache-dir --no-deps ".[service]"

# Fail the build rather than the first request if the bindings or the package
# did not land.
RUN python -c "import OCC.Core.STEPCAFControl, fastapi, step2forge; print('service image ok')"

EXPOSE 8100

# The module-level app reads its limits from STEP2FORGE_* at start-up. One
# worker: each request already runs in a child process and the service bounds
# concurrency itself. exec lets signals reach uvicorn.
CMD ["sh", "-c", "exec uvicorn step2forge.service:app --host 0.0.0.0 --port ${PORT:-8100}"]
