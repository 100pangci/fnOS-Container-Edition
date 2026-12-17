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
GLOBAL_PRELOAD = "/etc/ld.so.preload"

# Every long-running fnOS service that links libnperm.so / libnfile.so /
# libtrimacl.so (or loads handler plugins that do) must load the shim.  A
# per-service systemd drop-in only affects processes started after it is
# written, so a service that predates the installation keeps answering magic
# faccessat calls with EBADF.  That is not limited to the file services: the
# app center asks sysinfo_service for trim access status, and a stale sysinfo
# process makes every application permission show "path inaccessible".
#
# Applications launched by the app center additionally scrub their
# environment, so they do not inherit LD_PRELOAD from the app center drop-in;
# GLOBAL_PRELOAD is what covers those child processes.
DEFAULT_SERVICES = (
    "trim_main.service",          # loads filemanager.hdl / storage.hdl
    "trim_upload.service",        # uploadsrv
    "finder_service.service",
    "filestor_service.service",
    "trim_app_center.service",
    "sysinfo_service.service",    # com.trim.sysinfo.trimAccessStat
    "trim_open_gateway.service",
    "share_service.service",
    "dlcenter.service",
    "multiple-downloads.service",
    "backup_service.service",
    "sysrestore.service",
    "imagesrv.service",
    "trim_sharelink.service",
    "eventlogger_service.service",
)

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


# ---------------------------------------------------------------------------
# Container-global ld.so.preload
#
# A systemd drop-in covers only that one unit, and app-center children scrub
# their environment, so neither mechanism reaches every process.  Writing the
# shims into /etc/ld.so.preload covers every program the container execs from
# then on.  Both shims initialise lazily (pthread_once, no ELF constructor), and
# both fall through to the real symbol for ordinary calls, so preloading them
# container-wide is safe.  Already-running processes still need a restart; the
# per-service drop-ins plus the status check below handle those.
# ---------------------------------------------------------------------------

_MANAGED_SHIMS = (PERM_SHIM_NAME, VOLUME_SHIM_NAME)


def managed_preload_paths() -> tuple[str, ...]:
    return tuple(f"{SHIM_DIR}/{name}" for name in _MANAGED_SHIMS)


def _read_global_preload(container: str, runtime: str) -> list[str]:
    """Return the active entries of /etc/ld.so.preload (comments dropped)."""
    proc = run(
        [runtime, "exec", container, "sh", "-c",
         f"test -f {GLOBAL_PRELOAD} && cat {GLOBAL_PRELOAD} || true"],
        check=False,
    )
    entries = []
    for raw in (proc.stdout or "").splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            entries.append(line)
    return entries


def _write_global_preload(
    container: str, runtime: str, entries: list[str]
) -> None:
    if entries:
        run(
            [runtime, "exec", "-i", container, "sh", "-c",
             f"set -eu; umask 022; cat > {GLOBAL_PRELOAD}"],
            input_text="\n".join(entries) + "\n",
        )
    else:
        run(
            [runtime, "exec", container, "rm", "-f", GLOBAL_PRELOAD],
            check=False,
        )


def global_preload_status(
    container: str, *, runtime: Optional[str] = None
) -> dict:
    """Report which shims are globally preloaded and whether they exist."""
    runtime = detect_runtime(runtime)
    state = container_state(runtime, container)
    if state.get("status") != "running":
        return {"container": container, "status": state.get("status", "missing")}
    entries = _read_global_preload(container, runtime)
    managed = managed_preload_paths()
    present = [entry for entry in entries if entry in managed]
    existing = [
        path
        for path in managed
        if run(
            [runtime, "exec", container, "test", "-f", path], check=False
        ).returncode == 0
    ]
    return {
        "container": container,
        "preload": GLOBAL_PRELOAD,
        "entries": entries,
        "managed_present": present,
        "managed_existing": existing,
        "installed": all(path in entries for path in existing),
        "missing": [path for path in existing if path not in entries],
    }


def install_global_preload(
    container: str, *, runtime: Optional[str] = None
) -> dict:
    """Add every shim present in the container to /etc/ld.so.preload.

    Foreign entries are preserved.  Existing managed entries are moved to the
    front (permission shim first) and de-duplicated.  The file is left alone
    when it already has the desired content, so callers can run this on every
    start.
    """
    runtime = detect_runtime(runtime)
    _require_container(runtime, container)
    current = _read_global_preload(container, runtime)
    managed = managed_preload_paths()
    existing = [
        path
        for path in managed
        if run(
            [runtime, "exec", container, "test", "-f", path], check=False
        ).returncode == 0
    ]
    foreign = []
    for entry in current:
        if entry in managed or entry in foreign:
            continue
        foreign.append(entry)
    desired = existing + foreign
    changed = desired != current
    if changed:
        _write_global_preload(container, runtime, desired)
    return {
        "container": container,
        "preload": GLOBAL_PRELOAD,
        "entries": desired,
        "changed": changed,
    }


def uninstall_global_preload(
    container: str,
    *,
    runtime: Optional[str] = None,
    names: Iterable[str] = (PERM_SHIM_NAME,),
) -> dict:
    """Remove the named shims from /etc/ld.so.preload, keeping foreign entries."""
    runtime = detect_runtime(runtime)
    _require_container(runtime, container)
    removed = {f"{SHIM_DIR}/{name}" for name in names}
    current = _read_global_preload(container, runtime)
    desired = [entry for entry in current if entry not in removed]
    changed = desired != current
    if changed:
        _write_global_preload(container, runtime, desired)
    return {
        "container": container,
        "preload": GLOBAL_PRELOAD,
        "entries": desired,
        "changed": changed,
        "removed": sorted(removed.intersection(current)),
    }


def _unit_state(container: str, runtime: str, service: str) -> dict:
    """Return systemd's LoadState / ActiveState / UnitFileState for a unit."""
    proc = run(
        [runtime, "exec", container, "systemctl", "show", service,
         "-p", "LoadState", "-p", "ActiveState", "-p", "UnitFileState"],
        check=False,
    )
    fields = {}
    for raw in (proc.stdout or "").splitlines():
        key, sep, value = raw.partition("=")
        if sep:
            fields[key.strip()] = value.strip()
    return {
        "exists": fields.get("LoadState") not in (None, "", "not-found"),
        "active": fields.get("ActiveState") == "active",
        "enabled": fields.get("UnitFileState", ""),
    }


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
        global_preload = install_global_preload(container, runtime=runtime)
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
        "global_preload": global_preload,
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
        state = _unit_state(container, runtime, service)
        if not state["exists"]:
            removed.append({"service": service, "dropin": None, "skipped": "missing"})
            continue
        dropin = f"/etc/systemd/system/{service}.d/{PERM_DROPIN_NAME}"
        run(
            [runtime, "exec", container, "sh", "-c",
             f"rm -f {dropin}; systemctl daemon-reload"]
        )
        # Never restart an inactive unit here: restart would start it, and
        # one-shot units (for example sysrestore) must not be triggered as a
        # side effect of uninstalling the shim.
        if restart and state["active"]:
            run([runtime, "exec", container, "systemctl", "restart", service])
        removed.append({"service": service, "dropin": dropin})
    global_preload = uninstall_global_preload(container, runtime=runtime)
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
        "global_preload": global_preload,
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
    are left alone, units that do not exist are skipped, and inactive units
    only get the drop-in (they are never started as a side effect).  The
    container must already be running.
    """
    runtime = detect_runtime(runtime)
    _require_container(runtime, container)
    # Cover app-center children and any service not enumerated below.  This is
    # a no-op until the shim has been copied into the container; every
    # install_perm_shim() call refreshes it afterwards.
    global_preload = install_global_preload(container, runtime=runtime)
    results = {}
    for service in services:
        service = _validate_service(service)
        state = _unit_state(container, runtime, service)
        if not state["exists"]:
            results[service] = {
                "service": service,
                "action": "missing",
                "shim": f"{SHIM_DIR}/{PERM_SHIM_NAME}",
                "loaded_in_process": False,
                "service_state": "missing",
            }
            continue
        if not state["active"]:
            # Install the drop-in but do not start the unit.  Starting a
            # one-shot unit (sysrestore) would perform real work just because
            # the shim was installed; the global preload and the drop-in cover
            # it when it is legitimately started later.
            install_perm_shim(
                container, runtime=runtime, service=service, restart=False, cc=cc
            )
            status = perm_shim_status(container, runtime=runtime, service=service)
            results[service] = {
                **status,
                "action": "configured-inactive",
                "loaded_in_process": False,
            }
            continue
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
    checked = [
        entry
        for entry in results.values()
        if entry["action"] in ("installed", "already-loaded")
    ]
    return {
        "container": container,
        "services": results,
        "global_preload": global_preload,
        "loaded_in_process": bool(checked)
        and all(entry.get("loaded_in_process") for entry in checked),
        "action": "already-loaded" if actions == {"already-loaded"} else "installed",
    }
