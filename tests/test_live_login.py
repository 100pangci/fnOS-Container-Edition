# SPDX-License-Identifier: MPL-2.0
"""Opt-in live login test against a running fnOS container.

Skipped unless all three variables are set::

    FNOS_URL=http://127.0.0.1:5666
    FNOS_USER=<account>
    FNOS_PASSWORD=<account password>

Never commit the password.  For ad-hoc runs use the ``fnos-client`` CLI with
``--password-file`` instead of an environment variable.
"""

import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fnos_client import FnOSClient  # noqa: E402

URL = os.environ.get("FNOS_URL", "")
USER = os.environ.get("FNOS_USER", "")
PASSWORD = os.environ.get("FNOS_PASSWORD", "")


@unittest.skipUnless(
    URL and USER and PASSWORD,
    "set FNOS_URL/FNOS_USER/FNOS_PASSWORD to run the live fnOS login test",
)
class LiveLoginTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = FnOSClient(URL)
        await self.client.connect()
        self.login = await self.client.login(USER, PASSWORD)

    async def asyncTearDown(self):
        await self.client.close()

    async def test_login_returns_session_material(self):
        self.assertTrue(self.login.token)
        self.assertTrue(self.login.secret)
        self.assertEqual(self.login.user, USER)

    async def test_signed_rpc_is_accepted(self):
        response = await self.client.request("user.info")
        self.assertEqual(response.get("result"), "succ")
        self.assertIn("userInfo", response)


if __name__ == "__main__":
    unittest.main()