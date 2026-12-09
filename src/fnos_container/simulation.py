# SPDX-License-Identifier: MPL-2.0
"""Install and manage the in-container storage metadata simulation service.

The service is the existing ``fnos_bridge`` proxy, run inside the fnOS
container on loopback-to-nginx.  ``start`` publishes the host HTTP port to
this bridge, so the browser receives a volume view without touching block
devices, mounts or SELinux.  Only JSON-RPC metadata is rewritten.
"""

from __future__ import annotations

import subprocess
import time
from pathlib import Path
from typing import Optional

from .runtime import RuntimeError_, detect_runtime, run

SERVICE = "fnos-storage-simulation.service"
SIM_DIR = "/usr/local/lib/fnos-container"
UNIT_PATH = "/etc/systemd/system/" + SERVICE
BRIDGE_PORT = 5668
NGINX_PORT = 5666


def bridge_source_dir() -> Path:
    return Path(__file__).resolve().parents[1] / "fnos_bridge"


def build_unit(*, port: int, volume_mount: str, volume_size: int) -> str:
    return (
        "[Unit]\n"
        "Description=fnOS storage metadata simulation bridge (no block devices)\n"
        "After=network.target\n"
        "Wants=network.target\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        "Environment=PYTHONPATH=" + SIM_DIR + "\n"
        "ExecStart=/usr/bin/python3 -m fnos_bridge.service"
        f" --listen 0.0.0.0:{port}"
        f" --upstream-host 127.0.0.1 --upstream-port {NGINX_PORT}"
        f" --volume-mount {volume_mount} --volume-size {volume_size}"
        " --allow-non-loopback\n"
        "Restart=on-failure\n"
        "RestartSec=2\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


def _exec(container: str, args: list, *, runtime: Optional[str] = None,
          check: bool = True, input_text: Optional[str] = None):
    runtime = runtime or detect_runtime()
    return run([runtime, "exec"] + (["-i"] if input_text is not None else [])
               + [container] + args, check=check, input_text=input_text)


def wait_for_systemd(container: str, *, runtime: Optional[str] = None,
                     timeout: float = 90.0, interval: float = 2.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        proc = _exec(container, ["systemctl", "is-system-running"], runtime=runtime,
                     check=False)
        state = (proc.stdout or "").strip()
        if state in ("running", "degraded", "starting"):
            return True
        time.sleep(interval)
    return False


def copy_bridge(container: str, *, runtime: Optional[str] = None) -> None:
    runtime = runtime or detect_runtime()
    src = bridge_source_dir()
    if not (src / "__init__.py").is_file():
        raise RuntimeError_(
            f"bridge source not found: {src}; run from the fnOS-Container-Edition checkout"
        )
    _exec(container, ["mkdir", "-p", SIM_DIR], runtime=runtime)
    _exec(container, ["rm", "-rf", SIM_DIR + "/fnos_bridge"], runtime=runtime)
    run([runtime, "cp", str(src), f"{container}:{SIM_DIR}/"], check=True)


def install(container: str, *, runtime: Optional[str] = None,
            port: int = BRIDGE_PORT, volume_mount: str = "/vol1",
            volume_size: int = 8 * 1024 ** 3, restart: bool = False) -> dict:
    runtime = runtime or detect_runtime()
    if not wait_for_systemd(container, runtime=runtime):
        raise RuntimeError_("container systemd did not become ready")
    probe = _exec(container, ["sh", "-c", "test -x /usr/bin/python3"], runtime=runtime,
                  check=False)
    if probe.returncode != 0:
        raise RuntimeError_("container has no /usr/bin/python3; cannot run storage simulation")
    _exec(container, ["mkdir", "-p", volume_mount], runtime=runtime, check=False)

    copy_bridge(container, runtime=runtime)
    unit = build_unit(port=port, volume_mount=volume_mount, volume_size=volume_size)
    current = _exec(container, ["cat", UNIT_PATH], runtime=runtime, check=False)
    changed = (current.returncode != 0 or (current.stdout or "") != unit)
    if changed:
        _exec(container, ["sh", "-c", f"cat > {UNIT_PATH}"], runtime=runtime,
              input_text=unit)
        _exec(container, ["systemctl", "daemon-reload"], runtime=runtime)
    _exec(container, ["systemctl", "enable", SERVICE], runtime=runtime, check=False)
    _exec(container, ["systemctl", "restart" if (changed or restart) else "start", SERVICE],
          runtime=runtime)

    deadline = time.time() + 30
    active = False
    while time.time() < deadline:
        state = _exec(container, ["systemctl", "is-active", SERVICE],
                      runtime=runtime, check=False)
        if (state.stdout or "").strip() == "active":
            active = True
            break
        time.sleep(1)
    info = status(container, runtime=runtime)
    if not active or not info.get("active"):
        detail = _exec(container, ["systemctl", "status", SERVICE, "--no-pager", "-n", "20"],
                       runtime=runtime, check=False)
        raise RuntimeError_(
            "storage simulation service failed to start:\n"
            + (detail.stdout or detail.stderr or "").strip()
        )
    return {"action": "installed" if changed else "already-active", **info}


def status(container: str, *, runtime: Optional[str] = None) -> dict:
    runtime = runtime or detect_runtime()
    unit = _exec(container, ["cat", UNIT_PATH], runtime=runtime, check=False)
    active = _exec(container, ["systemctl", "is-active", SERVICE], runtime=runtime,
                   check=False)
    pid = _exec(container, ["systemctl", "show", SERVICE, "-p", "MainPID", "--value"],
                runtime=runtime, check=False)
    return {
        "service": SERVICE,
        "installed": unit.returncode == 0,
        "active": (active.stdout or "").strip() == "active",
        "pid": (pid.stdout or "").strip(),
    }


def uninstall(container: str, *, runtime: Optional[str] = None,
              remove_files: bool = False) -> dict:
    runtime = runtime or detect_runtime()
    _exec(container, ["systemctl", "disable", "--now", SERVICE], runtime=runtime,
          check=False)
    _exec(container, ["rm", "-f", UNIT_PATH], runtime=runtime, check=False)
    _exec(container, ["systemctl", "daemon-reload"], runtime=runtime, check=False)
    if remove_files:
        _exec(container, ["rm", "-rf", SIM_DIR + "/fnos_bridge"], runtime=runtime,
              check=False)
    return status(container, runtime=runtime)


__all__ = [
    "SERVICE", "SIM_DIR", "UNIT_PATH", "BRIDGE_PORT", "NGINX_PORT",
    "bridge_source_dir", "build_unit", "wait_for_systemd", "copy_bridge",
    "install", "status", "uninstall",
]