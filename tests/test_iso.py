# SPDX-License-Identifier: MPL-2.0
"""Unit tests for the ISO9660/Rock Ridge reader (no real image needed)."""

import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fnos_container import iso  # noqa: E402


def susp_sig_first(sig: bytes, payload: bytes, version: int = 1) -> bytes:
    """fnOS installer layout: signature, length, version, payload."""
    return sig + bytes([4 + len(payload), version]) + payload


def susp_len_first(sig: bytes, payload: bytes, version: int = 1) -> bytes:
    """Standard SUSP layout: length, version, signature, payload."""
    return bytes([4 + len(payload), version]) + sig + payload


def directory_record(name: bytes, extent: int, size: int,
                     flags: int, susp: bytes) -> bytes:
    name_len = len(name)
    rec = bytearray(33 + name_len)
    struct.pack_into("<I", rec, 2, extent)
    struct.pack_into(">I", rec, 6, extent)
    struct.pack_into("<I", rec, 10, size)
    struct.pack_into(">I", rec, 14, size)
    rec[25] = flags
    rec[32] = name_len
    rec[33:33 + name_len] = name
    if (33 + name_len) % 2:
        rec.append(0)
    rec.extend(susp)
    rec[0] = len(rec)
    return bytes(rec)


NM = b"NM"
PX = b"PX"
TF = b"TF"
SL = b"SL"


class SuspLayoutTests(unittest.TestCase):
    def test_signature_first_nm_is_exact(self):
        # Regression: the NM payload ends exactly at the entry boundary; a
        # following record padding byte must not leak into the name.
        susp = (
            susp_sig_first(PX, b"\x00" * 32)
            + susp_sig_first(TF, b"\x00" * 22)
            + susp_sig_first(NM, b"\x00" + b"trimfs.tgz")
            + b"\x00"
        )
        rec = directory_record(b"TRIMFS.TGZ;1", 123, 456, 0, susp)
        entry = iso._parse_record(rec)
        self.assertIsNotNone(entry)
        self.assertEqual(entry.path, "trimfs.tgz")
        self.assertFalse(entry.is_dir)
        self.assertEqual(entry.extent, 123)
        self.assertEqual(entry.size, 456)

    def test_standard_layout_nm(self):
        susp = (
            susp_len_first(PX, b"\x00" * 32)
            + susp_len_first(TF, b"\x00" * 22)
            + susp_len_first(NM, b"\x00" + b"debian")
            + susp_len_first(SL, b"\x00\x02\x00")
        )
        rec = directory_record(b"DEBIAN.;1", 42, 0, 0, susp)
        entry = iso._parse_record(rec)
        self.assertIsNotNone(entry)
        self.assertEqual(entry.path, "debian")
        self.assertFalse(entry.is_dir)

    def test_directory_name_without_trailing_nul(self):
        susp = susp_sig_first(NM, b"\x00" + b"config")
        rec = directory_record(b"CONFIG", 20, 2048, 0x02, susp)
        entry = iso._parse_record(rec)
        self.assertIsNotNone(entry)
        self.assertEqual(entry.path, "config")
        self.assertTrue(entry.is_dir)

    def test_dot_record_is_skipped(self):
        susp = susp_sig_first(NM, b"\x00" + b".")
        rec = directory_record(b"\x00", 20, 2048, 0x02, susp)
        self.assertIsNone(iso._parse_record(rec))

    def test_lowercase_rock_ridge_name(self):
        susp = susp_sig_first(NM, b"\x00" + b".disk")
        rec = directory_record(b".DISK", 22, 2048, 0x02, susp)
        entry = iso._parse_record(rec)
        self.assertEqual(entry.path, ".disk")


if __name__ == "__main__":
    unittest.main()
