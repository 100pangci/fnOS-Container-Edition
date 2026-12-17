# SPDX-License-Identifier: MPL-2.0
"""io_uring access for native fnOS services inside the container.

fnOS' upload service (``/usr/trim/bin/uploadsrv``) links ``liburing`` and
exits immediately when ``io_uring_setup`` fails.  Two independent kernel
controls block it in this deployment model:

1. **seccomp** - Podman's default profile (like Docker's since 2023) has no
   ``io_uring_*`` entry and returns ``ENOSYS``.  This module derives a small
   profile from the runtime's own default: every default rule is preserved,
   only ``io_uring_setup``/``io_uring_enter``/``io_uring_register`` are
   allowed.  The profile is per-container and does not affect the host.

2. **SELinux** - Fedora's targeted policy grants ``anon_inode`` access to
   ``io_uring_t`` for ``named``, ``sssd``, ``mpd``, ... but not for the
   container domains (``container_t``/``container_init_t``).  Fixing this
   requires a host policy module (``selinux/fnos_io_uring.te`` in this
   repository) which an administrator installs explicitly.  This module
   only *reports* that state; it never runs ``semodule`` itself.

Nothing here relaxes SELinux, grants capabilities, or uses ``--privileged``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Optional

REPO_ROOT = Path(__file__).resolve().parents[2]
SELINUX_MODULE_SOURCE = REPO_ROOT / "selinux" / "fnos_io_uring.te"

IO_URING_SYSCALLS = ["io_uring_setup", "io_uring_enter", "io_uring_register"]

# Paths a Linux distribution typically installs the runtime default profile
# to.  Podman reports its own path through ``podman info``; Docker embeds the
# profile and only reads this file when configured to.
DEFAULT_PROFILE_CANDIDATES = (
    "/usr/share/containers/seccomp.json",
    "/etc/containers/seccomp.json",
)


class IoUringError(RuntimeError):
    pass


def _run(cmd: list) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, text=True, capture_output=True, check=False)


def default_seccomp_profile(runtime: str) -> Optional[Path]:
    """Return the runtime's built-in seccomp profile path, if it has one."""
    if runtime == "podman":
        proc = _run(["podman", "info", "--format", "json"])
        path = ""
        if proc.returncode == 0:
            try:
                host = (json.loads(proc.stdout or "{}").get("host") or {})
                path = ((host.get("security") or {}).get("seccompProfilePath")
                        or host.get("seccompProfilePath") or "")
            except ValueError:
                path = ""
        if path and os.path.isfile(path):
            return Path(path)
    for candidate in DEFAULT_PROFILE_CANDIDATES:
        if os.path.isfile(candidate):
            return Path(candidate)
    return None


def derived_profile(source: Path, target: Path) -> Path:
    """Copy ``source`` and allow exactly the three io_uring syscalls.

    Every rule from the runtime's default profile is preserved in order, so
    the result tracks the host distribution's own security baseline instead
    of a frozen snapshot shipped with this project.
    """
    try:
        data = json.loads(Path(source).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise IoUringError(f"cannot read seccomp profile {source}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("syscalls"), list):
        raise IoUringError(f"unexpected seccomp profile format: {source}")

    already = {
        name
        for entry in data["syscalls"]
        for name in entry.get("names", [])
        if name in IO_URING_SYSCALLS
    }
    if already:
        # A future runtime may allow io_uring by default; then the stock
        # profile already provides what we need.
        return Path(source)

    data["syscalls"].append({
        "names": list(IO_URING_SYSCALLS),
        "action": "SCMP_ACT_ALLOW",
    })
    tmp = Path(f"{target}.tmp.{os.getpid()}")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, target)
    return target


def ensure_profile(runtime: str, cache_dir: Path) -> Optional[Path]:
    """Prepare a seccomp profile that allows io_uring; None when impossible.

    The derived profile is cached in the deployment's data directory and only
    rewritten when the runtime's default profile changes.  Failing to build
    it is not fatal for the container itself: the caller reports it and the
    upload service stays unavailable (same as before), never a fake success.
    """
    source = default_seccomp_profile(runtime)
    if source is None:
        return None
    target = Path(cache_dir) / "seccomp-io_uring.json"
    try:
        return derived_profile(source, target)
    except IoUringError:
        return None


def probe_upload_service(runtime: str, container: str) -> dict:
    """Report the upload service's real state from inside the container."""
    info = {"service": "trim_upload", "active": None, "log_tail": "",
            "socket": None, "io_uring_error": False}
    if not shutil.which(runtime):
        return info
    proc = _run([runtime, "exec", container, "systemctl", "is-active", "trim_upload"])
    if proc.returncode == 0:
        info["active"] = (proc.stdout or "").strip() == "active"
        info["log_tail"] = ""
    else:
        detail = (proc.stderr or proc.stdout or "").strip()
        if detail:
            info["log_tail"] = detail.splitlines()[-1][:200]
    sock = _run([runtime, "exec", container, "test",
                 "-S", "/run/trim_upload_srv.socket"])
    info["socket"] = sock.returncode == 0
    log = _run([runtime, "exec", container, "sh", "-c",
                "tail -n 20 /usr/trim/logs/uploadsrv.log 2>/dev/null"])
    tail = (log.stdout or "").strip()
    if tail:
        info["log_tail"] = tail.splitlines()[-1][:200]
        info["io_uring_error"] = any(
            "io_uring" in line.lower() and any(
                word in line.lower() for word in ("error", "fail", "denied", "not permitted")
            ) for line in tail.splitlines()
        )
    return info
