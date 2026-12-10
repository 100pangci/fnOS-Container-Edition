# SPDX-License-Identifier: MPL-2.0
"""Install and manage the in-container storage metadata simulation service.

The service is the existing ``fnos_bridge`` proxy, run inside the fnOS
container on loopback-to-nginx.  ``start`` publishes the host HTTP port to
this bridge, so the browser receives a volume view without touching block
devices, mounts or SELinux.  Only JSON-RPC metadata is rewritten.

Every advertised volume must be a real bind mount inside the container.  The
installer verifies ``/proc/self/mountinfo`` and ``statvfs`` before writing the
service unit; it never creates the mount point itself, because doing so would
silently fall back to the container's writable layer.
"""

from __future__ import annotations

import json
import subprocess
import time
import uuid as uuidlib
from pathlib import Path
from typing import Optional

from .runtime import RuntimeError_, detect_runtime, run

SERVICE = "fnos-storage-simulation.service"
SIM_DIR = "/usr/local/lib/fnos-container"
UNIT_PATH = "/etc/systemd/system/" + SERVICE
VOLUMES_FILE = SIM_DIR + "/volumes.json"
BRIDGE_PORT = 5668
NGINX_PORT = 5666

_VERIFY_SCRIPT = r"""
import json, os, sys
volumes = json.load(sys.stdin)
out = []
for volume in volumes:
    mount = volume["mount"]
    entry = {"mount": mount, "mounted": False}
    try:
        with open("/proc/self/mountinfo", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                parts = line.rstrip("\n").split(" ")
                if len(parts) < 5:
                    continue
                # mountinfo octal-escapes spaces and similar characters.
                point = parts[4].encode().decode("unicode_escape")
                if point == mount:
                    entry["mounted"] = True
                    entry["fstype"] = parts[9] if len(parts) > 9 else ""
                    break
    except OSError as exc:
        entry["error"] = str(exc)
    try:
        st = os.statvfs(mount)
        unit = st.f_frsize or st.f_bsize
        entry["total"] = int(unit * st.f_blocks)
        entry["free"] = int(unit * st.f_bavail)
        entry["readable"] = True
    except OSError as exc:
        entry["readable"] = False
        entry["error"] = exc.strerror or str(exc)
    out.append(entry)
print(json.dumps(out, ensure_ascii=False))
"""


def bridge_source_dir() -> Path:
    return Path(__file__).resolve().parents[1] / "fnos_bridge"


def build_unit(*, port: int, volumes_file: str = VOLUMES_FILE) -> str:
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
        f" --volumes-file {volumes_file}"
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


def validate_volumes(volumes: list) -> list:
    """Normalise and verify the volume list before it reaches the container."""
    if not isinstance(volumes, list):
        raise ValueError("volumes must be a list")
    normalised = []
    seen_mounts = set()
    seen_ids = set()
    for volume in volumes:
        if not isinstance(volume, dict):
            raise ValueError(f"invalid volume entry: {volume!r}")
        mount = volume.get("mount")
        if not isinstance(mount, str) or not (
            mount.startswith("/vol") and mount[4:].isdigit() and int(mount[4:]) >= 1
        ):
            raise ValueError(f"volume mount must be /volN: {mount!r}")
        volume_id = volume.get("id")
        if not isinstance(volume_id, int) or volume_id != int(mount[4:]):
            raise ValueError(f"volume id does not match mount: {mount!r}")
        if mount in seen_mounts or volume_id in seen_ids:
            raise ValueError(f"duplicate volume: {mount}")
        seen_mounts.add(mount)
        seen_ids.add(volume_id)
        name = volume.get("name") or f"vol{volume_id}"
        read_only = volume.get("readOnly", False)
        if not isinstance(read_only, bool):
            raise ValueError(f"volume readOnly must be boolean: {mount}")
        disk_type = volume.get("diskType", "auto")
        if disk_type not in ("auto", "ssd", "hdd"):
            raise ValueError(f"invalid diskType for {mount}: {disk_type!r}")
        uuid_value = volume.get("uuid")
        if uuid_value is None:
            # Derive a stable identifier from the mount instead of writing
            # null.  The bridge uses the same derivation, so the volume keeps
            # its identity across container rebuilds and configuration
            # migrations even before an explicit uuid is supplied.
            uuid_value = str(
                uuidlib.uuid5(uuidlib.NAMESPACE_URL,
                              f"fnos-container:volume:{mount}")
            )
        else:
            try:
                uuid_value = str(uuidlib.UUID(str(uuid_value)))
            except (ValueError, AttributeError) as exc:
                raise ValueError(
                    f"invalid volume uuid for {mount}: {uuid_value!r}"
                ) from exc
        normalised.append({
            "mount": mount,
            "id": volume_id,
            "name": str(name),
            "uuid": uuid_value,
            "readOnly": read_only,
            "diskType": disk_type,
        })
    return normalised


def _verify_inside(container: str, volumes: list, *, runtime: str) -> list:
    """Return mount/statvfs status for every volume, as seen in the container.

    The script is passed as ``python3 -c`` and reads the volume list from
    stdin, so no shell interpolation is involved.
    """
    payload = json.dumps(volumes, ensure_ascii=False)
    proc = _exec(
        container,
        ["/usr/bin/python3", "-c", _VERIFY_SCRIPT],
        runtime=runtime,
        check=False,
        input_text=payload,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError_(f"volume verification failed inside container: {detail}")
    try:
        data = json.loads(proc.stdout or "[]")
    except ValueError as exc:
        raise RuntimeError_(f"volume verification returned invalid JSON: {exc}") from exc
    if not isinstance(data, list):
        raise RuntimeError_("volume verification returned invalid data")
    return data


def install(container: str, *, runtime: Optional[str] = None,
            port: int = BRIDGE_PORT, volumes: Optional[list] = None,
            restart: bool = False) -> dict:
    runtime = runtime or detect_runtime()
    volumes = validate_volumes(volumes or [])
    if not wait_for_systemd(container, runtime=runtime):
        raise RuntimeError_("container systemd did not become ready")
    probe = _exec(container, ["sh", "-c", "test -x /usr/bin/python3"], runtime=runtime,
                  check=False)
    if probe.returncode != 0:
        raise RuntimeError_("container has no /usr/bin/python3; cannot run storage simulation")

    if volumes:
        verified = _verify_inside(container, volumes, runtime=runtime)
        failed = [
            item for item in verified
            if not item.get("mounted") or not item.get("readable")
        ]
        if failed:
            detail = ", ".join(
                f"{item.get('mount')}: "
                f"{'not a mount point' if not item.get('mounted') else item.get('error', 'unreadable')}"
                for item in failed
            )
            raise RuntimeError_(
                "refusing to advertise volumes that are not real container mounts: "
                + detail
                + "; check the host bind mounts instead of letting the container "
                  "create a directory on its writable layer"
            )

    copy_bridge(container, runtime=runtime)
    payload = json.dumps(volumes, indent=2, ensure_ascii=False) + "\n"
    _exec(container, ["sh", "-c",
                      f"mkdir -p {SIM_DIR} && cat > {VOLUMES_FILE}.tmp && "
                      f"mv {VOLUMES_FILE}.tmp {VOLUMES_FILE}"],
          runtime=runtime, input_text=payload)

    unit = build_unit(port=port)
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
    volumes = []
    raw = _exec(container, ["cat", VOLUMES_FILE], runtime=runtime, check=False)
    if raw.returncode == 0 and (raw.stdout or "").strip():
        try:
            volumes = json.loads(raw.stdout)
        except ValueError:
            volumes = []
    return {
        "service": SERVICE,
        "installed": unit.returncode == 0,
        "active": (active.stdout or "").strip() == "active",
        "pid": (pid.stdout or "").strip(),
        "volumes": volumes,
    }


def uninstall(container: str, *, runtime: Optional[str] = None,
              remove_files: bool = False) -> dict:
    runtime = runtime or detect_runtime()
    _exec(container, ["systemctl", "disable", "--now", SERVICE], runtime=runtime,
          check=False)
    _exec(container, ["rm", "-f", UNIT_PATH], runtime=runtime, check=False)
    _exec(container, ["systemctl", "daemon-reload"], runtime=runtime, check=False)
    if remove_files:
        _exec(container, ["rm", "-rf", SIM_DIR + "/fnos_bridge",
                          VOLUMES_FILE], runtime=runtime, check=False)
    return status(container, runtime=runtime)


__all__ = [
    "SERVICE", "SIM_DIR", "UNIT_PATH", "VOLUMES_FILE", "BRIDGE_PORT", "NGINX_PORT",
    "bridge_source_dir", "build_unit", "wait_for_systemd", "copy_bridge",
    "validate_volumes", "install", "status", "uninstall",
]
