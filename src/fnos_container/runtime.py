# SPDX-License-Identifier: MPL-2.0
"""Container runtime detection and helpers (Podman first, Docker compatible)."""

from __future__ import annotations

import json
import os
import shlex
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
    volumes: list          # list of (host_path, container_path, options)
    environment: dict
    ulimit_core_zero: bool = True
    devices: list = field(default_factory=list)   # opt-in, e.g. ["/dev/loop12"]
    cap_add: list = field(default_factory=list)   # opt-in, e.g. ["SYS_ADMIN"]
    # Opt-in seccomp profile (io_uring).  Derived from the runtime's own
    # default profile; SELinux stays enforcing.
    seccomp_profile: Optional[str] = None
    # Container port that host ``http_port`` is published to.  Defaults to
    # nginx (5666); the storage simulation publishes to the bridge instead.
    container_http_port: int = 5666
    web_local_only: bool = False


def _volume_options(options) -> str:
    """Normalise a volume option triple into a Podman/Docker suffix.

    Older callers passed a boolean for SELinux relabelling; accept that for
    compatibility but never emit an empty ``:`` suffix.
    """
    if options is True:
        options = "Z"
    elif options is False or options is None:
        options = ""
    if not isinstance(options, str):
        raise ValueError(f"invalid volume mount options: {options!r}")
    allowed = {"Z", "z", "ro", "rw"}
    for item in filter(None, options.split(",")):
        if item not in allowed:
            raise ValueError(f"invalid volume mount option: {item!r}")
    return options


def build_run_args(spec: RunSpec) -> list:
    bind = "127.0.0.1:" if spec.web_local_only else ""
    args = [
        spec.runtime, "run", "-d",
        "--name", spec.name,
        "--hostname", spec.hostname,
        "-p", f"{bind}{spec.http_port}:{spec.container_http_port}",
        "-p", f"{bind}{spec.https_port}:5667",
    ]
    # --systemd is a Podman flag.  Docker rejects it outright; Docker users
    # need the systemd stop signal instead, and rootless Docker systemd
    # support remains experimental (documented, not assumed).
    if spec.runtime == "podman":
        args += ["--systemd=always"]
    elif spec.runtime == "docker":
        args += ["--stop-signal", "SIGRTMIN+3"]
    for port in spec.extra_ports:
        args += ["-p", str(port)]
    if spec.ulimit_core_zero:
        args += ["--ulimit", "core=0:0"]
    if spec.seccomp_profile:
        if not os.path.isfile(spec.seccomp_profile):
            raise ValueError(f"seccomp profile not found: {spec.seccomp_profile}")
        args += ["--security-opt", f"seccomp={spec.seccomp_profile}"]
    for host_path, container_path, options in spec.volumes:
        options = _volume_options(options)
        suffix = f":{options}" if options else ""
        args += ["-v", f"{host_path}:{container_path}{suffix}"]
    for device in spec.devices:
        args += ["--device", device]
    for capability in spec.cap_add:
        args += ["--cap-add", capability]
    for key, value in spec.environment.items():
        args += ["-e", f"{key}={value}"]
    args.append(spec.image)
    return args


def seed_volume(runtime: str, image: str, container_dir: str, host_dir: str,
                options: str = "Z") -> bool:
    """Copy an image directory into an empty host directory (first start).

    ``options`` controls SELinux relabelling exactly like a normal bind mount;
    callers must pass the deployment's configured label policy instead of
    assuming ``:Z``.  The helper runs without network access and without
    privilege escalation.
    """
    options = _volume_options(options)
    suffix = f":{options}" if options else ""
    script = (
        'if [ -z "$(ls -A /seed-target 2>/dev/null)" ]; then '
        f'cp -a {shlex.quote(container_dir)}/. /seed-target/; fi'
    )
    # fnOS 1.2.1202 creates the app root on first installation. An empty
    # bind mount is sufficient if this optional seed is absent in the ISO.
    if container_dir == "/usr/local/apps":
        script = 'if [ ! -e /usr/local/apps ] && [ ! -L /usr/local/apps ]; then exit 0; fi; ' + script
    proc = run([
        runtime, "run", "--rm", "--network", "none",
        "--security-opt", "no-new-privileges",
        "--entrypoint", "/bin/sh",
        "-v", f"{host_dir}:/seed-target{suffix}",
        image, "-c", script,
    ], check=False)
    return proc.returncode == 0
