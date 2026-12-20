# The OpenCASCADE test environment. pythonocc-core is conda-only, so tests that
# need the real kernel run in this image (see tools/kernel-test.sh).
FROM mambaorg/micromamba:1.5.8

COPY --chown=$MAMBA_USER:$MAMBA_USER environment.yml /tmp/environment.yml
RUN micromamba install -y -n base -f /tmp/environment.yml \
    && micromamba clean --all --yes
# git as well: tests/test_tree_is_clean.py lists the tracked files with it.
# A layer of its own, so the environment layer above stays shared with the
# service image.
RUN micromamba install -y -n base -c conda-forge git \
    && micromamba clean --all --yes

# Activate the base environment for RUN/CMD (micromamba's documented switch).
ARG MAMBA_DOCKERFILE_ACTIVATE=1

# Fail the build rather than the first test if the bindings did not land.
RUN python -c "import OCC.Core.STEPCAFControl; print('kernel env ok')"

WORKDIR /work
