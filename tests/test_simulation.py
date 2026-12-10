# SPDX-License-Identifier: MPL-2.0
"""Tests for the in-container storage simulation unit (no container needed)."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fnos_container.simulation import build_unit, validate_volumes  # noqa: E402


class UnitTests(unittest.TestCase):
    def test_unit_runs_bridge_against_nginx_on_loopback(self):
        unit = build_unit(port=5668)
        self.assertIn("ExecStart=/usr/bin/python3 -m fnos_bridge.service", unit)
        self.assertIn("--listen 0.0.0.0:5668", unit)
        self.assertIn("--upstream-host 127.0.0.1 --upstream-port 5666", unit)
        self.assertIn("--volumes-file /usr/local/lib/fnos-container/volumes.json", unit)
        self.assertNotIn("--volume-size", unit)
        self.assertIn("--allow-non-loopback", unit)
        self.assertIn("Environment=PYTHONPATH=/usr/local/lib/fnos-container", unit)
        self.assertIn("WantedBy=multi-user.target", unit)

    def test_unit_does_not_request_privileges(self):
        unit = build_unit(port=5668)
        for forbidden in ("CAP_SYS_ADMIN", "Privileged", "--privileged",
                          "setenforce", "mount -t"):
            self.assertNotIn(forbidden, unit)


class VolumeValidationTests(unittest.TestCase):
    def test_valid_volume_is_normalised(self):
        result = validate_volumes([{
            "mount": "/vol1", "id": 1, "name": "vol1",
            "uuid": "11111111-1111-1111-1111-111111111111",
            "readOnly": False, "diskType": "auto",
        }])
        self.assertEqual(result[0]["mount"], "/vol1")
        self.assertEqual(result[0]["id"], 1)

    def test_mount_and_id_must_match(self):
        with self.assertRaises(ValueError):
            validate_volumes([{"mount": "/vol1", "id": 2}])
        with self.assertRaises(ValueError):
            validate_volumes([{"mount": "/vol0", "id": 0}])

    def test_duplicate_volumes_are_rejected(self):
        with self.assertRaises(ValueError):
            validate_volumes([
                {"mount": "/vol1", "id": 1},
                {"mount": "/vol1", "id": 1},
            ])

    def test_read_only_must_be_boolean(self):
        with self.assertRaises(ValueError):
            validate_volumes([{"mount": "/vol1", "id": 1, "readOnly": "yes"}])

    def test_missing_uuid_is_derived_and_stable(self):
        first = validate_volumes([{"mount": "/vol1", "id": 1}])
        second = validate_volumes([{"mount": "/vol1", "id": 1}])
        self.assertIsInstance(first[0]["uuid"], str)
        self.assertEqual(first[0]["uuid"], second[0]["uuid"])
        # The bridge derives the same identifier from the mount.
        from fnos_bridge.providers import VolumeView
        view = VolumeView.from_dict({"mount": "/vol1", "id": 1})
        self.assertEqual(view.uuid, first[0]["uuid"])

    def test_invalid_uuid_is_rejected(self):
        with self.assertRaises(ValueError):
            validate_volumes([{"mount": "/vol1", "id": 1, "uuid": "not-a-uuid"}])


if __name__ == "__main__":
    unittest.main()
