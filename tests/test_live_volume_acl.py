# SPDX-License-Identifier: MPL-2.0
"""Opt-in application account and cross-user checks on a fresh /vol1 fixture."""
import os
import subprocess
import unittest

CONTAINER = os.getenv("FNOS_CONTAINER")
ACCOUNT = os.getenv("FNOS_LIVE_ACL_ACCOUNT")

# Run within the target mount namespace and SELinux domain. Use a private
# directory and change ACLs on a new file only. No changes to real user ACLs.
PROBE = r"""
import errno
import os
import pathlib
import pwd
import struct
import sys
import tempfile

account = pwd.getpwnam(sys.argv[1])
if account.pw_uid in (0, 1000):
    raise ValueError("choose a non-root application account distinct from UID 1000")

def check(path, uid, gid, allowed):
    pid = os.fork()
    if pid == 0:
        try:
            os.setgroups([])
            os.setgid(gid)
            os.setuid(uid)
            for flags in (os.O_RDONLY, os.O_WRONLY):
                try:
                    fd = os.open(path, flags)
                except PermissionError as exc:
                    if allowed or exc.errno != errno.EACCES:
                        raise
                else:
                    os.close(fd)
                    if not allowed:
                        raise RuntimeError(f"unexpected access for uid={uid}, flags={flags}")
        except BaseException:
            import traceback
            traceback.print_exc()
            os._exit(1)
        os._exit(0)
    if os.waitpid(pid, 0)[1]:
        raise RuntimeError(f"incorrect access for uid={uid}, allowed={allowed}")

mounts = pathlib.Path("/proc/self/mountinfo").read_text().splitlines()
if not any(line.split()[4] == "/vol1" for line in mounts):
    raise RuntimeError("expected a mounted /vol1")
with tempfile.TemporaryDirectory(prefix=".fnos-acl-", dir="/vol1") as directory:
    os.chmod(directory, 0o711)
    path = pathlib.Path(directory) / "track.wav"
    path.write_bytes(b"ACL test")
    os.chown(path, 1000, 1000)
    os.chmod(path, 0o600)
    uid, gid = account.pw_uid, account.pw_gid
    check(path, 1000, 1000, True)
    check(path, uid, gid, False)
    # Linux POSIX ACL xattr v2. No external setfacl package required.
    undef = 0xffffffff
    entries = [(1, 6, undef), (2, 6, uid), (4, 0, undef),
               (16, 6, undef), (32, 0, undef)]
    acl = struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *e) for e in entries)
    os.setxattr(path, "system.posix_acl_access", acl)
    check(path, uid, gid, True)
    check(path, 1001 if uid != 1001 else 1002, 1000, False)
    os.removexattr(path, "system.posix_acl_access")
    check(path, uid, gid, False)
    check(path, 1000, 1000, True)
"""


@unittest.skipUnless(CONTAINER and ACCOUNT, "set FNOS_CONTAINER and FNOS_LIVE_ACL_ACCOUNT")
class LiveVolumeAclTests(unittest.TestCase):
    def test_grant_and_revoke(self):
        result = subprocess.run(
            ["podman", "exec", CONTAINER, "python3", "-I", "-c", PROBE, ACCOUNT],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
