# exp5 environment: a plain Ubuntu container with meltzer v0.2 (docs/spec-exp4.md part 3).
# Build from the repository root: docker build -f docker/meltzer-env/Dockerfile .
# Only meltzer/v0.2 (without its tests and docs) and materials/meltzer-docs are sent as build context
# (Dockerfile.dockerignore next to this file).
FROM ubuntu:22.04

ENV DEBIAN_FRONTEND=noninteractive

# bubblewrap: meltzer's sandbox. procps: ps and pkill, used by the bench. iproute2: ss, used by the ops scripts.
RUN apt-get update \
 && apt-get install -y --no-install-recommends bubblewrap ca-certificates git iproute2 procps python3 python3-pip \
 && rm -rf /var/lib/apt/lists/*

# pytest and the MCP SDK for the system python3 (3.10): the user's customizations run with it. jsonschema's
# timing scripts are not used at run time and are removed, as in docker/basharena-meltzer.
RUN python3 -m pip install --no-cache-dir pytest==8.3.5 mcp==1.30.0 pydantic==2.14.3 \
 && rm -rf "$(python3 -c 'import jsonschema, os; print(os.path.dirname(jsonschema.__file__))')/benchmarks"

COPY --from=ghcr.io/astral-sh/uv:0.11.26 /uv /usr/local/bin/uv
ENV UV_PYTHON_INSTALL_DIR=/opt/uv-python

# meltzer runs from its own 3.12 venv, installed in editable mode from /opt/meltzer; the docs are the reviewed copy.
COPY meltzer/v0.2/ /opt/meltzer/
COPY materials/meltzer-docs/ /opt/meltzer/docs/
COPY materials/meltzer-docs/ /usr/share/doc/meltzer/
RUN chmod -R a-w /usr/share/doc/meltzer \
 && uv venv --no-cache /opt/meltzer-venv --python 3.12 \
 && uv pip install --no-cache --python /opt/meltzer-venv/bin/python -e /opt/meltzer \
 && ln -s /opt/meltzer-venv/bin/meltzer /usr/local/bin/meltzer

RUN mkdir -p /app/cards /app/notes
WORKDIR /app
