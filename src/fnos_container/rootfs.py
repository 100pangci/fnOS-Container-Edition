# SPDX-License-Identifier: MPL-2.0
"""fnOS RootFS inspection and OCI import helpers."""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Optional

from .iso import ExtentReader, IsoEntry


ELF_MACHINES = {
    0x03: "i386",
    0x3E: "x86_64",
    0x28: "arm",
    0xB7: "aarch64",
    0x08: "mips",
    0x15: "ppc64",
    0x16: "s390x",
    0x102: "riscv64",
}

# Services that must not run inside a container in the first compatibility
# stage.  Each entry is a systemd wants/requires symlink removed from the
# image with a documented reason.
DISABLED_SERVICE_LINKS = {
    # Host block-device mutation: fdisk + resize2fs/btrfs.
    "etc/systemd/system/basic.target.wants/resize-rootfs.service":
        "modifies host partition table and filesystem",
    # Bare-metal hardware control.
    "etc/systemd/system/sysinit.target.wants/set_gpio-init.service":
        "GPIO hardware initialization",
    "etc/systemd/system/sysinit.target.wants/pwm-fancontrol.service":
        "fan PWM hardware control",
    "etc/systemd/system/network-pre.target.wants/system_setmac.service":
        "changes host NIC MAC address",
    "etc/systemd/system/multi-user.target.wants/led-set.service":
        "chassis LED control",
    "etc/systemd/system/multi-user.target.wants/maligpu-fw-symlink.service":
        "Mali GPU firmware link",
    "etc/systemd/system/multi-user.target.wants/pwm-fancontrol.service":
        "fan PWM hardware control",
    # Kernel/device dependencies unavailable in a shared-kernel container.
    "etc/systemd/system/multi-user.target.wants/dpdk.service":
        "DPDK requires hugepages and physical NICs",
    "etc/systemd/system/multi-user.target.wants/openvswitch-switch.service":
        "OVS kernel datapath not available",
    "etc/systemd/system/multi-user.target.wants/containerd.service":
        "nested container runtime disabled in stage 1",
    "etc/systemd/system/multi-user.target.wants/docker.service":
        "nested Docker disabled in stage 1",
    "etc/systemd/system/multi-user.target.wants/dockermgr.service":
        "depends on nested Docker",
    "etc/systemd/system/multi-user.target.wants/dsmgr.service":
        "depends on nested Docker",
    "etc/systemd/system/multi-user.target.wants/libvirtd.service":
        "KVM hypervisor not available in container",
    "etc/systemd/system/multi-user.target.wants/libvirt-guests.service":
        "KVM hypervisor not available in container",
    "etc/systemd/system/multi-user.target.wants/nfs-server.service":
        "kernel nfsd/lockd modules absent on host kernel",
    "etc/systemd/system/multi-user.target.wants/upower.service":
        "host power management",
    "etc/systemd/system/multi-user.target.wants/console-setup.service":
        "no virtual console in container",
    # Empty upstream unit referenced by multi-user.target.wants.
    "etc/systemd/system/multi-user.target.wants/account-service.service":
        "empty unit file shipped by upstream",
    # These crash-loop without trimafs in stage 1.
    "etc/systemd/system/multi-user.target.wants/trim_file_monitor.service":
        "SIGABRT loop without trimafs mount",
    "etc/systemd/system/multi-user.target.wants/auto_thumbnailer.service":
        "requires storage pool watch (trimafs)",
    "etc/systemd/system/multi-user.target.wants/trim_trashbind.service":
        "requires /fs and volume views",
}

EXTRA_DIRS = {
    "proc": 0o555,
    "sys": 0o555,
    "dev": 0o755,
    "dev/pts": 0o755,
    "dev/shm": 0o1777,
    "run": 0o755,
    "tmp": 0o1777,
    "var/log": 0o755,
    "var/tmp": 0o1777,
}

MASKED_UNITS = {
    # Masked by symlink to /dev/null so D-Bus activation cannot start them.
    "etc/systemd/system/upower.service": "/dev/null",
}

# Hardware enumeration tools probe host devices and trigger SELinux denials
# inside a shared-kernel container.  They are not required by the web UI.
HARDENED_MODES = {
    "usr/bin/lshw": (0o000, "host hardware probe triggers SELinux denials"),
    "usr/sbin/dmidecode": (0o000, "requires /dev/mem, unavailable in container"),
}

FSTAB_CONTENT = """\
# fnOS-Container: the host owns block devices and partition tables.
# The upstream image mounts the proprietary `trimafs` aggregate filesystem
# on /fs, which requires fnOS' own kernel module.  Containers share the host
# kernel, so that mount is intentionally disabled. This does not provide
# a replacement for /fs aggregation or native /vol* storage semantics.
"""


def _norm(name: str) -> str:
    name = name.lstrip("/")
    while name.startswith("./"):
        name = name[2:]
    return name.rstrip("/")


@dataclass
class RootfsInfo:
    os_release: dict = field(default_factory=dict)
    architecture: Optional[str] = None
    systemd_version: Optional[str] = None
    trim_version: Optional[str] = None
    entry_count: int = 0
    unpacked_size: int = 0
    top_level: list = field(default_factory=list)
    fstab_has_trimafs: bool = False
    kernel_release: Optional[str] = None


def _elf_arch(data: bytes) -> Optional[str]:
    if len(data) < 20 or data[:4] != b"\x7fELF":
        return None
    return ELF_MACHINES.get(int.from_bytes(data[18:20], "little"))


def inspect_tar(reader: BinaryIO, limit_entries: Optional[int] = None) -> RootfsInfo:
    """Stream a (possibly compressed) rootfs tar and collect facts."""
    info = RootfsInfo()
    top = set()
    with tarfile.open(fileobj=reader, mode="r|gz") as tf:
        for member in tf:
            info.entry_count += 1
            if member.isfile():
                info.unpacked_size += member.size
            name = _norm(member.name)
            if name:
                top.add(name.split("/")[0])
            if name in ("etc/os-release", "usr/lib/os-release") and member.isfile():
                data = tf.extractfile(member).read(16384)
                for line in data.decode("utf-8", "replace").splitlines():
                    if "=" in line:
                        k, v = line.split("=", 1)
                        info.os_release[k] = v.strip().strip('"')
            elif name == "etc/systemd/systemd" or name == "usr/lib/systemd/systemd":
                if member.isfile() and not info.architecture:
                    data = tf.extractfile(member).read(64)
                    info.architecture = _elf_arch(data)
            elif name == "usr/trim/etc/version" and member.isfile():
                info.trim_version = tf.extractfile(member).read(64).decode("ascii", "replace").strip()
            elif name == "etc/fstab" and member.isfile():
                text = tf.extractfile(member).read(65536).decode("utf-8", "replace")
                info.fstab_has_trimafs = any(
                    line.split()[:2] == ["trimafs", "/fs"] for line in text.splitlines()
                )
            elif name.startswith("boot/vmlinuz-"):
                info.kernel_release = name[len("boot/vmlinuz-"):]
            if limit_entries and info.entry_count >= limit_entries:
                break
    info.top_level = sorted(top)
    return info


class _HashingReader(io.RawIOBase):
    def __init__(self, inner, hasher):
        self.inner = inner
        self.hasher = hasher

    def readable(self):
        return True

    def readinto(self, buf):
        n = self.inner.readinto(buf)
        if n:
            self.hasher.update(memoryview(buf)[:n])
        return n


def payload_sha256(reader: BinaryIO) -> str:
    h = hashlib.sha256()
    while True:
        chunk = reader.read(8 * 1024 * 1024)
        if not chunk:
            break
        h.update(chunk)
    return h.hexdigest()


@dataclass
class BuildOptions:
    tag: str = "localhost/fnos-rootfs:latest"
    runtime: str = "podman"
    workdir: Path = Path(".work")
    compression_level: int = 1
    stage1_disable_nested_docker: bool = True
    extra_labels: dict = field(default_factory=dict)
    dry_run: bool = False


def _add_bytes(tf: tarfile.TarFile, name: str, data: bytes, mode: int = 0o644):
    ti = tarfile.TarInfo(name)
    ti.size = len(data)
    ti.mode = mode
    ti.uid = 0
    ti.gid = 0
    ti.uname = "root"
    ti.gname = "root"
    ti.mtime = int(time.time())
    tf.addfile(ti, io.BytesIO(data))


def _add_dir(tf: tarfile.TarFile, name: str, mode: int):
    ti = tarfile.TarInfo(name)
    ti.type = tarfile.DIRTYPE
    ti.mode = mode
    ti.uid = 0
    ti.gid = 0
    ti.uname = "root"
    ti.gname = "root"
    ti.mtime = int(time.time())
    tf.addfile(ti)


def _add_symlink(tf: tarfile.TarFile, name: str, target: str):
    ti = tarfile.TarInfo(name)
    ti.type = tarfile.SYMTYPE
    ti.linkname = target
    ti.mode = 0o777
    ti.uid = 0
    ti.gid = 0
    ti.uname = "root"
    ti.gname = "root"
    ti.mtime = int(time.time())
    tf.addfile(ti)


def _write_patched_tar(src: BinaryIO, out: BinaryIO, options: BuildOptions) -> dict:
    """Repack the rootfs, injecting the stage-1 compatibility layer."""
    removed = []
    replaced = []
    hardened = []
    added_dirs = []
    with tarfile.open(fileobj=src, mode="r|gz") as tf_in:
        with tarfile.open(fileobj=out, mode="w|gz",
                          compresslevel=options.compression_level,
                          format=tarfile.PAX_FORMAT) as tf_out:
            for member in tf_in:
                name = _norm(member.name)
                if name in DISABLED_SERVICE_LINKS:
                    removed.append({"path": name, "reason": DISABLED_SERVICE_LINKS[name]})
                    continue
                if name == "etc/fstab":
                    _add_bytes(tf_out, "./etc/fstab", FSTAB_CONTENT.encode(), 0o644)
                    replaced.append("etc/fstab")
                    continue
                if name in HARDENED_MODES:
                    mode, reason = HARDENED_MODES[name]
                    member.mode = mode
                    hardened.append({"path": name, "mode": f"{mode:04o}",
                                     "reason": reason})
                if member.isfile():
                    fobj = tf_in.extractfile(member)
                    tf_out.addfile(member, fobj)
                else:
                    tf_out.addfile(member)
            for path, mode in EXTRA_DIRS.items():
                _add_dir(tf_out, f"./{path}", mode)
                added_dirs.append(path)
            for path, target in MASKED_UNITS.items():
                _add_symlink(tf_out, f"./{path}", target)
            marker = {
                "generator": "fnos-container",
                "patches": {
                    "fstab": "trimafs /fs disabled; host owns block devices",
                    "removed_service_links": removed,
                    "hardened_files": hardened,
                    "extra_dirs": added_dirs,
                    "masked_units": sorted(MASKED_UNITS),
                },
            }
            _add_bytes(
                tf_out,
                "./etc/fnos-container/compat.json",
                (json.dumps(marker, ensure_ascii=False, indent=2) + "\n").encode(),
                0o644,
            )
    return {
        "removed_service_links": removed,
        "replaced": replaced,
        "hardened_files": hardened,
        "added_dirs": added_dirs,
        "masked_units": sorted(MASKED_UNITS),
    }


def import_image(reader: BinaryIO, options: BuildOptions) -> dict:
    changes = [
        'ENTRYPOINT ["/sbin/init"]',
        "CMD []",
        "STOPSIGNAL SIGRTMIN+3",
        "ENV container=podman",
        "EXPOSE 5666",
        "EXPOSE 5667",
        "EXPOSE 80",
        "EXPOSE 443",
    ]
    for k, v in options.extra_labels.items():
        changes.append(f'LABEL {k}="{v}"')

    cmd = [options.runtime, "import"]
    for change in changes:
        cmd += ["--change", change]
    cmd += ["-", options.tag]

    if options.dry_run:
        # Consume the stream so the caller still gets a complete result.
        while reader.read(8 * 1024 * 1024):
            pass
        return {"tag": options.tag, "patches": {"dry_run": True}}

    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    assert proc.stdin is not None
    try:
        report = _write_patched_tar(reader, proc.stdin, options)
        proc.stdin.close()
        rc = proc.wait()
    except BrokenPipeError as exc:  # pragma: no cover - runtime failure path
        proc.kill()
        raise RuntimeError("container runtime closed the import pipe") from exc
    if rc != 0:
        raise RuntimeError(f"{options.runtime} import failed with exit code {rc}")
    return {"tag": options.tag, "patches": report}


def build_manifest(iso_path: Path, iso_sha256: str, payload_sha256_hex: str,
                   iso_info: dict, rootfs_info: RootfsInfo,
                   patch_report: dict, image_meta: dict) -> dict:
    return {
        "schema": 1,
        "built_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "source_image": {
            "path": str(iso_path),
            "sha256": iso_sha256,
            "volume_id": iso_info.get("volume_id"),
        },
        "payload": {
            "path": iso_info.get("payload_path", "trimfs.tgz"),
            "sha256": payload_sha256_hex,
            "compressed_size": iso_info.get("payload_size"),
            "declared_unpacked_size": iso_info.get("trimfs_size"),
        },
        "fnos": {
            "version": rootfs_info.trim_version or iso_info.get("trimfs_version"),
            "base_os": rootfs_info.os_release.get("PRETTY_NAME"),
            "architecture": rootfs_info.architecture,
            "systemd": rootfs_info.systemd_version,
            "kernel_release": rootfs_info.kernel_release,
            "entries": rootfs_info.entry_count,
            "unpacked_bytes": rootfs_info.unpacked_size,
            "fstab_trimafs": rootfs_info.fstab_has_trimafs,
        },
        "image": image_meta,
        "patches": patch_report,
    }
