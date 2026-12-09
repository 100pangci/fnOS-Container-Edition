# SPDX-License-Identifier: MPL-2.0
"""Opt-in live Application Center checks against a running fnOS container.

Enable with ``FNOS_LIVE_APPCENTER=1`` and the usual ``FNOS_URL``/``FNOS_USER``/
``FNOS_PASSWORD`` variables.  This test only reads the store and installed
list; it does not download, install or uninstall anything.
"""

import asyncio
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fnos_client import AppCenterClient, FnOSClient  # noqa: E402

ENABLED = os.environ.get("FNOS_LIVE_APPCENTER") == "1"


@unittest.skipUnless(ENABLED, "set FNOS_LIVE_APPCENTER=1 to run live checks")
class LiveAppCenterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.url = os.environ.get("FNOS_URL", "http://127.0.0.1:5666")
        cls.user = os.environ.get("FNOS_USER", "ywpc")
        cls.password = os.environ.get("FNOS_PASSWORD")
        if not cls.password:
            raise unittest.SkipTest("FNOS_PASSWORD is required")

    def _login(self):
        async def run():
            async with FnOSClient(self.url) as client:
                return (await client.login(self.user, self.password)).token
        return asyncio.run(run())

    def test_store_and_installed_lists(self):
        client = AppCenterClient(self._login(), self.url)
        store = client.list_apps(limit=1)
        self.assertGreater(store["total"], 0)
        installed = client.installed()
        self.assertIsInstance(installed.get("list"), list)
        self.assertIsInstance(client.installed_base_info(), list)
        volume = client.last_used_volume()
        self.assertIn("volumeID", volume)


if __name__ == "__main__":
    unittest.main()