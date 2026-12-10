# SPDX-License-Identifier: MPL-2.0
"""Install the fnOS permission access shim into a running container.

The shim (``src/compat/perm_access.c``) answers the magic ``faccessat`` call
that fnOS's libnperm.so uses for every permission decision.  A stock kernel
returns EBADF for that call, which makes file operations fail (for example
``file.checkUpload`` returning errno 9 and uploads being rejected).

The shim is experimental and opt-in.  Installing it modifies a running
container (copies a shared object, writes systemd drop-ins and restarts the
affected services).  It never touches host block devices, never bypasses fnOS
authentication (the shim performs a real POSIX/ACL permission decision for the
subject named by the caller), and never weakens SELinux or container labels.
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Iterable, Optional

from .runtime import RuntimeError_ as RuntimeError
from .runtime import container_state, detect_runtime, run
from .volume_compat import (
    SHIM_DIR,
    SHIM_NAME as VOLUME_SHIM_NAME,
    _require_container,
    _sha256_file,
    _validate_service,
    build_shim,
    wait_for_service,
)

PERM_SHIM_NAME = "perm_access.so"
PERM_DROPIN_NAME = "60-fnos-perm-access.conf"
DEFAULT_SERVICES = ("trim_main.service", "trim_upload.service")

_REPO_ROOT = Path(__file__).resolve().parents[2]
PERM_SHIM_SOURCE = _REPO_ROOT / "src" / "compat" / "perm_access.c"


def _version_file(service: str) -> str:
    """Per-service version record.

    The shared object is common to every service, but each process only picks
    up a new build when it restarts.  A per-service record prevents a service
    that still runs an older mapping from being reported as up to date just
    because a sibling was reinstalled first.
    """
    return f"{SHIM_DIR}/perm_access.{service}.source.sha256"


def perm_source_version() -> Optional[str]:
    """Return ``source:<sha256>`` for the current shim source, if present."""
    try:
        return "source:" + _sha256_file(PERM_SHIM_SOURCE)
    except OSError:
        return None


def build_perm_shim(output: Path, cc: Optional[str] = None) -> Path:
    """Compile ``perm_access.c`` for the host architecture."""
    return build_shim(Path(output), cc=cc, source=PERM_SHIM_SOURCE)


def _preload_value(container: str, runtime: str) -> str:
    """Build the LD_PRELOAD list for the drop-in.

    The permission shim must not evict the volume semantics shim (both are
    opt-in and may be installed together), so the value includes every shim
    that is actually present in the container.
    """
    paths = []
    for name in (PERM_SHIM_NAME, VOLUME_SHIM_NAME):
        target = f"{SHIM_DIR}/{name}"
        if run(
            [runtime, "exec", container, "test", "-f", target], check=False
        ).returncode == 0:
            paths.append(target)
    return ":".join(paths)


def install_perm_shim(
    container: str,
    *,
    runtime: Optional[str] = None,
    service: str = DEFAULT_SERVICES[0],
    shim: Optional[Path] = None,
    restart: bool = True,
    cc: Optional[str] = None,
) -> dict:
    """Copy the permission shim into ``container`` and enable it for one unit.

    Returns a summary dict.  The caller is responsible for warning the user
    that ``restart=True`` interrupts active sessions for that service.
    """
    service = _validate_service(service)
    runtime = detect_runtime(runtime)
    _require_container(runtime, container)

    custom = shim is not None
    tmpdir = None
    try:
        if shim is None:
            tmpdir = tempfile.TemporaryDirectory(prefix="fnos-perm-shim-")
            shim = build_perm_shim(Path(tmpdir.name) / PERM_SHIM_NAME, cc=cc)
        shim = Path(shim)
        if not shim.is_file():
            raise RuntimeError(f"shim not found: {shim}")

        version = (
            ("custom:" + _sha256_file(shim)) if custom else perm_source_version()
        )
        dropin = f"/etc/systemd/system/{service}.d/{PERM_DROPIN_NAME}"
        target = f"{SHIM_DIR}/{PERM_SHIM_NAME}"
        run([runtime, "exec", container, "mkdir", "-p", SHIM_DIR])
        run([runtime, "cp", str(shim), f"{container}:{target}"])
        run([runtime, "exec", container, "chmod", "0644", target])
        if version:
            run(
                [runtime, "exec", "-i", container, "sh", "-c",
                 f"cat > {_version_file(service)}"],
                input_text=version + "\n",
            )

        preload = _preload_value(container, runtime)
        script = (
            f"set -eu; mkdir -p /etc/systemd/system/{service}.d; "
            f"cat > {dropin}; systemctl daemon-reload"
        )
        run(
            [runtime, "exec", "-i", container, "sh", "-c", script],
            input_text=f"[Service]\nEnvironment=LD_PRELOAD={preload}\n",
        )
        if restart:
            run([runtime, "exec", container, "systemctl", "restart", service])
    finally:
        if tmpdir is not None:
            tmpdir.cleanup()

    return {
        "runtime": runtime,
        "container": container,
        "service": service,
        "shim": target,
        "dropin": dropin,
        "preload": preload,
        "version": version,
        "restarted": restart,
    }


def uninstall_perm_shim(
    container: str,
    *,
    runtime: Optional[str] = None,
    services: Iterable[str] = DEFAULT_SERVICES,
    restart: bool = True,
    remove_shim: bool = False,
) -> dict:
    runtime = detect_runtime(runtime)
    _require_container(runtime, container)
    removed = []
    for service in services:
        service = _validate_service(service)
        dropin = f"/etc/systemd/system/{service}.d/{PERM_DROPIN_NAME}"
        run(
            [runtime, "exec", container, "sh", "-c",
             f"rm -f {dropin}; systemctl daemon-reload"]
        )
        if restart:
            run([runtime, "exec", container, "systemctl", "restart", service])
        removed.append({"service": service, "dropin": dropin})
    if remove_shim:
        run(
            [
                runtime,
                "exec",
                container,
                "sh",
                "-c",
                f"rm -f {SHIM_DIR}/{PERM_SHIM_NAME} "
                f"{SHIM_DIR}/perm_access.*.source.sha256",
            ],
            check=False,
        )
    return {
        "runtime": runtime,
        "container": container,
        "services": removed,
        "restarted": restart,
    }


def perm_shim_status(
    container: str,
    *,
    runtime: Optional[str] = None,
    service: str = DEFAULT_SERVICES[0],
) -> dict:
    service = _validate_service(service)
    runtime = detect_runtime(runtime)
    state = container_state(runtime, container)
    if state.get("status") != "running":
        return {"container": container, "status": state.get("status", "missing")}
    target = f"{SHIM_DIR}/{PERM_SHIM_NAME}"
    shim_exists = (
        run([runtime, "exec", container, "test", "-f", target], check=False).returncode
        == 0
    )
    dropin = f"/etc/systemd/system/{service}.d/{PERM_DROPIN_NAME}"
    dropin_exists = (
        run([runtime, "exec", container, "test", "-f", dropin], check=False).returncode
        == 0
    )
    version_result = run(
        [runtime, "exec", container, "cat", _version_file(service)], check=False
    )
    installed_version = (version_result.stdout or "").strip() or None
    expected_version = perm_source_version()
    up_to_date = (
        installed_version == expected_version if expected_version else None
    )
    env = run(
        [runtime, "exec", container, "systemctl", "show", service, "-p", "Environment"],
        check=False,
    )
    loaded = target in (env.stdout or "")
    active = run(
        [runtime, "exec", container, "systemctl", "is-active", service], check=False
    ).stdout.strip()
    pid = run(
        [runtime, "exec", container, "systemctl", "show", service,
         "-p", "MainPID", "--value"],
        check=False,
    ).stdout.strip()
    loaded_in_process = False
    if pid.isdigit() and int(pid) > 0:
        loaded_in_process = (
            run(
                [runtime, "exec", container, "grep", "-q", PERM_SHIM_NAME,
                 f"/proc/{pid}/maps"],
                check=False,
            ).returncode
            == 0
        )
    return {
        "container": container,
        "service": service,
        "shim": target,
        "shim_installed": shim_exists,
        "dropin_installed": dropin_exists,
        "installed_version": installed_version,
        "expected_version": expected_version,
        "up_to_date": up_to_date,
        "loaded_in_environment": loaded,
        "loaded_in_process": loaded_in_process,
        "service_state": active or "unknown",
    }


def ensure_perm_shim(
    container: str,
    *,
    runtime: Optional[str] = None,
    services: Iterable[str] = DEFAULT_SERVICES,
    cc: Optional[str] = None,
    timeout: float = 180.0,
) -> dict:
    """Make the permission shim active for every service, installing if needed.

    Safe to call on every start: services that already load the current shim
    are left alone.  The container must already be running.
    """
    runtime = detect_runtime(runtime)
    _require_container(runtime, container)
    results = {}
    for service in services:
        service = _validate_service(service)
        if not wait_for_service(
            container, runtime=runtime, service=service, timeout=timeout
        ):
            raise RuntimeError(
                f"{service} did not become active within {timeout:.0f}s; "
                "the permission shim was not installed"
            )
        status = perm_shim_status(container, runtime=runtime, service=service)
        if (
            status.get("shim_installed")
            and status.get("dropin_installed")
            and status.get("loaded_in_process")
            and status.get("up_to_date") is not False
        ):
            results[service] = {**status, "action": "already-loaded"}
            continue
        install_perm_shim(
            container, runtime=runtime, service=service, restart=True, cc=cc
        )
        if not wait_for_service(
            container, runtime=runtime, service=service, timeout=timeout
        ):
            raise RuntimeError(
                f"{service} did not return to active after the restart"
            )
        status = perm_shim_status(container, runtime=runtime, service=service)
        if not status.get("loaded_in_process"):
            raise RuntimeError(
                "permission shim was installed but is not loaded in the running "
                f"process of {service}; check `systemctl status {service}` "
                "inside the container"
            )
        results[service] = {**status, "action": "installed"}
    actions = {entry["action"] for entry in results.values()}
    return {
        "container": container,
        "services": results,
        "loaded_in_process": all(
            entry.get("loaded_in_process") for entry in results.values()
        ),
        "action": "already-loaded" if actions == {"already-loaded"} else "installed",
    }
