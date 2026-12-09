# SPDX-License-Identifier: MPL-2.0
"""Tests for the in-container storage simulation unit (no container needed)."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fnos_container.simulation import build_unit  # noqa: E402


class UnitTests(unittest.TestCase):
    def test_unit_runs_bridge_against_nginx_on_loopback(self):
        unit = build_unit(port=5668, volume_mount="/vol1", volume_size=1234)
        self.assertIn("ExecStart=/usr/bin/python3 -m fnos_bridge.service", unit)
        self.assertIn("--listen 0.0.0.0:5668", unit)
        self.assertIn("--upstream-host 127.0.0.1 --upstream-port 5666", unit)
        self.assertIn("--volume-mount /vol1", unit)
        self.assertIn("--volume-size 1234", unit)
        self.assertIn("--allow-non-loopback", unit)
        self.assertIn("Environment=PYTHONPATH=/usr/local/lib/fnos-container", unit)
        self.assertIn("WantedBy=multi-user.target", unit)

    def test_unit_does_not_request_privileges(self):
        unit = build_unit(port=5668, volume_mount="/vol1", volume_size=1)
        for forbidden in ("CAP_SYS_ADMIN", "Privileged", "--privileged",
                          "setenforce", "mount -t"):
            self.assertNotIn(forbidden, unit)


if __name__ == "__main__":
    unittest.main()