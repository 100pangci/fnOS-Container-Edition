# SPDX-License-Identifier: MPL-2.0
"""Minimal ISO 9660 / Rock Ridge reader for fnOS installer images.

Only the subset needed to locate and stream the fnOS rootfs payload is
implemented.  No third-party dependencies.
"""

from __future__ import annotations

import hashlib
import io
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional


SECTOR = 2048


class IsoError(RuntimeError):
    pass


@dataclass
class IsoEntry:
    path: str          # normalized path without leading slash, e.g. "trimfs.tgz"
    extent: int        # logical block address
    size: int
    is_dir: bool
    flags: int

    @property
    def offset(self) -> int:
        return self.extent * SECTOR


def _decode_name(raw: bytes) -> str:
    return raw.decode("ascii", "replace")


SUSP_SIGNATURES = {b"SP", b"RR", b"PX", b"PN", b"SL", b"NM", b"CL",
                   b"PL", b"RE", b"TF", b"SF", b"CE", b"ER", b"ST", b"ES"}


def _iter_susp(rec: bytes, start: int):
    """Yield (signature, entry_bytes, payload_offset).

    Most ISO writers use the SUSP layout ``length, version, signature``;
    the fnOS installer image uses ``signature, length, version`` instead.
    Both are accepted, detected per entry.
    """
    pos = start
    while pos + 4 <= len(rec):
        if rec[pos:pos + 2] in SUSP_SIGNATURES:
            sig = rec[pos:pos + 2]
            ent_len = rec[pos + 2]
            payload = pos + 4
        else:
            ent_len = rec[pos]
            sig = rec[pos + 2:pos + 4]
            payload = pos + 4
        if ent_len < 4 or pos + ent_len > len(rec):
            break
        yield sig, rec[pos:pos + ent_len], payload
        pos += ent_len


def _parse_record(rec: bytes, parent_prefix: str = "") -> Optional[IsoEntry]:
    if len(rec) < 34:
        return None
    length = rec[0]
    if length == 0 or len(rec) < length:
        return None
    rec = rec[:length]
    extent = struct.unpack_from("<I", rec, 2)[0]
    size = struct.unpack_from("<I", rec, 10)[0]
    flags = rec[25]
    name_len = rec[32]
    name_raw = rec[33:33 + name_len]
    if name_len == 0:
        return None

    # Rock Ridge NM entry in the system-use area.
    rr_name = None
    sys_use_start = 33 + name_len
    if sys_use_start % 2:
        sys_use_start += 1
    for sig, entry, payload in _iter_susp(rec, sys_use_start):
        if sig == b"NM" and len(entry) >= 5:
            nm_flags = rec[payload]
            nm = rec[payload + 1:payload + len(entry) - 4]
            if not (nm_flags & 0x06):  # not current/parent marker
                rr_name = nm.decode("utf-8", "replace")

    if name_raw == b"\x00":
        name = "."
    elif name_raw == b"\x01":
        name = ".."
    else:
        name = rr_name or _decode_name(name_raw).split(";")[0]

    if name in (".", ".."):
        return None
    path = f"{parent_prefix}/{name}" if parent_prefix else name
    return IsoEntry(path=path, extent=extent, size=size,
                    is_dir=bool(flags & 0x02), flags=flags)


def _iter_directory(fh, lba: int, size: int, prefix: str) -> Iterator[IsoEntry]:
    fh.seek(lba * SECTOR)
    data = fh.read(size)
    pos = 0
    while pos < len(data):
        rec_len = data[pos]
        if rec_len == 0:
            # Directory records are sector aligned; move to next sector.
            pos = ((pos // SECTOR) + 1) * SECTOR
            continue
        entry = _parse_record(data[pos:pos + rec_len], prefix)
        pos += rec_len
        if entry is not None:
            yield entry


def volume_id(fh) -> str:
    fh.seek(16 * SECTOR)
    vd = fh.read(SECTOR)
    if len(vd) < 882 or vd[1:6] != b"CD001":
        raise IsoError("not an ISO 9660 image (missing CD001 at sector 16)")
    return vd[40:72].decode("ascii", "replace").strip()


def iter_tree(fh) -> Iterator[IsoEntry]:
    """Walk the whole Rock Ridge/ISO tree lazily."""
    fh.seek(16 * SECTOR)
    pvd = None
    for _ in range(16):
        vd = fh.read(SECTOR)
        if len(vd) < SECTOR or vd[1:6] != b"CD001":
            break
        if vd[0] == 1:
            pvd = vd
            break
        if vd[0] == 255:
            break
    if pvd is None:
        raise IsoError("primary volume descriptor not found")

    root = pvd[156:156 + 34]
    root_extent = struct.unpack_from("<I", root, 2)[0]
    root_size = struct.unpack_from("<I", root, 10)[0]

    stack = [(root_extent, root_size, "")]
    while stack:
        lba, size, prefix = stack.pop()
        for entry in _iter_directory(fh, lba, size, prefix):
            yield entry
            if entry.is_dir:
                stack.append((entry.extent, entry.size, entry.path))


def find_entry(fh, desired: str) -> IsoEntry:
    desired = desired.strip("/").lower()
    for entry in iter_tree(fh):
        if entry.path.lower() == desired:
            return entry
    raise IsoError(f"entry not found in ISO: {desired}")


class ExtentReader(io.RawIOBase):
    """Read-only, bounded view over a file extent."""

    def __init__(self, fh, offset: int, size: int):
        self._fh = fh
        self._offset = offset
        self._size = size
        self._pos = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def seek(self, pos: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_SET:
            new = pos
        elif whence == io.SEEK_CUR:
            new = self._pos + pos
        elif whence == io.SEEK_END:
            new = self._size + pos
        else:
            raise ValueError("invalid whence")
        if new < 0:
            raise ValueError("negative seek position")
        self._pos = min(new, self._size)
        return self._pos

    def readinto(self, buf) -> int:
        remaining = self._size - self._pos
        if remaining <= 0:
            return 0
        n = min(len(buf), remaining)
        self._fh.seek(self._offset + self._pos)
        data = self._fh.read(n)
        buf[:len(data)] = data
        self._pos += len(data)
        return len(data)

    def read(self, n: int = -1) -> bytes:
        if n is None or n < 0:
            n = self._size - self._pos
        out = bytearray()
        while n > 0:
            chunk = bytearray(min(n, 1024 * 1024))
            got = self.readinto(chunk)
            if not got:
                break
            out.extend(chunk[:got])
            n -= got
        return bytes(out)


def sha256_extent(fh, entry: IsoEntry, chunk_size: int = 8 * 1024 * 1024) -> str:
    h = hashlib.sha256()
    fh.seek(entry.offset)
    remaining = entry.size
    while remaining > 0:
        chunk = fh.read(min(chunk_size, remaining))
        if not chunk:
            break
        h.update(chunk)
        remaining -= len(chunk)
    return h.hexdigest()


def read_entry_bytes(fh, entry: IsoEntry, limit: int = 1024 * 1024) -> bytes:
    if entry.size > limit:
        raise IsoError(f"entry too large to read: {entry.path} ({entry.size} bytes)")
    fh.seek(entry.offset)
    return fh.read(entry.size)


def verify_image(path: Path) -> dict:
    """Return basic ISO facts and payload metadata."""
    with open(path, "rb") as fh:
        vid = volume_id(fh)
        # Locate files by walking the tree once.
        payload = None
        conf = None
        dirs = set()
        files = 0
        for entry in iter_tree(fh):
            if entry.is_dir:
                dirs.add(entry.path)
            else:
                files += 1
            if entry.path == "trimfs.tgz":
                payload = entry
            elif entry.path == "config/trimfs.conf":
                conf = entry
        if payload is None:
            raise IsoError("trimfs.tgz not found: this is not a supported fnOS image")
        conf_data = read_entry_bytes(fh, conf) if conf else b""
        settings = {}
        for line in conf_data.decode("utf-8", "replace").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                settings[k.strip()] = v.strip()
        info = {
            "volume_id": vid,
            "payload_path": payload.path,
            "payload_size": payload.size,
            "payload_extent": payload.extent,
            "trimfs_version": settings.get("trimfs_version"),
            "trimfs_size": int(settings["trimfs_size"]) if settings.get("trimfs_size", "").isdigit() else None,
            "trimfs_tgz_size": int(settings["trimfs_tgz_size"]) if settings.get("trimfs_tgz_size", "").isdigit() else None,
            "top_level_entries": len([d for d in dirs if "/" not in d]),
            "file_count": files,
        }
        return info
