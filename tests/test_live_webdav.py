# SPDX-License-Identifier: MPL-2.0
"""Opt-in native WebDAV lifecycle test, entirely inside the test container."""
import json
import os
import subprocess
import textwrap
import unittest

CONTAINER = os.getenv("FNOS_CONTAINER")
SHARE = os.getenv("FNOS_LIVE_DAV_SHARE")
USER = os.getenv("FNOS_USER")
PASSWORD = os.getenv("FNOS_PASSWORD")

PROBE = textwrap.dedent(r"""
    import base64, http.client, json, os, pwd, sys, uuid
    from urllib.parse import quote
    user, password, share = json.load(sys.stdin)
    if not share or "/" in share or share in (".", ".."):
        raise ValueError("expected a single WebDAV share name")
    owner = pwd.getpwnam(user).pw_uid
    name = "fnos-check-" + uuid.uuid4().hex
    path = "/" + quote(share) + "/" + name
    token = base64.b64encode((user + ":" + password).encode()).decode()
    def request(method, suffix, expected, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", 5005, timeout=10)
        try:
            conn.request(method, path + suffix, body, {"Authorization": "Basic " + token})
            response = conn.getresponse()
            data = response.read()
            if response.status not in expected:
                raise RuntimeError(f"{method} {suffix}: HTTP {response.status}")
            return data
        finally:
            conn.close()

    request("MKCOL", "", [201])
    directory = f"/share/home/{owner}/webdav/{share}/{name}"
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if os.fstat(fd).st_uid != owner:
            raise ValueError("unexpected fixture owner")
        request("PUT", "/probe", [201], b"round trip")
        os.fchmod(fd, 0o500)
        try:
            request("DELETE", "/probe", [403, 405])
            if request("GET", "/probe", [200]) != b"round trip":
                raise RuntimeError("content changed after denied delete")
        finally:
            os.fchmod(fd, 0o700)
        request("DELETE", "/probe", [204])
        request("GET", "/probe", [404])
        request("DELETE", "", [204])
        if os.path.lexists(directory):
            raise RuntimeError("deleted directory still present")
    finally:
        os.close(fd)
""")


@unittest.skipUnless(CONTAINER and SHARE and USER and PASSWORD,
                     "set FNOS_LIVE_DAV_SHARE and live credentials on a disposable instance")
class LiveWebDAVTests(unittest.TestCase):
    def test_directory_upload_and_delete(self):
        proc = subprocess.run(
            ["podman", "exec", "-i", CONTAINER, "python3", "-I", "-c", PROBE],
            input=json.dumps([USER, PASSWORD, SHARE]), text=True,
            capture_output=True, timeout=90,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
