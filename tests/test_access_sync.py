# SPDX-License-Identifier: MPL-2.0
import os
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from fnos_container import access_sync as sync
from fnos_container.config import Config
from fnos_container.volume_compat import stage_shim


def decode(raw):
    return {(tag, uid): bits for tag, bits, uid in struct.iter_unpack("<HHI", raw[4:])}


class AccessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.fd = os.open(self.root, sync.DIR)
        self.addCleanup(os.close, self.fd)

    def test_opt_in_requires_managed_writable_volume(self):
        self.assertFalse(Config().auto_volume_access)
        for value in (True, "false"):
            with self.assertRaises(ValueError):
                Config(auto_volume_access=value).validate()
        cfg = Config(auto_volume_access=True, volume_semantics=True,
                     volumes=[dict(host_path=str(self.root), mount="/vol1")])
        cfg.validate()
        cfg.volumes[0]["read_only"] = True
        with self.assertRaises(ValueError):
            cfg.validate()

    def test_create_once_and_refuse_link(self):
        user = SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid())
        leaf = self.root / "1000"
        # The container runs as root in its own user namespace.
        with patch.object(sync.os, "fstat", return_value=SimpleNamespace(st_uid=0, st_mode=0o700)):
            sync.ensure_home(str(leaf), user)
            self.assertEqual(stat.S_IMODE(leaf.stat().st_mode), 0o700)
            leaf.chmod(0o710)
            sync.ensure_home(str(leaf), user)
            self.assertEqual(stat.S_IMODE(leaf.stat().st_mode), 0o710)
            leaf.rmdir()
            leaf.symlink_to(self.root)
            with self.assertRaises(ValueError):
                sync.ensure_home(str(leaf), user)

    def test_acl_lifecycle(self):
        base = sync.read_acl(self.fd)
        with patch.object(sync, "STATE", self.root / "state"), patch.object(
                sync, "open_dir", side_effect=lambda path: os.dup(self.fd)):
            records = {}
            for bits in (1, 5, 7, 0):
                grants = {"/vol1/1000": {901: bits}}
                self.assertFalse(sync.reconcile(records, grants))
                self.assertFalse(sync.reconcile(records, grants))
                self.assertEqual(decode(sync.read_acl(self.fd))[2, 901], bits)
            self.assertFalse(sync.reconcile(records, {}))
            self.assertEqual(sync.read_acl(self.fd), base)
            self.assertEqual(records, {})

    def test_manual_acl_and_mask_preserved(self):
        base = sync.read_acl(self.fd)
        initial = sync.compose(base, {934: 5})
        with self.assertRaises(ValueError):
            sync.compose(initial, {934: 7})
        self.assertEqual(decode(sync.compose(initial, {935: 1}))[2, 934], 5)
        masked = initial.replace(struct.pack("<HHI", 16, 5, sync.UNDEF),
                                 struct.pack("<HHI", 16, 1, sync.UNDEF))
        with self.assertRaises(ValueError):
            sync.compose(masked, {935: 5})

    def test_acl_external_changes_not_overwritten(self):
        with patch.object(sync, "STATE", self.root / "state"), patch.object(
                sync, "open_dir", side_effect=lambda path: os.dup(self.fd)):
            records = {}
            self.assertFalse(sync.reconcile(records, {"/vol1/1000": {901: 5}}))
            os.fchmod(self.fd, 0o710)
            manual = sync.read_acl(self.fd)
            self.assertTrue(sync.reconcile(records, {}))
            self.assertEqual(sync.read_acl(self.fd), manual)

    def test_grants_require_matching_app_home_and_path(self):
        rows = [dict(uid=901, app_name="trim.music", path="/vol1/1000/" + sub, perm=perm)
                for sub, perm in [("yes/music", 4), ("blocked", 0), ("write", 6),
                                  ("../escape", 6), (".@#local/trash", 6)]]
        rows.append(dict(uid=901, app_name="trim.music", path="/vol2/1000/private", perm=6))
        with patch.object(sync, "query", return_value=rows), \
             patch.object(sync.grp, "getgrnam", return_value=SimpleNamespace(gr_gid=900)), \
             patch.object(sync.pwd, "getpwuid",
                          return_value=SimpleNamespace(pw_gid=900, pw_name="trim.music")), \
             patch.object(Path, "read_text", return_value='{"username":"trim.music"}'), \
             patch.object(sync, "open_dir", side_effect=lambda path: os.dup(self.fd)):
            self.assertEqual(sync.grants({"/vol1/1000": True}), {
                "/vol1/1000": {901: 1}, "/vol1/1000/yes": {901: 1},
                "/vol1/1000/yes/music": {901: 5}, "/vol1/1000/write": {901: 7},
                "/vol1/1000/blocked": {901: 0},
            })
            with patch.object(Path, "read_text", return_value='{"username":"different"}'):
                self.assertEqual(sync.grants({"/vol1/1000": True}), {})

    def test_incompatible_candidate_never_replaces_preload(self):
        def run(cmd, **kwargs):
            if "python3" in cmd:
                raise subprocess.CalledProcessError(1, cmd)
        execute = Mock(side_effect=run)
        with self.assertRaises(subprocess.CalledProcessError):
            stage_shim(execute, "podman", "test", "built.so", "/lib/test.so")
        self.assertFalse(any("mv" in c.args[0] for c in execute.call_args_list))
        self.assertIn("rm", execute.call_args.args[0])
