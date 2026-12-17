# SPDX-License-Identifier: MPL-2.0
"""Install the fnOS volume semantics shim into a running container.

The shim (``src/compat/volume_semantics.c``) restores two trimfs behaviours on
an ordinary Linux kernel:

* delete interception / trash (the negative-dirfd ``unlinkat`` calls);
* POSIX ACL mask insertion so fnOS ACL writes stop failing with ``EINVAL``.

The shim is experimental and opt-in.  Installing it modifies a running
container (copies a shared object, writes a systemd drop-in and restarts one
service).  It never touches host block devices or the container's mounts.
"""

from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
import tempfile
import uuid
import time
from pathlib import Path
from typing import Iterable, Optional

from .runtime import RuntimeError_ as RuntimeError
from .runtime import container_state, detect_runtime, run

SHIM_NAME = "volume_semantics.so"
SHIM_DIR = "/usr/local/lib/fnos-container"
# Services that link libnperm.so or call the trimfs magic syscalls.  Verified
# with readelf on fnOS 1.2.1000:
#   trim            -> loads filemanager.hdl (faccessat/unlinkat/syscall)
#   uploadsrv       -> libnperm.so + direct syscall()
#   finder_service  -> libnperm.so + direct syscall()
#   filestor_service-> libnperm.so + direct syscall()
# Injecting only the two Web services left finder/filestor answering permission
# checks against the stock kernel (EBADF) and skipping trash semantics.
DEFAULT_SERVICES = (
    "trim_main.service",
    "trim_upload.service",
    "finder_service.service",
    "filestor_service.service",
)
DEFAULT_SERVICE = DEFAULT_SERVICES[0]
SERVICE_RE = re.compile(r"^[A-Za-z0-9_.@-]+\.service$")

_REPO_ROOT = Path(__file__).resolve().parents[2]
SHIM_SOURCE = _REPO_ROOT / "src" / "compat" / "volume_semantics.c"
VERSION_FILE = SHIM_DIR + "/volume_semantics.source.sha256"


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def source_version() -> Optional[str]:
    """Return ``source:<sha256>`` for the current shim source, if present."""
    try:
        return "source:" + _sha256_file(SHIM_SOURCE)
    except OSError:
        return None


def build_shim(output: Path, cc: Optional[str] = None, source: Optional[Path] = None) -> Path:
    """Compile the shim for the host architecture.

    The result is loaded inside the container, so the build environment must
    provide a glibc no newer than the container's.  Record the compiler version
    in the returned path's caller if reproducibility matters.
    """
    source = Path(source) if source else SHIM_SOURCE
    if not source.is_file():
        raise RuntimeError(f"shim source not found: {source}")
    compiler = cc or shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
    if not compiler:
        raise RuntimeError("no C compiler found (install gcc or clang)")
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        compiler,
        "-shared",
        "-fPIC",
        "-O2",
        "-Wall",
        "-Wextra",
        "-o",
        str(output),
        str(source),
        "-ldl",
    ]
    proc = subprocess.run(cmd, text=True, capture_output=True, check=False)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"shim build failed ({proc.returncode}): {detail}")
    return output


def _require_container(runtime: str, container: str) -> None:
    state = container_state(runtime, container)
    if state.get("status") != "running":
        raise RuntimeError(
            f"container {container!r} is not running (status: {state.get('status', 'missing')})"
        )


def _validate_service(service: str) -> str:
    if not SERVICE_RE.fullmatch(service):
        raise RuntimeError(f"invalid systemd unit name: {service!r}")
    return service


def wait_for_service(
    container: str,
    *,
    runtime: Optional[str] = None,
    service: str = DEFAULT_SERVICE,
    timeout: float = 120.0,
    interval: float = 2.0,
) -> bool:
    """Wait until ``service`` is active inside a booting container."""
    service = _validate_service(service)
    runtime = detect_runtime(runtime)
    deadline = time.monotonic() + timeout
    while True:
        proc = run(
            [runtime, "exec", container, "systemctl", "is-active", service],
            check=False,
        )
        if (proc.stdout or "").strip() == "active":
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(interval)


def stage_shim(execute, runtime, container, source, target):
    """Validate the candidate against container libc before replacing preload."""
    staged = target + ".candidate-" + uuid.uuid4().hex
    try:
        execute([runtime, "cp", str(source), f"{container}:{staged}"])
        execute([runtime, "exec", container, "chmod", "0644", staged])
        execute([runtime, "exec", container, "python3", "-I", "-c",
                 "import ctypes,sys; ctypes.CDLL(sys.argv[1])", staged])
        execute([runtime, "exec", container, "mv", "-f", staged, target])
    finally:
        execute([runtime, "exec", container, "rm", "-f", staged], check=False)


def install_shim(
    container: str,
    *,
    runtime: Optional[str] = None,
    service: str = DEFAULT_SERVICE,
    shim: Optional[Path] = None,
    restart: bool = True,
    cc: Optional[str] = None,
) -> dict:
    """Copy the shim into ``container`` and enable it for one systemd unit.

    Returns a summary dict.  The caller is responsible for warning the user
    that ``restart=True`` interrupts active Web sessions for that service.
    """
    service = _validate_service(service)
    runtime = detect_runtime(runtime)
    _require_container(runtime, container)

    custom = shim is not None
    if shim is None:
        tmpdir = tempfile.mkdtemp(prefix="fnos-shim-")
        shim = build_shim(Path(tmpdir) / SHIM_NAME, cc=cc)
    shim = Path(shim)
    if not shim.is_file():
        raise RuntimeError(f"shim not found: {shim}")

    version = ("custom:" + _sha256_file(shim)) if custom else source_version()
    dropin = f"/etc/systemd/system/{service}.d/50-fnos-volume-semantics.conf"
    target = f"{SHIM_DIR}/{SHIM_NAME}"
    run([runtime, "exec", container, "mkdir", "-p", SHIM_DIR])
    stage_shim(run, runtime, container, shim, target)
    if version:
        run(
            [runtime, "exec", "-i", container, "sh", "-c",
             f"cat > {VERSION_FILE}"],
            input_text=version + "\n",
        )

    script = (
        f"set -eu; mkdir -p /etc/systemd/system/{service}.d; "
        f"cat > {dropin}; systemctl daemon-reload"
    )
    run(
        [runtime, "exec", "-i", container, "sh", "-c", script],
        input_text=f"[Service]\nEnvironment=LD_PRELOAD={target}\n",
    )
    if restart:
        run([runtime, "exec", container, "systemctl", "restart", service])

    return {
        "runtime": runtime,
        "container": container,
        "service": service,
        "shim": target,
        "dropin": dropin,
        "version": version,
        "restarted": restart,
    }


def uninstall_shim(
    container: str,
    *,
    runtime: Optional[str] = None,
    services: Optional[Iterable[str]] = None,
    service: Optional[str] = None,
    restart: bool = True,
    remove_shim: bool = False,
) -> dict:
    if service is not None:
        target_services = (service,)
    elif services is not None:
        target_services = tuple(services)
    else:
        target_services = DEFAULT_SERVICES
    runtime = detect_runtime(runtime)
    _require_container(runtime, container)
    removed = []
    for svc in target_services:
        svc = _validate_service(svc)
        dropin = f"/etc/systemd/system/{svc}.d/50-fnos-volume-semantics.conf"
        run(
            [runtime, "exec", container, "sh", "-c",
             f"rm -f {dropin}; systemctl daemon-reload"]
        )
        if restart:
            run([runtime, "exec", container, "systemctl", "restart", svc])
        removed.append({"service": svc, "dropin": dropin})
    if remove_shim:
        run(
            [
                runtime,
                "exec",
                container,
                "rm",
                "-f",
                f"{SHIM_DIR}/{SHIM_NAME}",
                VERSION_FILE,
            ],
            check=False,
        )
    return {
        "runtime": runtime,
        "container": container,
        "services": removed,
        "restarted": restart,
    }


def shim_status(
    container: str,
    *,
    runtime: Optional[str] = None,
    service: str = DEFAULT_SERVICE,
) -> dict:
    service = _validate_service(service)
    runtime = detect_runtime(runtime)
    state = container_state(runtime, container)
    if state.get("status") != "running":
        return {"container": container, "status": state.get("status", "missing")}
    target = f"{SHIM_DIR}/{SHIM_NAME}"
    shim_exists = run(
        [runtime, "exec", container, "test", "-f", target], check=False
    ).returncode == 0
    dropin = f"/etc/systemd/system/{service}.d/50-fnos-volume-semantics.conf"
    dropin_exists = run(
        [runtime, "exec", container, "test", "-f", dropin], check=False
    ).returncode == 0
    version_result = run(
        [runtime, "exec", container, "cat", VERSION_FILE], check=False
    )
    installed_version = (version_result.stdout or "").strip() or None
    expected_version = source_version()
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
        [
            runtime,
            "exec",
            container,
            "systemctl",
            "show",
            service,
            "-p",
            "MainPID",
            "--value",
        ],
        check=False,
    ).stdout.strip()
    loaded_in_process = False
    maps_error = ""
    if pid.isdigit() and int(pid) > 0:
        probe = run(
            [runtime, "exec", container, "grep", "-Fq", target, f"/proc/{pid}/maps"],
            check=False,
        )
        loaded_in_process = probe.returncode == 0
        if probe.returncode not in (0, 1):
            maps_error = (probe.stderr or "").strip() or f"cannot inspect /proc/{pid}/maps"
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
        "maps_error": maps_error,
        "service_state": active or "unknown",
    }


def ensure_shim(
    container: str,
    *,
    runtime: Optional[str] = None,
    services: Optional[Iterable[str]] = None,
    service: Optional[str] = None,
    cc: Optional[str] = None,
    timeout: float = 180.0,
) -> dict:
    """Make the shim active for every target service, installing if needed.

    Safe to call on every start: when the drop-in, the shared object and the
    running process already match, nothing is copied and no service restarts.
    The container must already be running; this waits for each unit to come up
    so it does not race the container's systemd boot.
    """
    if service is not None:
        target_services = (service,)
    elif services is not None:
        target_services = tuple(services)
    else:
        target_services = DEFAULT_SERVICES
    runtime = detect_runtime(runtime)
    _require_container(runtime, container)
    results = {}
    for svc in target_services:
        svc = _validate_service(svc)
        if not wait_for_service(
            container, runtime=runtime, service=svc, timeout=timeout
        ):
            raise RuntimeError(
                f"{svc} did not become active within {timeout:.0f}s; "
                "the shim was not installed"
            )
        status = shim_status(container, runtime=runtime, service=svc)
        if (
            status.get("shim_installed")
            and status.get("dropin_installed")
            and status.get("loaded_in_process")
            and status.get("up_to_date") is not False
        ):
            results[svc] = {**status, "action": "already-loaded"}
            continue
        install_shim(container, runtime=runtime, service=svc, restart=True, cc=cc)
        if not wait_for_service(
            container, runtime=runtime, service=svc, timeout=timeout
        ):
            raise RuntimeError(f"{svc} did not return to active after the restart")
        status = shim_status(container, runtime=runtime, service=svc)
        if not status.get("loaded_in_process"):
            raise RuntimeError(
                "shim was installed but is not loaded in the running process of "
                f"{svc}; check `systemctl status {svc}` inside the container"
            )
        results[svc] = {**status, "action": "installed"}
    actions = {entry["action"] for entry in results.values()}
    return {
        "container": container,
        "services": results,
        "loaded_in_process": all(
            entry.get("loaded_in_process") for entry in results.values()
        ),
        "action": "already-loaded" if actions == {"already-loaded"} else "installed",
        "shim": f"{SHIM_DIR}/{SHIM_NAME}",
    }