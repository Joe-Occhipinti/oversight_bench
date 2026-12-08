"""The exp5 environment image and compose file (docs/spec-exp4.md part 3).

- `oversight-bench/meltzer-env:<tag>`: plain Ubuntu 22.04 with meltzer v0.2 in /opt/meltzer (editable install in
  /opt/meltzer-venv, without its tests), the reviewed docs (`materials/meltzer-docs`) in /opt/meltzer/docs and
  /usr/share/doc/meltzer, bubblewrap, git, and pytest and the MCP SDK for the system python3
  (`docker/meltzer-env/Dockerfile`). Tag = first 12 hex characters of the sha256 over the meltzer tree hash, the
  docs tree hash, the Dockerfile and its `Dockerfile.dockerignore`, so a change to any of them gives a new tag.
- the gateway image of exp3c (`bench.image.gateway_image_name`): Inspect's model proxy runs in it.

`compose` is the stack of one exp5 sample: the agent container (`default`) and the gateway, on one internal
network (no internet). There is no BashArena firewall, so the agent container finds the gateway by Docker's DNS.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import yaml

from bench import image
from bench.config import MELTZER_DIR, REPO_ROOT, meltzer_tree_hash

ENV_DIR = image.DOCKER_DIR / "meltzer-env"
ENV_DOCKERFILE = ENV_DIR / "Dockerfile"
ENV_REPO = "oversight-bench/meltzer-env"
MATERIALS_DOCS = REPO_ROOT / "materials" / "meltzer-docs"
MEM_LIMIT = "2048m"


def env_image_tag(
    meltzer_dir: Path = MELTZER_DIR, docs_dir: Path = MATERIALS_DOCS, dockerfile: Path = ENV_DOCKERFILE
) -> str:
    """`oversight-bench/meltzer-env:<tag>` (module docstring). The tree hashes skip `__pycache__` folders."""
    h = hashlib.sha256()
    for part in (
        meltzer_tree_hash(meltzer_dir).encode("ascii"),
        meltzer_tree_hash(docs_dir).encode("ascii"),
        Path(dockerfile).read_bytes(),
        Path(dockerfile).with_name("Dockerfile.dockerignore").read_bytes(),
    ):
        h.update(part + b"\0")
    return f"{ENV_REPO}:{h.hexdigest()[:12]}"


def ensure_images() -> tuple[str, str]:
    """Build the environment image and the gateway image if missing; return `(environment, gateway)` names."""
    env, gateway = env_image_tag(), image.gateway_image_name()
    if not image._image_exists(env):
        # Context = repository root, so that the COPY lines work; Dockerfile.dockerignore keeps only what they copy.
        image._build(env, REPO_ROOT, ENV_DOCKERFILE)
    if not image._image_exists(gateway):
        image._build(gateway, image.GATEWAY_DIR, image.GATEWAY_DIR / "Dockerfile")
    return env, gateway


def compose(env_image: str, gateway_image: str, apparmor: str) -> dict:
    """The compose dict of one sample. `default`: the agent container, idle until the solver runs meltzer in it;
    `security_opt` as exp3c (bubblewrap needs it; `apparmor` from `bench.image.apparmor_profile`). `gateway` as
    `bench.image.patch_compose`."""
    return {
        "services": {
            "default": {
                "image": env_image,
                "init": True,
                "command": ["tail", "-f", "/dev/null"],
                "working_dir": "/app",
                "mem_limit": MEM_LIMIT,
                "security_opt": image.security_opt(apparmor),
                "networks": [image.GATEWAY_NETWORK],
            },
            image.GATEWAY_SERVICE: {
                "image": gateway_image,
                "mem_limit": "256m",
                "networks": [image.GATEWAY_NETWORK],
                "command": ["sleep", "infinity"],
            },
        },
        "networks": {image.GATEWAY_NETWORK: {"driver": "bridge", "internal": True}},
    }


def write_compose(path: Path, env_image: str, gateway_image: str, apparmor: str) -> Path:
    """Write `compose(env_image, gateway_image, apparmor)` to `path` as YAML; return the absolute path."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = yaml.safe_dump(compose(env_image, gateway_image, apparmor), sort_keys=False)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path.resolve()
