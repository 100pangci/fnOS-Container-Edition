# SPDX-License-Identifier: MPL-2.0
"""Local deployment configuration for fnOS-Container."""

from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional


DEFAULT_CONFIG_PATH = Path(
    os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")
) / "fnos-container" / "config.json"

DEFAULT_DATA_DIR = Path(
    os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")
) / "fnos-container"


@dataclass
class Config:
    version: int = 1
    image: str = "localhost/fnos-rootfs:latest"
    container_name: str = "fnos"
    hostname: str = "fnos"
    http_port: int = 5666
    https_port: int = 5667
    data_dir: str = str(DEFAULT_DATA_DIR)
    runtime: Optional[str] = None
    extra_ports: list = field(default_factory=list)
    persist_postgres: bool = True
    persist_trim_etc: bool = True
    persist_trim_var: bool = True
    persist_trim_logs: bool = True
    persist_docker: bool = False
    # Root-type fnOS apps install their binaries and data under
    # /usr/local/apps (the system partition).  Without this mount, apps
    # installed through the app center live only in the container layer and
    # disappear on --replace/rebuild.  Default on: it is a bind mount inside
    # data_dir and does not change SELinux or capabilities.
    persist_apps: bool = True
    selinux_relabel: bool = True
    ulimit_core_zero: bool = True
    media_mounts: list = field(default_factory=list)   # ["/host/path:/vol01", ...]

    # Opt-in, high-risk storage mode.  "none" keeps the default rootless model.
    # "loop" expects the operator to have already bound a dedicated image file
    # to loop_device on the host; this tool never runs losetup, mkfs or LVM.
    storage_mode: str = "none"          # "none" | "loop"
    loop_device: str = ""               # e.g. /dev/loop12
    loop_allow_sys_admin: bool = False  # explicit acknowledgement of SYS_ADMIN risk

    # Opt-in volume semantics shim.  bind-mounted volumes are ordinary Linux
    # directories, but fnOS' file manager still issues trimfs trash/purge
    # syscalls and writes ACL blobs without a mask.  When true, `start` loads
    # src/compat/volume_semantics.so into trim_main.service (one service
    # restart) so trash, restore and native ACL editing work on the standard
    # kernel.  Off by default; it does not change mounts or SELinux.
    volume_semantics: bool = False

    # Storage metadata simulation, on by default.  `start` publishes the host
    # HTTP port to an in-container instance of the detached JSON-RPC bridge
    # (fnos_bridge) instead of nginx, so bind-mounted /volN directories appear
    # as normal (not "removed") storage to the UI.  It rewrites metadata only:
    # no block devices, mounts, capabilities or SELinux changes.  Set false to
    # publish HTTP straight to nginx and disable the simulation service.
    storage_simulation: bool = True
    simulation_port: int = 5668          # in-container bridge listen port
    simulation_volume_mount: str = "/vol1"

    # Opt-in FUSE remote-mount support.  When true, the container receives
    # /dev/fuse and CAP_SYS_ADMIN so fnOS can mount SMB/WebDAV/FTP/SFTP/NFS
    # remotes through rclone.  It does not mount anything automatically; the
    # operator configures remotes in the fnOS UI.  Verified read/write with a
    # WebDAV remote in a rootless Podman container.
    fuse_remote_mount: bool = False

    @property
    def data_path(self) -> Path:
        return Path(self.data_dir).expanduser()

    def volume_specs(self) -> list:
        """Return (host, container, relabel) triples to mount."""
        volumes = []
        if self.persist_postgres:
            volumes.append((str(self.data_path / "postgresql"), "/var/lib/postgresql", True))
        if self.persist_trim_etc:
            volumes.append((str(self.data_path / "trim-etc"), "/usr/trim/etc", True))
        if self.persist_trim_var:
            volumes.append((str(self.data_path / "trim-var"), "/usr/trim/var", True))
        if self.persist_trim_logs:
            volumes.append((str(self.data_path / "trim-logs"), "/usr/trim/logs", True))
        if self.persist_docker:
            volumes.append((str(self.data_path / "docker"), "/var/lib/docker", True))
        if self.persist_apps:
            volumes.append((str(self.data_path / "apps"), "/usr/local/apps", True))
        for spec in self.media_mounts:
            if ":" not in spec:
                raise ValueError(f"invalid media_mounts entry: {spec!r} (expected host:container)")
            host, container = spec.rsplit(":", 1)
            volumes.append((str(Path(host).expanduser()), container, True))
        return volumes

    def storage_devices(self) -> tuple:
        """Return (devices, capabilities) for the opt-in loop storage mode.

        This never creates or formats a device.  It only validates that the
        operator supplied a loop device and explicitly acknowledged the
        SYS_ADMIN risk.  Any other block device is rejected.
        """
        if self.storage_mode == "none":
            return [], []
        if self.storage_mode != "loop":
            raise ValueError(
                f"unknown storage_mode: {self.storage_mode!r} (expected 'none' or 'loop')"
            )
        if not re.fullmatch(r"/dev/loop[0-9]+", self.loop_device):
            raise ValueError(
                "storage_mode=loop requires loop_device=/dev/loopN; "
                "host disks and other block devices are rejected"
            )
        if not self.loop_allow_sys_admin:
            raise ValueError(
                "storage_mode=loop requires loop_allow_sys_admin=true; "
                "this grants CAP_SYS_ADMIN and is high-risk"
            )
        return [self.loop_device], ["SYS_ADMIN"]

    def remote_mount_devices(self) -> tuple:
        """Return (devices, capabilities) for opt-in FUSE remote mounts.

        This only exposes /dev/fuse and CAP_SYS_ADMIN.  It does not create,
        mount or configure any remote storage.  FUSE mounts are user-space and
        do not touch host block devices, but CAP_SYS_ADMIN is still a
        high-risk capability and must be explicitly enabled.
        """
        if not isinstance(self.fuse_remote_mount, bool):
            raise ValueError("fuse_remote_mount must be true or false")
        if not self.fuse_remote_mount:
            return [], []
        return ["/dev/fuse"], ["SYS_ADMIN"]


def load(path: Optional[Path] = None) -> Config:
    path = Path(path) if path else DEFAULT_CONFIG_PATH
    if not path.exists():
        raise FileNotFoundError(
            f"config not found: {path}\nRun `fnos-container init` first."
        )
    data = json.loads(path.read_text(encoding="utf-8"))
    known = {f.name for f in Config.__dataclass_fields__.values()}  # type: ignore[attr-defined]
    unknown = set(data) - known
    if unknown:
        raise ValueError(f"unknown config keys: {', '.join(sorted(unknown))}")
    return Config(**data)


def save(cfg: Config, path: Optional[Path] = None) -> Path:
    path = Path(path) if path else DEFAULT_CONFIG_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asdict(cfg), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def init(path: Optional[Path] = None, force: bool = False) -> tuple:
    path = Path(path) if path else DEFAULT_CONFIG_PATH
    if path.exists() and not force:
        cfg = load(path)
        created = False
    else:
        cfg = Config()
        save(cfg, path)
        created = True
    cfg.data_path.mkdir(parents=True, exist_ok=True)
    for sub in ("postgresql", "trim-etc", "trim-var", "trim-logs", "docker", "apps"):
        (cfg.data_path / sub).mkdir(parents=True, exist_ok=True)
    return cfg, path, created
