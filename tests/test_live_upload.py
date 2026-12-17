# SPDX-License-Identifier: MPL-2.0
"""Opt-in live upload test against a running fnOS container.

Skipped unless ``FNOS_URL``/``FNOS_USER``/``FNOS_PASSWORD`` are set.  The
round-trip test additionally needs ``FNOS_CONTAINER`` (a running container
whose fnOS services load the permission shim) because the upload signature is
produced with the container's own ``libntoken.so``.

The test creates one uniquely named file below ``/vol1/1000``, verifies the
``file.checkUpload`` RPC and the final on-disk SHA-256 after a
``Trim-Overwrite: 3`` upload, then removes the file.  Never commit the
password.
"""

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import unittest
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fnos_client import FnOSClient  # noqa: E402

URL = os.environ.get("FNOS_URL", "")
USER = os.environ.get("FNOS_USER", "")
PASSWORD = os.environ.get("FNOS_PASSWORD", "")
CONTAINER = os.environ.get("FNOS_CONTAINER", "")
HOST_VOL = os.environ.get("FNOS_HOST_VOL", "")

PROBE = r"""
import base64, ctypes, hashlib, hmac, json, os, socket, sys

req = json.load(sys.stdin)
tok = base64.b64decode(req["token"])
lib = ctypes.CDLL("/usr/trim/lib/libntoken.so")
load = getattr(lib, "_Z13load_trim_keyv")
load.restype = ctypes.c_void_p
dec = getattr(lib, "_Z11aes_decryptPKhiS0_S0_Ph")
dec.restype = ctypes.c_int
dec.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p,
                ctypes.c_char_p, ctypes.c_char_p]
out = ctypes.create_string_buffer(32)
dec(tok[16:32], 16, ctypes.c_void_p(load()), tok[:16], out)
key = out.raw[:15] + b"o"

path = req["path"]
content = req["content"].encode()
sig = base64.b64encode(hmac.new(key, path.encode(), hashlib.sha256).digest()).decode()
boundary = "----live" + os.urandom(6).hex()
body = (
    f"--{boundary}\r\nContent-Disposition: form-data; name=\"trim-upload-file\"; "
    f"filename=\"{path.rsplit('/', 1)[-1]}\"\r\nContent-Type: application/octet-stream\r\n\r\n"
).encode() + content + f"\r\n--{boundary}--\r\n".encode()
head = (
    f"POST /upload HTTP/1.1\r\nHost: localhost\r\n"
    f"Content-Type: multipart/form-data; boundary={boundary}\r\n"
    f"Content-Length: {len(body)}\r\n"
    f"Trim-Path: {path}\r\nTrim-Token: {req['token']}\r\nTrim-Sign: {sig}\r\n"
    f"Trim-From: 0\r\nTrim-Overwrite: 3\r\nTrim-Mtim: {int(__import__('time').time())}\r\n\r\n"
).encode()
sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
sock.settimeout(60)
sock.connect("/run/trim_upload_srv.socket")
sock.sendall(head + body)
resp = b""
while b"\r\n\r\n" not in resp:
    chunk = sock.recv(4096)
    if not chunk:
        break
    resp += chunk
sock.close()
print(resp.split(b"\r\n", 1)[0].decode("utf-8", "replace"))
"""


@unittest.skipUnless(
    URL and USER and PASSWORD,
    "set FNOS_URL/FNOS_USER/FNOS_PASSWORD to run the live fnOS upload test",
)
class LiveUploadTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = FnOSClient(URL)
        await self.client.connect()
        self.login = await self.client.login(USER, PASSWORD)

    async def asyncTearDown(self):
        await self.client.close()

    async def test_check_upload_is_accepted(self):
        response = await self.client.request(
            "file.checkUpload",
            {"path": "vol1/1000/.fnos-live-check.txt", "size": 1, "overwrite": 3},
        )
        self.assertEqual(response.get("result"), "succ", response)
        self.assertTrue(response.get("uploadName"))

    def _podman(self, *args, input_text=None, timeout=120):
        return subprocess.run(
            ["podman", "exec", "-i", CONTAINER, *args],
            input=input_text,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )

    @unittest.skipUnless(
        CONTAINER and os.getenv("FNOS_LIVE_FILES") == "1",
        "set FNOS_LIVE_FILES=1 on a disposable fnOS instance",
    )
    async def test_signed_file_lifecycle(self):
        # File tasks respond with a task ID before completing. Verify actual
        # contents at every step, including restoration from the mirrored path.
        root = "vol1/1000/"
        name = "fnos-live-" + uuid.uuid4().hex
        folder = root + name
        trash = root + ".@#local/trash/" + name
        payload = "文件操作 " + name
        digest = hashlib.sha256(payload.encode()).hexdigest()

        async def call(method, **params):
            reply = await self.client.request("file." + method, params)
            self.assertTrue(reply.get("result") == "succ" or reply.get("taskId"), reply)

        async def verify(path):
            for _ in range(30):
                proc = await asyncio.to_thread(self._podman, "sha256sum", "/" + path)
                if proc.returncode == 0 and proc.stdout.split()[0] == digest:
                    return
                await asyncio.sleep(0.2)
            self.fail(f"missing or incorrect content at {path}")

        await call("mkdir", path=folder)
        try:
            await call("mkdir", path=folder + "/copy")
            record = {"token": self.login.token, "path": folder + "/a.txt",
                      "content": payload}
            proc = await asyncio.to_thread(self._podman, "python3", "-I", "-c",
                                           PROBE, input_text=json.dumps(record))
            self.assertIn("200 OK", proc.stdout)
            await verify(record["path"])
            await call("rename", path=record["path"], newName="b.txt")
            original = folder + "/b.txt"
            await verify(original)
            await call("cp", files=[original], pathTo=folder + "/copy",
                       overwrite=1, details=True)
            copied = folder + "/copy/b.txt"
            await verify(copied)
            await verify(original)
            await call("rename", path=copied, newName="c.txt")
            await call("mv", files=[folder + "/copy/c.txt"], pathTo=folder,
                       overwrite=1, details=True)
            moved = folder + "/c.txt"
            await verify(moved)
            await call("rm", files=[moved], moveToTrashbin=True)
            await verify(trash + "/c.txt")
            self.assertEqual(self._podman("test", "!", "-e", "/" + moved).returncode, 0)
            await call("trash.restore", files=[trash + "/c.txt"])
            await verify(moved)
        finally:
            # Never clear the user's trash. Only remove our UUID fixture.
            for path in (folder, trash):
                if self._podman("test", "-e", "/" + path).returncode == 0:
                    await call("rm", files=[path], moveToTrashbin=False)
                    for _ in range(30):
                        if self._podman("test", "!", "-e", "/" + path).returncode == 0:
                            break
                        await asyncio.sleep(0.2)
                    else:
                        self.fail(f"fixture cleanup failed for {path}")

    @unittest.skipUnless(
        CONTAINER,
        "set FNOS_CONTAINER to run the live upload round-trip",
    )
    async def test_upload_roundtrip_sha256(self):
        name = f"fnos-live-{uuid.uuid4().hex}.txt"
        rel = f"vol1/1000/{name}"
        container_path = f"/vol1/1000/{name}"
        content = f"live upload {uuid.uuid4().hex}\n"
        digest = hashlib.sha256(content.encode()).hexdigest()
        try:
            proc = self._podman(
                "python3", "-I", "-c", PROBE,
                input_text=json.dumps({"token": self.login.token,
                                       "path": rel, "content": content}),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("200 OK", proc.stdout, proc.stdout)

            stat = self._podman("stat", "-c", "%s", container_path)
            self.assertEqual(stat.returncode, 0, stat.stderr)
            self.assertEqual(int(stat.stdout.strip()), len(content.encode()))
            checksum = self._podman("sha256sum", container_path)
            self.assertEqual(checksum.returncode, 0, checksum.stderr)
            self.assertEqual(checksum.stdout.split()[0], digest)

            if HOST_VOL:
                host_path = Path(HOST_VOL) / "1000" / name
                try:
                    data = host_path.read_bytes()
                except (FileNotFoundError, PermissionError):
                    pass
                else:
                    self.assertEqual(hashlib.sha256(data).hexdigest(), digest)
                    self.assertTrue(host_path.is_file())
        finally:
            self._podman("rm", "-f", container_path)


if __name__ == "__main__":
    unittest.main()
