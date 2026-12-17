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




@unittest.skipUnless(URL and os.getenv("FNOS_TEST_USER_A") and os.getenv("FNOS_TEST_USER_B")
                     and os.getenv("FNOS_TEST_PASSWORD_A") and os.getenv("FNOS_TEST_PASSWORD_B"),
                     "set FNOS_TEST_USER_A/B and FNOS_TEST_PASSWORD_A/B for isolation checks")
class LiveIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def test_ordinary_users_cannot_browse_or_upload_to_each_other(self):
        import uuid
        async with FnOSClient(URL) as first, FnOSClient(URL) as second:
            sessions = []
            for client, key in ((first, "A"), (second, "B")):
                login = await client.login(os.environ["FNOS_TEST_USER_" + key],
                                           os.environ["FNOS_TEST_PASSWORD_" + key])
                self.assertFalse(login.admin)
                self.assertIsInstance(login.uid, int)
                sessions.append((client, login.uid))
            self.assertNotEqual(sessions[0][1], sessions[1][1])
            for client, owner in sessions:
                for _, uid in sessions:
                    path = f"vol1/{uid}"
                    responses = [
                        await client.request("file.ls", {"path": path}),
                        await client.request("file.checkUpload", {
                            "path": f"{path}/{uuid.uuid4().hex}.txt", "size": 1, "overwrite": 3}),
                    ]
                    for reply in responses:
                        self.assertEqual(reply.get("result"), "succ" if owner == uid else "fail")


if __name__ == "__main__":
    unittest.main()
