# SPDX-License-Identifier: MPL-2.0
"""Local deployment configuration for fnOS-Container."""

from __future__ import annotations

import json
import os
import re
import uuid as uuidlib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional


DEFAULT_CONFIG_PATH = Path(
    os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")
) / "fnos-container" / "config.json"

DEFAULT_DATA_DIR = Path(
    os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")
) / "fnos-container"

VOLUME_MOUNT_RE = re.compile(r"^/vol([1-9][0-9]*)$")
RELABLE_OPTIONS = {"private": "Z", "shared": "z", "none": ""}
VOLUME_DISK_TYPES = {"auto", "ssd", "hdd"}
RESERVED_HOST_ROOTS = {
    "/", "/bin", "/boot", "/dev", "/etc", "/lib", "/lib32", "/lib64",
    "/proc", "/run", "/sbin", "/sys", "/usr", "/var",
}
# Container paths owned by the deployment; a user volume must not shadow them.
RESERVED_CONTAINER_PATHS = {
    "/var/lib/postgresql",
    "/usr/trim/etc",
    "/usr/trim/var",
    "/usr/trim/logs",
    "/var/lib/docker",
    "/usr/local/apps",
}


def stable_volume_uuid(mount: str) -> str:
    """Return a stable metadata UUID for a container mount point.

    The value is deliberately derived from the mount point only, so moving the
    host directory does not change the volume identity, and it contains no host
    path or machine identifier.
    """
    return str(uuidlib.uuid5(uuidlib.NAMESPACE_URL, f"fnos-container:volume:{mount}"))


@dataclass(frozen=True)
class Volume:
    """A host directory exposed as a fnOS-style volume.

    ``relabel`` controls SELinux relabelling of the *host* directory:

    * ``private`` -> ``:Z`` (recursively private to this container)
    * ``shared``  -> ``:z`` (shared with other containers)
    * ``none``    -> no relabel (operator manages the label)

    ``none`` is the default for new volumes: recursively changing host labels
    requires explicit consent.  Legacy ``media_mounts`` keep the old private
    behaviour unless ``media_relabel`` is changed.
    """

    host_path: str
    mount: str
    volume_id: int
    name: str
    uuid: str
    read_only: bool = False
    relabel: str = "none"
    disk_type: str = "auto"

    def mount_options(self) -> str:
        options = []
        label = RELABLE_OPTIONS[self.relabel]
        if label:
            options.append(label)
        if self.read_only:
            options.append("ro")
        return ",".join(options)

    def bridge_dict(self) -> dict:
        """Metadata handed to the in-container bridge (never the host path)."""
        return {
            "name": self.name,
            "mount": self.mount,
            "id": self.volume_id,
            "uuid": self.uuid,
            "readOnly": self.read_only,
            "diskType": self.disk_type,
        }


@dataclass
class Config:
    version: int = 1
    image: str = "localhost/fnos-rootfs:latest"
    container_name: str = "fnos"
    hostname: str = "fnos"
    http_port: int = 5666
    https_port: int = 5667
    web_local_only: bool = False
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
    # SELinux relabel policy for the deployment-owned data directories.
    # They are private to this container by default (`:Z`).
    persist_relabel: str = "private"
    ulimit_core_zero: bool = True

    # Directory volumes (preferred).  Each entry is an object:
    #   {"host_path": "/srv/vol1", "mount": "/vol1",
    #    "name": "vol1", "uuid": "...", "read_only": false,
    #    "relabel": "private"|"shared"|"none", "disk_type": "auto"|"ssd"|"hdd"}
    # The host directory must be supplied explicitly by the operator.  The
    # tool never discovers or takes over host block devices.
    volumes: list = field(default_factory=list)

    # Legacy generic bind mounts ("/host/path:/vol01", ...).  Entries whose
    # container path is /volN also become directory volumes, using
    # media_relabel (default private, matching the historical `:Z` behaviour).
    media_mounts: list = field(default_factory=list)
    media_relabel: str = "private"

    # Opt-in, high-risk storage mode.  "none" keeps the default rootless model.
    # "loop" expects the operator to have already bound a dedicated image file
    # to loop_device on the host; this tool never runs losetup, mkfs or LVM.
    storage_mode: str = "none"          # "none" | "loop"
    loop_device: str = ""               # e.g. /dev/loop12
    loop_allow_sys_admin: bool = False  # explicit acknowledgement of SYS_ADMIN risk

    # Opt-in volume/permission semantics shims.  bind-mounted volumes are
    # ordinary Linux directories, but fnOS' file manager still issues trimfs
    # trash/purge syscalls, writes ACL blobs without a mask, and asks the
    # kernel for permission decisions through the trimfs magic faccessat.
    # When true, `start` loads src/compat/volume_semantics.so into
    # trim_main.service and src/compat/perm_access.so into trim_main.service
    # and trim_upload.service (brief service restarts).  The permission shim
    # performs a real POSIX/ACL decision for the subject named by the caller;
    # it never fabricates success.  Off by default; it does not change mounts
    # or SELinux.
    volume_semantics: bool = False
    auto_volume_access: bool = False

    # Opt-out io_uring support for native services (uploadsrv).  `start`
    # derives a seccomp profile from the runtime's own default profile that
    # additionally allows io_uring_setup/enter/register.  It changes nothing
    # on the host and keeps SELinux enforcing.  Fedora's policy still denies
    # anon_inode access until the administrator installs the bundled
    # selinux/fnos_io_uring.te module; doctor reports that state.
    io_uring: bool = True

    # Storage metadata simulation, on by default.  `start` publishes the host
    # HTTP port to an in-container instance of the detached JSON-RPC bridge
    # (fnos_bridge) instead of nginx, so bind-mounted /volN directories appear
    # as normal (not "removed") storage to the UI.  It rewrites metadata only:
    # no block devices, mounts, capabilities or SELinux changes.  Set false to
    # publish HTTP straight to nginx and disable the simulation service.
    storage_simulation: bool = True
    simulation_port: int = 5668          # in-container bridge listen port
    # Deprecated single-volume hint retained for old configurations.  Managed
    # deployments derive the volume list from ``volumes``/``media_mounts``.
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

    # ------------------------------------------------------------------
    # Validation helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _relabel(value, *, field_name: str) -> str:
        if not isinstance(value, str) or value not in RELABLE_OPTIONS:
            raise ValueError(
                f"{field_name} must be one of {sorted(RELABLE_OPTIONS)}; got {value!r}"
            )
        return value

    @staticmethod
    def _clean_name(value: str, *, fallback: str) -> str:
        if value is None:
            return fallback
        if not isinstance(value, str) or not value or len(value) > 64:
            raise ValueError(f"invalid volume name: {value!r}")
        if any(ch in value for ch in "/\\:\x00\n\r\t"):
            raise ValueError(f"invalid volume name: {value!r}")
        return value

    def _parse_volume_item(self, item) -> Volume:
        if isinstance(item, str):
            item = {"host_path": item, "mount": None}
        if not isinstance(item, dict):
            raise ValueError(f"volumes entries must be objects or host:mount strings; got {item!r}")
        allowed = {
            "host_path", "mount", "name", "uuid", "read_only",
            "relabel", "disk_type",
        }
        unknown = set(item) - allowed
        if unknown:
            raise ValueError(f"unknown volume keys: {', '.join(sorted(unknown))}")
        host_raw = item.get("host_path")
        if not isinstance(host_raw, str) or not host_raw.strip():
            raise ValueError("volume host_path is required and must be a non-empty string")
        if any(ch in host_raw for ch in ("\x00", "\n", "\r", ":")):
            raise ValueError(f"invalid characters in host_path: {host_raw!r}")
        host = Path(host_raw).expanduser()
        if not host.is_absolute():
            raise ValueError(f"volume host_path must be absolute: {host_raw!r}")
        host_text = str(host)
        if host_text in RESERVED_HOST_ROOTS:
            raise ValueError(f"refusing to use reserved host path as a volume: {host_text}")
        if self.data_path == host or self.data_path.is_relative_to(host):
            raise ValueError(
                f"volume host_path must not contain the deployment data directory: {host_text}"
            )

        mount = item.get("mount")
        if not isinstance(mount, str):
            raise ValueError(f"volume {host_text!r} requires an explicit /volN mount")
        match = VOLUME_MOUNT_RE.fullmatch(mount)
        if match is None:
            raise ValueError(f"volume mount must be /volN with N >= 1; got {mount!r}")
        if mount in RESERVED_CONTAINER_PATHS:
            raise ValueError(f"volume mount collides with a reserved path: {mount}")
        volume_id = int(match.group(1))

        name = self._clean_name(item.get("name"), fallback=f"vol{volume_id}")

        uuid_value = item.get("uuid")
        if uuid_value is None:
            uuid_text = stable_volume_uuid(mount)
        else:
            if not isinstance(uuid_value, str):
                raise ValueError(f"volume uuid must be a string: {uuid_value!r}")
            try:
                uuid_text = str(uuidlib.UUID(uuid_value))
            except (ValueError, AttributeError) as exc:
                raise ValueError(f"invalid volume uuid: {uuid_value!r}") from exc

        read_only = item.get("read_only", False)
        if not isinstance(read_only, bool):
            raise ValueError("volume read_only must be true or false")
        relabel = self._relabel(item.get("relabel", "none"), field_name="volume relabel")
        disk_type = item.get("disk_type", "auto")
        if disk_type not in VOLUME_DISK_TYPES:
            raise ValueError(
                f"volume disk_type must be one of {sorted(VOLUME_DISK_TYPES)}; got {disk_type!r}"
            )
        return Volume(
            host_path=host_text,
            mount=mount,
            volume_id=volume_id,
            name=name,
            uuid=uuid_text,
            read_only=read_only,
            relabel=relabel,
            disk_type=disk_type,
        )

    def _parse_legacy_media(self, spec: str) -> tuple:
        if not isinstance(spec, str) or ":" not in spec:
            raise ValueError(f"invalid media_mounts entry: {spec!r} (expected host:container)")
        host_raw, container = spec.rsplit(":", 1)
        if not host_raw or not container.startswith("/"):
            raise ValueError(f"invalid media_mounts entry: {spec!r} (expected host:container)")
        if any(ch in host_raw for ch in ("\x00", "\n", "\r", ":")):
            raise ValueError(f"invalid characters in media_mounts host path: {host_raw!r}")
        host = Path(host_raw).expanduser()
        if not host.is_absolute():
            raise ValueError(f"media_mounts host path must be absolute: {host_raw!r}")
        if ".." in Path(container).parts or container == "/":
            raise ValueError(f"invalid media_mounts container path: {container!r}")
        if container in RESERVED_CONTAINER_PATHS:
            raise ValueError(f"media_mounts would shadow a reserved path: {container}")
        return str(host), container

    def volume_mounts(self) -> list:
        """Return validated directory volumes, including legacy /volN mounts."""
        result = []
        seen_mounts = {}
        seen_hosts = {}
        nested = []

        def add(volume: Volume) -> None:
            if volume.mount in seen_mounts:
                raise ValueError(f"duplicate volume mount: {volume.mount}")
            host_key = os.path.realpath(volume.host_path)
            if host_key in seen_hosts:
                raise ValueError(
                    f"host directory {volume.host_path!r} is already used by "
                    f"{seen_hosts[host_key]}"
                )
            for other in seen_mounts:
                if volume.mount.startswith(other + "/") or other.startswith(volume.mount + "/"):
                    nested.append((other, volume.mount))
            seen_mounts[volume.mount] = volume
            seen_hosts[host_key] = volume.mount
            result.append(volume)

        for item in self.volumes:
            add(self._parse_volume_item(item))

        for spec in self.media_mounts:
            host, container = self._parse_legacy_media(spec)
            match = VOLUME_MOUNT_RE.fullmatch(container)
            if match is None:
                continue
            if container in seen_mounts:
                # Explicit `volumes` wins; do not silently mount twice.
                raise ValueError(
                    f"media_mounts and volumes both define {container}; "
                    "remove the legacy entry"
                )
            add(Volume(
                host_path=host,
                mount=container,
                volume_id=int(match.group(1)),
                name=f"vol{match.group(1)}",
                uuid=stable_volume_uuid(container),
                read_only=False,
                relabel=self.media_relabel,
                disk_type="auto",
            ))
        if nested:
            pairs = ", ".join(f"{a} vs {b}" for a, b in nested)
            raise ValueError(f"nested volume mount points are not allowed: {pairs}")
        return result

    def bridge_volumes(self) -> list:
        return [volume.bridge_dict() for volume in self.volume_mounts()]

    # ------------------------------------------------------------------
    # Mount specs
    # ------------------------------------------------------------------

    def _persist_specs(self) -> list:
        relabel = self._relabel(self.persist_relabel, field_name="persist_relabel")
        option = RELABLE_OPTIONS[relabel]
        entries = [
            (self.persist_postgres, "postgresql", "/var/lib/postgresql"),
            (self.persist_trim_etc, "trim-etc", "/usr/trim/etc"),
            (self.persist_trim_var, "trim-var", "/usr/trim/var"),
            (self.persist_trim_logs, "trim-logs", "/usr/trim/logs"),
            (self.persist_docker, "docker", "/var/lib/docker"),
            (self.persist_apps, "apps", "/usr/local/apps"),
        ]
        specs = []
        for enabled, sub, target in entries:
            if enabled:
                specs.append((str(self.data_path / sub), target, option))
        return specs

    def volume_specs(self) -> list:
        """Return ``(host, container, mount_options)`` triples.

        ``mount_options`` is a comma-separated Podman/Docker volume option
        string (for example ``"Z,ro"``), not a boolean.  An empty string means
        no relabel and read-write.
        """
        specs = self._persist_specs()
        volumes = self.volume_mounts()
        volume_mounts = {volume.mount for volume in volumes}
        for volume in volumes:
            specs.append((volume.host_path, volume.mount, volume.mount_options()))
        media_option = RELABLE_OPTIONS[self._relabel(
            self.media_relabel, field_name="media_relabel")]
        for spec in self.media_mounts:
            host, container = self._parse_legacy_media(spec)
            if container in volume_mounts:
                continue
            specs.append((host, container, media_option))
        return specs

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

    def validate(self) -> None:
        """Validate every option that affects deployment construction."""
        if not isinstance(self.container_name, str) or not re.fullmatch(
            '[A-Za-z0-9][A-Za-z0-9_.-]*', self.container_name
        ):
            raise ValueError(f"invalid container_name: {self.container_name!r}")
        for name, port in (("http_port", self.http_port), ("https_port", self.https_port)):
            if not isinstance(port, int) or not 1 <= port <= 65535:
                raise ValueError(f"{name} must be an integer in 1..65535")
        if not isinstance(self.auto_volume_access, bool):
            raise ValueError("auto_volume_access must be a boolean")
        if self.auto_volume_access and not (
            self.volume_semantics and self.storage_simulation and self.persist_trim_etc
            and any(not vol.read_only for vol in self.volume_mounts())
        ):
            raise ValueError("auto_volume_access requires a writable volume, volume_semantics, "
                             "storage_simulation and persist_trim_etc")
        if not isinstance(self.web_local_only, bool):
            raise ValueError("web_local_only must be a boolean")
        if self.http_port == self.https_port:
            raise ValueError("http_port and https_port must differ")
        self._relabel(self.persist_relabel, field_name="persist_relabel")
        self._relabel(self.media_relabel, field_name="media_relabel")
        self.volume_mounts()
        self.storage_devices()
        self.remote_mount_devices()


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
    entries = (
        (cfg.persist_postgres, "postgresql"),
        (cfg.persist_trim_etc, "trim-etc"),
        (cfg.persist_trim_var, "trim-var"),
        (cfg.persist_trim_logs, "trim-logs"),
        (cfg.persist_docker, "docker"),
        (cfg.persist_apps, "apps"),
    )
    for enabled, sub in entries:
        if enabled:
            (cfg.data_path / sub).mkdir(parents=True, exist_ok=True)
    return cfg, path, created
