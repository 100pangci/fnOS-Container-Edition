# SPDX-License-Identifier: MPL-2.0
"""Container runtime detection and helpers (Podman first, Docker compatible)."""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass, field
from typing import Optional


class RuntimeError_(RuntimeError):
    pass


def detect_runtime(preferred: Optional[str] = None) -> str:
    candidates = [preferred] if preferred else ["podman", "docker"]
    for name in candidates:
        if name and shutil.which(name):
            return name
    raise RuntimeError_(
        "no supported container runtime found; install Podman (preferred) or Docker"
    )


def run(cmd: list, check: bool = True, capture: bool = True,
        input_text: Optional[str] = None) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        cmd,
        check=False,
        text=True,
        input=input_text,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
    )
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError_(f"command failed ({proc.returncode}): {' '.join(cmd)}\n{detail}")
    return proc


def runtime_version(runtime: str) -> str:
    proc = run([runtime, "--version"], check=False)
    return (proc.stdout or proc.stderr or "").strip().splitlines()[0] if (proc.stdout or proc.stderr) else "unknown"


def is_rootless(runtime: str) -> bool:
    if runtime != "podman":
        return False
    proc = run([runtime, "info", "--format", "{{.Host.Security.Rootless}}"], check=False)
    return (proc.stdout or "").strip().lower() == "true"


def image_exists(runtime: str, tag: str) -> bool:
    proc = run([runtime, "image", "exists", tag], check=False, capture=False)
    return proc.returncode == 0


def image_inspect(runtime: str, tag: str) -> dict:
    proc = run([runtime, "image", "inspect", tag], check=False)
    if proc.returncode != 0:
        return {}
    try:
        data = json.loads(proc.stdout)
        return data[0] if data else {}
    except (ValueError, IndexError):
        return {}


def container_inspect(runtime: str, name: str) -> dict:
    proc = run([runtime, "container", "inspect", name], check=False)
    if proc.returncode != 0:
        return {}
    try:
        data = json.loads(proc.stdout)
        return data[0] if data else {}
    except (ValueError, IndexError):
        return {}


def container_state(runtime: str, name: str) -> dict:
    info = container_inspect(runtime, name)
    if not info:
        return {"exists": False, "status": "missing"}
    state = info.get("State", {}) or {}
    return {
        "exists": True,
        "status": state.get("Status", "unknown"),
        "running": bool(state.get("Running")),
        "pid": state.get("Pid"),
        "exit_code": state.get("ExitCode"),
        "started_at": state.get("StartedAt"),
        "finished_at": state.get("FinishedAt"),
    }


@dataclass
class RunSpec:
    runtime: str
    name: str
    image: str
    hostname: str
    http_port: int
    https_port: int
    extra_ports: list
    volumes: list          # list of (host_path, container_path, relabel: bool)
    environment: dict
    ulimit_core_zero: bool = True
    devices: list = field(default_factory=list)   # opt-in, e.g. ["/dev/loop12"]
    cap_add: list = field(default_factory=list)   # opt-in, e.g. ["SYS_ADMIN"]
    # Container port that host ``http_port`` is published to.  Defaults to
    # nginx (5666); the storage simulation publishes to the bridge instead.
    container_http_port: int = 5666


def build_run_args(spec: RunSpec) -> list:
    args = [
        spec.runtime, "run", "-d",
        "--name", spec.name,
        "--hostname", spec.hostname,
        "--systemd=always",
        "-p", f"{spec.http_port}:{spec.container_http_port}",
        "-p", f"{spec.https_port}:5667",
    ]
    for port in spec.extra_ports:
        args += ["-p", str(port)]
    if spec.ulimit_core_zero:
        args += ["--ulimit", "core=0:0"]
    for host_path, container_path, relabel in spec.volumes:
        suffix = ":Z" if relabel else ""
        args += ["-v", f"{host_path}:{container_path}{suffix}"]
    for device in spec.devices:
        args += ["--device", device]
    for capability in spec.cap_add:
        args += ["--cap-add", capability]
    for key, value in spec.environment.items():
        args += ["-e", f"{key}={value}"]
    args.append(spec.image)
    return args


def seed_volume(runtime: str, image: str, container_dir: str, host_dir: str) -> bool:
    """Copy an image directory into an empty host directory (first start)."""
    proc = run([
        runtime, "run", "--rm", "--entrypoint", "/bin/sh",
        "-v", f"{host_dir}:/seed-target:Z",
        image, "-c",
        f"if [ -z \"$(ls -A /seed-target 2>/dev/null)\" ]; then "
        f"cp -a {container_dir}/. /seed-target/; fi",
    ], check=False)
    return proc.returncode == 0
