# SPDX-License-Identifier: MPL-2.0
"""Extensible simulation providers for the fnOS compatibility bridge.

A provider is a small, independent policy module.  It can either answer a
JSON-RPC method immediately (read-only methods only) or rewrite the real
response from fnOS.  New areas of system simulation can be added by writing a
provider and registering it, without touching the proxy or protocol code.
"""

from __future__ import annotations

import shutil
import uuid as uuidlib
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional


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
    volume_size: int = 8 * 1024 * 1024 * 1024
    volume_read_only: bool = True
    interface_name: str = "eth0"
    interface_address: str = "192.0.2.10"
    interface_mac: str = "02:00:00:00:00:01"

    def volume_uuid(self) -> str:
        # Stable across restarts, but tied to this bridge configuration.
        return str(uuidlib.uuid5(uuidlib.NAMESPACE_URL, f"fnos-bridge:{self.volume_name}"))


class Provider:
    """Base class.  ``immediate`` and ``transform`` are both optional."""

    name = "provider"

    def methods(self) -> Iterable[str]:
        return ()

    def immediate_methods(self) -> Iterable[str]:
        return ()

    def immediate(self, method: str, request: Dict, state: BridgeState) -> Optional[List[Dict]]:
        """Return synthetic replies and suppress the upstream request.

        Only use this for read-only methods.  Returning ``None`` lets the
        request go upstream.
        """
        return None

    def transform(
        self, method: str, request: Dict, response: Dict, state: BridgeState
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

    def immediate(self, method, request, state):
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

    def immediate(self, method, request, state):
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

    def transform(self, method, request, response, state):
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
                sysdisk["size"] = state.volume_size
        if sysdisk.get("model") in (None, "", "Unknown"):
            sysdisk["model"] = "fnOS Bridge Virtual Disk"
        if sysdisk.get("protocol") in (None, "", "Unknown"):
            sysdisk["protocol"] = "VirtIO"
        if sysdisk.get("serialNumber") in (None, "", "Unknown"):
            sysdisk["serialNumber"] = "BRIDGE0000000001"
        data["sysdisk"] = sysdisk

        patched = dict(response)
        patched["data"] = data
        return patched


class StorageProvider(Provider):
    """Read-only virtual local volume metadata.

    This provider does not create or mount a block device.  It only presents a
    consistent metadata view of a directory that must already exist inside the
    container (by default ``/vol1``).  Files in that directory are not served
    by this process; the file-manager backend is still unimplemented.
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

    def active(self, state: BridgeState) -> bool:
        return state.virtual_volume

    def _volume(self, state: BridgeState) -> Dict:
        size = int(max(0, state.volume_size))
        return {
            "id": state.volume_id,
            "storId": state.volume_id,
            "name": state.volume_name,
            "uuid": state.volume_uuid(),
            "mountPoint": state.volume_mount,
            "mountpoint": state.volume_mount,
            "level": "basic",
            "diskType": "ssd",
            "tagStatus": "mounted",
            "state": "mounted",
            "readOnly": 1 if state.volume_read_only else 0,
            "fssize": size,
            "frsize": size,
            "total": size,
            "free": size,
            "used": 0,
            "inSyncDisks": [],
            "spareDisks": [],
            "disks": [],
            "notTrimACLv2": 0,
        }

    def _state_entry(self, state: BridgeState) -> Dict:
        volume = self._volume(state)
        return {
            "name": volume["name"],
            "uuid": volume["uuid"],
            "storId": volume["storId"],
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

    def _user_storage(self, state: BridgeState) -> Dict:
        volume = self._volume(state)
        return {
            "id": volume["id"],
            "name": volume["name"],
            "uuid": volume["uuid"],
            "mountPoint": volume["mountPoint"],
            "mountpoint": volume["mountPoint"],
            "level": volume["level"],
            "diskType": volume["diskType"],
            "total": volume["total"],
            "free": volume["free"],
            "trashbin": 0,
            "quota": 0,
        }

    def _general_entry(self, state: BridgeState) -> Dict:
        """Entry for ``stor.general`` (desktop/status-bar storage list).

        The real backend reports the bind-mounted directory as
        ``{"removed": 1}``.  The frontend derives "normal" from
        ``mountpoint === /volN`` and a falsy ``removed`` flag.
        """
        volume = self._volume(state)
        return {
            "storId": volume["storId"],
            "uuid": volume["uuid"],
            "name": volume["name"],
            "comment": "container-dir",
            "mountpoint": volume["mountpoint"],
            "mountPoint": volume["mountPoint"],
            "level": volume["level"],
            "diskType": volume["diskType"],
            "tagStatus": volume["tagStatus"],
            "removed": 0,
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

    def immediate(self, method, request, state):
        if not self.active(state):
            return None
        volume = self._volume(state)
        if method == "stor.listStor":
            # fnOS consumes this API as an observable and expects two
            # notifications: an initial list, then an updated list.
            return [
                {"reqid": request.get("reqid", ""), "array": [volume]},
                _ok(request, method, array=[volume]),
            ]
        if method == "stor.state":
            return [_ok(request, method, state=[self._state_entry(state)])]
        if method == "stor.state2":
            return [_ok(request, method, state=[self._state_entry(state)])]
        if method == "stor.general":
            return [_ok(request, method, array=[self._general_entry(state)])]
        if method == "stor.getStorGeneral":
            return [_ok(request, method, array=[self._volume(state)])]
        return None

    def transform(self, method, request, response, state):
        if not self.active(state):
            return response
        # Never turn an upstream failure (expired session, permission error)
        # into a successful storage view.  Only enrich successful responses.
        if response.get("result") != "succ":
            return response
        if method == "stor.getUserStorage":
            patched = dict(response)
            patched.setdefault("uid", 1000)
            patched["stor"] = [self._user_storage(state)]
            patched["data"] = {"stor": patched["stor"]}
            return patched
        if method == "stor.calcSpace":
            volume = self._volume(state)
            patched = dict(response)
            patched["fssizeStor"] = volume["fssize"]
            patched["frsizeStor"] = volume["frsize"]
            patched["storTotal"] = 1
            patched["HDD"] = 0
            patched["SSD"] = 1
            patched["USB"] = 0
            patched.setdefault("fssizeSys", 0)
            patched.setdefault("frsizeSys", 0)
            patched["sysDiskType"] = "SSD"
            patched["data"] = {
                "fssizeSys": patched["fssizeSys"],
                "frsizeSys": patched["frsizeSys"],
                "storTotal": 1,
                "fssizeStor": volume["fssize"],
                "frsizeStor": volume["frsize"],
                "HDD": 0,
                "SSD": 1,
                "USB": 0,
                "sysDiskType": "SSD",
            }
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

    def immediate(self, method: str, request: Dict, state: BridgeState) -> Optional[List[Dict]]:
        provider = self._immediate.get(method)
        if provider is None:
            return None
        return provider.immediate(method, request, state)

    def transform(
        self, method: str, request: Dict, response: Dict, state: BridgeState
    ) -> Optional[Dict]:
        provider = self._transform.get(method)
        if provider is None:
            return None
        return provider.transform(method, request, response, state)