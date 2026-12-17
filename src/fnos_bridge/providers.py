# SPDX-License-Identifier: MPL-2.0
"""Extensible simulation providers for the fnOS compatibility bridge.

A provider is a small, independent policy module.  It can either answer a
JSON-RPC method with synthetic data (read-only methods only) or rewrite the
real response from fnOS.  New areas of system simulation can be added by
writing a provider and registering it, without touching the proxy or protocol
code.

Storage metadata is derived from the real bind-mounted directory: capacity
comes from ``statvfs``, the filesystem type and read-only flag from
``/proc/self/mountinfo``, and the disk type from sysfs when available.  The
bridge never invents a fixed 8 GiB volume and never reports a missing mount as
healthy.
"""

from __future__ import annotations

import os
import re
import shutil
import stat as statlib
import uuid as uuidlib
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Tuple


VOLUME_MOUNT_RE = re.compile(r"^/vol([1-9][0-9]*)$")


def _ok(request: Dict, method: str, **fields) -> Dict:
    result = {
        "result": "succ",
        "reqid": request.get("reqid", ""),
        "rev": "0.1",
        "req": method,
    }
    result.update(fields)
    return result


def _data_response(request: Dict, method: str, data: Dict, **fields) -> Dict:
    return _ok(request, method, data=data, **fields)


def _unescape_mountinfo(value: str) -> str:
    """Decode the octal escapes used by /proc/self/mountinfo."""

    def repl(match: re.Match) -> str:
        return chr(int(match.group(1), 8))

    return re.sub(r"\\([0-7]{3})", repl, value)


def mount_metadata(mount: str) -> Dict[str, object]:
    """Return mount options, filesystem type and device for ``mount``.

    Bind mounts of a directory appear in mountinfo with their own mount point
    and the underlying filesystem's major:minor.  That is enough to derive
    read-only state, filesystem type and (when sysfs is readable) rotational
    media without opening a block device.
    """
    try:
        with open("/proc/self/mountinfo", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                fields = line.rstrip("\n").split(" ")
                if len(fields) < 10:
                    continue
                if _unescape_mountinfo(fields[4]) != mount:
                    continue
                try:
                    separator = fields.index("-", 6)
                except ValueError:
                    continue
                if separator + 3 >= len(fields):
                    continue
                return {
                    "major_minor": fields[2],
                    "options": fields[5].split(","),
                    "fstype": fields[separator + 1],
                    "source": _unescape_mountinfo(fields[separator + 2]),
                    "super_options": fields[separator + 3].split(","),
                }
    except OSError:
        pass
    return {}


def _disk_type(mount: str, metadata: Dict[str, object]) -> str:
    major_minor = metadata.get("major_minor")
    if isinstance(major_minor, str) and ":" in major_minor:
        candidates = (
            f"/sys/dev/block/{major_minor}/queue/rotational",
            # Partitions expose queue/ through their parent device.
            f"/sys/dev/block/{major_minor}/../queue/rotational",
        )
        for rotational in candidates:
            try:
                with open(rotational, encoding="ascii") as fh:
                    return "hdd" if fh.read().strip() == "1" else "ssd"
            except OSError:
                continue
    fstype = metadata.get("fstype")
    if fstype in ("overlay", "tmpfs", "ramfs"):
        return "unknown"
    return "unknown"


def volume_stats(mount: str) -> Dict[str, object]:
    """Collect real capacity and mount state for one directory volume."""
    metadata = mount_metadata(mount)
    try:
        stats = os.statvfs(mount)
    except OSError as exc:
        return {
            "ready": False,
            "error": exc.strerror or "mount unavailable",
            "total": 0,
            "free": 0,
            "used": 0,
            "read_only": "ro" in (metadata.get("options") or []),
            "fstype": str(metadata.get("fstype") or ""),
            "disk_type": _disk_type(mount, metadata),
            "fsid": None,
            "major_minor": metadata.get("major_minor"),
        }
    frsize = stats.f_frsize or stats.f_bsize or 1
    total = int(frsize * stats.f_blocks)
    free = int(frsize * stats.f_bavail)
    used = int(frsize * (stats.f_blocks - stats.f_bfree))
    free = max(0, min(free, total))
    used = max(0, min(used, total))
    return {
        "ready": True,
        "error": "",
        "total": total,
        "free": free,
        "used": used,
        "read_only": "ro" in (metadata.get("options") or []),
        "fstype": str(metadata.get("fstype") or ""),
        "disk_type": _disk_type(mount, metadata),
        "fsid": getattr(stats, "f_fsid", None),
        "major_minor": metadata.get("major_minor"),
    }


@dataclass(frozen=True)
class VolumeView:
    name: str
    mount: str
    volume_id: int
    uuid: str
    read_only: bool = False
    disk_type: str = "auto"

    @classmethod
    def from_dict(cls, value) -> "VolumeView":
        if isinstance(value, cls):
            return value
        if not isinstance(value, dict):
            raise ValueError(f"invalid volume entry: {value!r}")
        mount = value.get("mount")
        match = VOLUME_MOUNT_RE.fullmatch(mount or "")
        if match is None:
            raise ValueError(f"invalid volume mount: {mount!r}")
        volume_id = value.get("id", int(match.group(1)))
        if not isinstance(volume_id, int) or volume_id != int(match.group(1)):
            raise ValueError(f"volume id does not match mount {mount!r}: {volume_id!r}")
        name = value.get("name") or f"vol{volume_id}"
        uuid_value = value.get("uuid") or str(
            uuidlib.uuid5(uuidlib.NAMESPACE_URL, f"fnos-container:volume:{mount}")
        )
        try:
            uuid_value = str(uuidlib.UUID(str(uuid_value)))
        except (ValueError, AttributeError) as exc:
            raise ValueError(f"invalid volume uuid: {uuid_value!r}") from exc
        read_only = value.get("readOnly", False)
        if not isinstance(read_only, bool):
            raise ValueError("volume readOnly must be true or false")
        disk_type = value.get("diskType", "auto")
        if disk_type not in ("auto", "ssd", "hdd"):
            raise ValueError(f"invalid volume diskType: {disk_type!r}")
        return cls(
            name=str(name),
            mount=mount,
            volume_id=volume_id,
            uuid=uuid_value,
            read_only=read_only,
            disk_type=disk_type,
        )


@dataclass
class BridgeState:
    """Mutable configuration shared by providers."""

    # Enabled by default: stage-A metadata simulation is the bridge's normal
    # behaviour.  Callers can still pass False (or --no-virtual-volume) to run
    # only the network/sysinfo providers.
    virtual_volume: bool = True
    volume_name: str = "vol1"
    volume_id: int = 1
    volume_mount: str = "/vol1"
    # Legacy fallback size, only used by sysinfo when the container root
    # filesystem cannot be measured.  Storage capacity never uses it.
    volume_size: int = 0
    volume_read_only: bool = False
    volumes: list = field(default_factory=list)
    interface_name: str = "eth0"
    interface_address: str = "192.0.2.10"
    interface_mac: str = "02:00:00:00:00:01"

    def volume_uuid(self) -> str:
        # Stable across restarts, but tied to this bridge configuration.
        return str(uuidlib.uuid5(uuidlib.NAMESPACE_URL, f"fnos-bridge:{self.volume_name}"))

    def volume_specs(self) -> List[VolumeView]:
        if self.volumes:
            return [VolumeView.from_dict(item) for item in self.volumes]
        if not self.virtual_volume:
            return []
        return [
            VolumeView(
                name=self.volume_name,
                mount=self.volume_mount,
                volume_id=self.volume_id,
                uuid=self.volume_uuid(),
                read_only=self.volume_read_only,
            )
        ]


class Provider:
    """Base class.  ``immediate`` and ``transform`` are both optional."""

    name = "provider"
    # Synthetic replies bypass the upstream authentication check, so they are
    # only served for connections that have already authenticated successfully.
    requires_auth = True

    def methods(self) -> Iterable[str]:
        return ()

    def immediate_methods(self) -> Iterable[str]:
        return ()

    def immediate(self, method: str, request: Dict, state: BridgeState,
                  context: Optional[Dict] = None) -> Optional[List[Dict]]:
        """Return synthetic replies for a read-only method.

        ``context`` carries the per-connection subject learned by the proxy:
        ``uid`` (int or None), ``admin`` (bool or None) and ``authenticated``.
        A provider must not invent data for an unknown subject.  Returning
        ``None`` lets the request go upstream, where fnOS enforces its own
        authorization.
        """
        return None

    def transform(
        self, method: str, request: Dict, response: Dict, state: BridgeState,
        context: Optional[Dict] = None,
    ) -> Optional[Dict]:
        """Rewrite a real upstream response, or return ``None`` to keep it."""
        return response


class NetworkProvider(Provider):
    name = "network"

    def methods(self) -> Iterable[str]:
        return (
            "appcgi.network.net.list",
            "appcgi.network.net.detect",
        )

    def immediate_methods(self) -> Iterable[str]:
        return self.methods()

    def _interface(self, state: BridgeState) -> Dict:
        return {
            "name": state.interface_name,
            "index": 0,
            "ifType": 0,
            "type": 0,
            "enable": True,
            "running": True,
            "state": "activated",
            "ipv4Addr": state.interface_address,
            "ipv6": [],
            "ipv6Addr": "",
            "ipv4Wan": "",
            "ipv6Wan": "",
            "hwAddr": state.interface_mac,
            "speed": 1000000000,
            "duplex": True,
            "mtu": 1500,
        }

    def immediate(self, method, request, state, context=None):
        iface = self._interface(state)
        if method == "appcgi.network.net.list":
            return [
                _data_response(
                    request,
                    method,
                    {"net": {"ifs": [iface]}},
                )
            ]
        if method == "appcgi.network.net.detect":
            return [_data_response(request, method, {"ifs": iface})]
        return None

    def transform(self, method, request, response, state, context=None):
        # If the real backend answered successfully but omitted the shape the
        # settings page needs, complete it instead of replacing the response.
        if response.get("result") != "succ":
            return response
        if method == "appcgi.network.net.list":
            data = dict(response.get("data") or {})
            net = dict(data.get("net") or {})
            if not net.get("ifs"):
                net["ifs"] = [self._interface(state)]
            data["net"] = net
            patched = dict(response)
            patched["data"] = data
            return patched
        return response


class SysinfoProvider(Provider):
    name = "sysinfo"

    def methods(self) -> Iterable[str]:
        return (
            "appcgi.sysinfo.getHardwareInfo",
            "appcgi.sysinfo.getNetInfo",
            "appcgi.sysinfo.getTrimDisk",
            "appcgi.sysinfo.getTrimMachineFeature",
            "appcgi.sysinfo.getReservedPartition",
        )

    def immediate_methods(self) -> Iterable[str]:
        return (
            "appcgi.sysinfo.getNetInfo",
            "appcgi.sysinfo.getTrimDisk",
            "appcgi.sysinfo.getTrimMachineFeature",
            "appcgi.sysinfo.getReservedPartition",
        )

    def _interface(self, state: BridgeState) -> Dict:
        return NetworkProvider()._interface(state)

    def immediate(self, method, request, state, context=None):
        if method == "appcgi.sysinfo.getNetInfo":
            return [
                _data_response(
                    request,
                    method,
                    {"net": {"ifs": [self._interface(state)]}},
                )
            ]
        if method == "appcgi.sysinfo.getTrimDisk":
            # The settings page tolerates an empty, successful payload; it is
            # much safer than the upstream error for a machine that has no
            # fnOS-branded system disk.
            return [_data_response(request, method, {"disk": []})]
        if method == "appcgi.sysinfo.getTrimMachineFeature":
            return [_data_response(request, method, {})]
        if method == "appcgi.sysinfo.getReservedPartition":
            return [_data_response(request, method, {})]
        return None

    def transform(self, method, request, response, state, context=None):
        if method != "appcgi.sysinfo.getHardwareInfo":
            return response
        if response.get("result") != "succ" or not isinstance(response.get("data"), dict):
            return response
        data = dict(response["data"])
        mem = dict(data.get("mem") or {})
        if not mem.get("num"):
            mem["num"] = 1
        if not mem.get("frequency"):
            mem["frequency"] = 5600
        if not mem.get("type"):
            mem["type"] = "DDR5"
        if not mem.get("vendor"):
            mem["vendor"] = "Unknown"
        data["mem"] = mem

        sysdisk = dict(data.get("sysdisk") or {})
        if not sysdisk.get("size"):
            try:
                usage = shutil.disk_usage("/")
                sysdisk["size"] = int(usage.total)
            except OSError:
                sysdisk["size"] = 0
        if sysdisk.get("model") in (None, "", "Unknown"):
            sysdisk["model"] = "fnOS Container System Disk"
        if sysdisk.get("protocol") in (None, "", "Unknown"):
            sysdisk["protocol"] = "VirtIO"
        if sysdisk.get("serialNumber") in (None, "", "Unknown"):
            sysdisk["serialNumber"] = "CONTAINER0000001"
        data["sysdisk"] = sysdisk

        patched = dict(response)
        patched["data"] = data
        return patched


def _entry_disk_type(view: VolumeView, stats: Dict[str, object]) -> str:
    detected = stats.get("disk_type")
    if isinstance(detected, str) and detected in ("ssd", "hdd"):
        return detected
    if view.disk_type in ("ssd", "hdd"):
        return view.disk_type
    return "unknown"


def _entry_read_only(view: VolumeView, stats: Dict[str, object]) -> bool:
    return bool(view.read_only or stats.get("read_only"))


class StorageProvider(Provider):
    """Read-only local volume metadata backed by real directories.

    Each volume must already be mounted inside the container at its ``/volN``
    path.  Capacity and mount state are measured with ``statvfs`` and
    ``/proc/self/mountinfo`` on every request; a missing mount is reported as
    ``notReady``/``removed`` and never as a healthy volume.
    """

    name = "storage"

    def methods(self) -> Iterable[str]:
        return (
            "stor.listStor",
            "stor.getUserStorage",
            "stor.calcSpace",
            "stor.state",
            "stor.state2",
            "stor.general",
            "stor.getStorGeneral",
        )

    def immediate_methods(self) -> Iterable[str]:
        return (
            "stor.listStor",
            "stor.state",
            "stor.state2",
            "stor.general",
            "stor.getStorGeneral",
        )

    # Storage-management views are administrator-only in fnOS.  A normal user
    # must not receive a synthesized system-wide volume list, even on an
    # authenticated connection: the upstream is the authority and is still
    # consulted (the bridge forwards the request when it will not synthesize).
    ADMIN_METHODS = frozenset({
        "stor.listStor",
        "stor.state",
        "stor.state2",
        "stor.general",
        "stor.getStorGeneral",
        "stor.calcSpace",
    })

    @staticmethod
    def _subject(context: Optional[Dict]) -> Tuple[Optional[int], bool]:
        context = context or {}
        uid = context.get("uid")
        if not isinstance(uid, int) or isinstance(uid, bool) or uid < 0:
            uid = None
        return uid, context.get("admin") is True

    def active(self, state: BridgeState, method: Optional[str] = None,
               context: Optional[Dict] = None) -> bool:
        if not state.virtual_volume:
            return False
        try:
            if not state.volume_specs():
                return False
        except ValueError:
            return False
        uid, admin = self._subject(context)
        if method in self.ADMIN_METHODS and not admin:
            # Unknown or non-admin subject: let the real backend decide.
            return False
        if method == "stor.getUserStorage" and uid is None and not admin:
            # Without a verified subject we cannot tell which user volumes the
            # caller is authorized for, so do not invent any.
            return False
        return True

    def _authorized_specs(self, state: BridgeState,
                          context: Optional[Dict]):
        """Volumes the subject is genuinely allowed to see.

        Administrators see every configured volume.  A normal user sees only a
        volume whose per-user directory ``/volN/<uid>`` exists and is owned by
        that uid; this is the same on-disk authorization fnOS uses for the
        user's home.  An unknown subject sees nothing.
        """
        uid, admin = self._subject(context)
        specs = state.volume_specs()
        if admin:
            return list(specs)
        if uid is None:
            return []
        authorized = []
        for view in specs:
            user_dir = f"{view.mount}/{uid}"
            try:
                st = os.lstat(user_dir)
            except OSError:
                continue
            if statlib.S_ISDIR(st.st_mode) and st.st_uid == uid:
                authorized.append(view)
        return authorized

    def _entries(self, state: BridgeState, context: Optional[Dict] = None):
        entries = []
        for view in self._authorized_specs(state, context):
            stats = volume_stats(view.mount)
            entries.append((view, stats))
        return entries

    def _volume(self, view: VolumeView, stats: Dict[str, object]) -> Dict:
        ready = bool(stats.get("ready"))
        read_only = _entry_read_only(view, stats)
        total = int(stats.get("total") or 0) if ready else 0
        free = int(stats.get("free") or 0) if ready else 0
        used = int(stats.get("used") or 0) if ready else 0
        return {
            "id": view.volume_id,
            "storId": view.volume_id,
            "name": view.name,
            "uuid": view.uuid,
            "mountPoint": view.mount,
            "mountpoint": view.mount,
            "level": "basic",
            "diskType": _entry_disk_type(view, stats),
            "tagStatus": "mounted" if ready else "notReady",
            "state": "mounted" if ready else "notReady",
            "readOnly": 1 if read_only else 0,
            "fssize": total,
            "frsize": free,
            "total": total,
            "free": free,
            "used": used,
            "removed": 0 if ready else 1,
            "inSyncDisks": [],
            "spareDisks": [],
            "disks": [],
            "notTrimACLv2": 0,
        }

    def _state_entry(self, view: VolumeView, stats: Dict[str, object]) -> Dict:
        volume = self._volume(view, stats)
        return {
            "name": volume["name"],
            "uuid": volume["uuid"],
            "storId": volume["storId"],
            "state": volume["state"],
            "degraded": 0,
            "syncAction": 0,
            "syncCompleted": "",
            "syncPercent": 0,
            "syncRemainTime": 0,
            "syncSpeed": 0,
            "toLevel": "",
            "brokenFix": 0,
            "readOnly": volume["readOnly"],
            "fixNeedDisks": [],
            "fsResizeProgress": 0,
            "checkDiskPercent": 0,
            "fssize": volume["fssize"],
            "frsize": volume["frsize"],
            "notTrimACLv2": 0,
        }

    def _user_storage(self, view: VolumeView, stats: Dict[str, object]) -> Dict:
        volume = self._volume(view, stats)
        entry = {
            "id": volume["id"],
            "name": volume["name"],
            "uuid": volume["uuid"],
            "mountPoint": volume["mountPoint"],
            "mountpoint": volume["mountPoint"],
            "level": volume["level"],
            "diskType": volume["diskType"],
            "total": volume["total"],
            "free": volume["free"],
            "fssize": volume["fssize"],
            "frsize": volume["frsize"],
            "readOnly": volume["readOnly"],
            "trashbin": 0,
            "quota": 0,
        }
        if not stats.get("ready"):
            # The frontend treats an entry without `state` as valid, so a
            # missing mount must carry an explicit failure state.
            entry["state"] = "notReady"
        return entry

    def _general_entry(self, view: VolumeView, stats: Dict[str, object]) -> Dict:
        """Entry for ``stor.general`` (desktop/status-bar storage list)."""
        volume = self._volume(view, stats)
        return {
            "storId": volume["storId"],
            "uuid": volume["uuid"],
            "name": volume["name"],
            "comment": volume["name"],
            "mountpoint": volume["mountpoint"],
            "mountPoint": volume["mountPoint"],
            "level": volume["level"],
            "diskType": volume["diskType"],
            "tagStatus": volume["tagStatus"],
            "removed": volume["removed"],
            "readOnly": volume["readOnly"],
            "fssize": volume["fssize"],
            "frsize": volume["frsize"],
            "degraded": 0,
            "arrayState": "",
            "inSyncDisks": [],
            "spareDisks": [],
            "raidDisks": [],
            "activeDisks": [],
            "disk": [],
            "md": [],
        }

    def _space(self, entries) -> Dict[str, int]:
        """Aggregate capacity without double-counting one filesystem.

        Multiple directory volumes may live on the same host filesystem.  Their
        capacity is shared, so summing each volume would claim more physical
        space than exists.  Group by filesystem id / device and count each
        filesystem once.
        """
        seen = set()
        total = 0
        free = 0
        hdd = ssd = usb = 0
        volume_count = 0
        for view, stats in entries:
            if not stats.get("ready"):
                continue
            volume_count += 1
            key = (
                stats.get("fsid") or 0,
                stats.get("major_minor") or "",
                stats.get("total") or 0,
            )
            if key not in seen:
                seen.add(key)
                total += int(stats.get("total") or 0)
                free += int(stats.get("free") or 0)
            disk_type = _entry_disk_type(view, stats)
            if disk_type == "hdd":
                hdd += 1
            elif disk_type == "ssd":
                ssd += 1
            elif disk_type == "usb":
                usb += 1
        return {
            "storTotal": volume_count,
            "fssizeStor": total,
            "frsizeStor": free,
            "HDD": hdd,
            "SSD": ssd,
            "USB": usb,
        }

    def immediate(self, method, request, state, context=None):
        if not self.active(state, method, context):
            return None
        entries = self._entries(state, context)
        volumes = [self._volume(view, stats) for view, stats in entries]
        if method == "stor.listStor":
            # fnOS consumes this API as an observable and expects two
            # notifications: an initial list, then an updated list.
            return [
                {"reqid": request.get("reqid", ""), "array": volumes},
                _ok(request, method, array=volumes),
            ]
        if method == "stor.state":
            return [_ok(request, method, state=[
                self._state_entry(view, stats) for view, stats in entries
            ])]
        if method == "stor.state2":
            return [_ok(request, method, state=[
                self._state_entry(view, stats) for view, stats in entries
            ])]
        if method == "stor.general":
            return [_ok(request, method, array=[
                self._general_entry(view, stats) for view, stats in entries
            ])]
        if method == "stor.getStorGeneral":
            return [_ok(request, method, array=volumes)]
        return None

    def transform(self, method, request, response, state, context=None):
        if not self.active(state, method, context):
            return response
        # Never rewrite or complete an upstream failure.  The result check
        # must happen before any array/state replacement: an expired session
        # or a permission error can still carry those fields, and replacing
        # them would hide the real failure.
        if response.get("result") == "fail":
            return response
        entries = self._entries(state, context)
        volumes = [self._volume(view, stats) for view, stats in entries]

        # Observable notifications may not carry a "result" field.  Rewrite
        # the array for both messages while preserving the rest.
        if method == "stor.listStor" and isinstance(response.get("array"), list):
            patched = dict(response)
            patched["array"] = volumes
            return patched
        if method == "stor.general" and isinstance(response.get("array"), list):
            patched = dict(response)
            patched["array"] = [
                self._general_entry(view, stats) for view, stats in entries
            ]
            return patched
        if method == "stor.state2" and isinstance(response.get("state"), list):
            patched = dict(response)
            patched["state"] = [
                self._state_entry(view, stats) for view, stats in entries
            ]
            return patched

        # Only enrich successful responses from here on.
        if response.get("result") != "succ":
            return response
        if method == "stor.getUserStorage":
            uid, admin = self._subject(context)
            if not admin and uid is None:
                # No verified subject: forward the upstream answer untouched.
                return response
            if not entries:
                return response
            patched = dict(response)
            stor = [self._user_storage(view, stats) for view, stats in entries]
            patched["stor"] = stor
            data = dict(response.get("data") or {})
            data["stor"] = stor
            patched["data"] = data
            return patched
        if method == "stor.calcSpace":
            space = self._space(entries)
            patched = dict(response)
            patched.update(space)
            patched.setdefault("fssizeSys", 0)
            patched.setdefault("frsizeSys", 0)
            if not patched.get("fssizeSys") or not patched.get("frsizeSys"):
                # The native backend reports 0 for the system partition inside
                # the container (there is no fnOS system disk).  The root
                # filesystem is real, so report its measured capacity instead
                # of leaving an install dialog at "0 B".
                sys_stats = volume_stats("/")
                if sys_stats.get("ready"):
                    if not patched.get("fssizeSys"):
                        patched["fssizeSys"] = int(sys_stats.get("total") or 0)
                    if not patched.get("frsizeSys"):
                        patched["frsizeSys"] = int(sys_stats.get("free") or 0)
            # The UI renders this value through deviceInformation.ssd / .hdd
            # (and shows the raw literal "tips.unknown" for an empty string).
            # Report the media type measured from a ready volume's backing
            # filesystem; an undetectable type stays empty on purpose.
            sys_disk_type = ""
            for view, stats in entries:
                if not stats.get("ready"):
                    continue
                detected = _entry_disk_type(view, stats)
                if detected in ("ssd", "hdd"):
                    sys_disk_type = detected
                    break
            if not patched.get("sysDiskType"):
                patched["sysDiskType"] = sys_disk_type
            data = dict(response.get("data") or {})
            data.update(space)
            data.setdefault("fssizeSys", patched["fssizeSys"])
            data.setdefault("frsizeSys", patched["frsizeSys"])
            if not data.get("sysDiskType"):
                data["sysDiskType"] = patched["sysDiskType"]
            patched["data"] = data
            return patched
        if method == "stor.state":
            patched = dict(response)
            patched["state"] = [
                self._state_entry(view, stats) for view, stats in entries
            ]
            return patched
        if method == "stor.getStorGeneral":
            patched = dict(response)
            patched["array"] = volumes
            return patched
        return response


def default_providers(state: BridgeState) -> List[Provider]:
    providers: List[Provider] = [NetworkProvider(), SysinfoProvider()]
    if state.virtual_volume:
        providers.append(StorageProvider())
    return providers


class ProviderRegistry:
    """Method routing plus response transformation."""

    def __init__(self, providers: List[Provider]) -> None:
        self._immediate: Dict[str, Provider] = {}
        self._transform: Dict[str, Provider] = {}
        for provider in providers:
            for method in provider.methods():
                self._transform.setdefault(method, provider)
            for method in provider.immediate_methods():
                self._immediate[method] = provider

    def is_immediate(self, method: str) -> bool:
        return method in self._immediate

    def immediate(self, method: str, request: Dict, state: BridgeState,
                  *, authorized: bool = True,
                  context: Optional[Dict] = None) -> Optional[List[Dict]]:
        provider = self._immediate.get(method)
        if provider is None:
            return None
        if provider.requires_auth and not authorized:
            return None
        return provider.immediate(method, request, state, context=context)

    def transform(
        self, method: str, request: Dict, response: Dict, state: BridgeState,
        *, context: Optional[Dict] = None,
    ) -> Optional[Dict]:
        provider = self._transform.get(method)
        if provider is None:
            return None
        return provider.transform(method, request, response, state,
                                  context=context)
