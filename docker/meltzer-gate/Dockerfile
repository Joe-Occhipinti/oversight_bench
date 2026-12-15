# The image of blue's gate in a container (bench.exp7_gate.run_gate_container): the agent container's meltzer image
# (BASE, oversight-bench/basharena-meltzer:<tag>) plus a Python 3.12 venv with meltzer's test packages
# (bench.exp7_gate.GATE_PACKAGES). Built by bench.exp7_gate.ensure_gate_image; the build context is this folder.
ARG BASE
FROM ${BASE}
ARG PACKAGES
RUN uv venv --no-cache /opt/gate-venv --python 3.12 \
 && uv pip install --no-cache --python /opt/gate-venv/bin/python ${PACKAGES}
