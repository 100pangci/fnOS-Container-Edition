# SPDX-License-Identifier: MPL-2.0
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fnos_container import prepare_volume as pv
from fnos_container import runtime


class PrepareVolumeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.dest = self.root / "1000"
        self.args = (tmp.name, "1", "4ffe45ff-8a03-5cb7-a37e-c0fd8bc168cd", "test", "tester")
        for target, value in [
            ("mountinfo", [f"1 2 3 4 {tmp.name} rw"]),
            ("pwd.getpwnam", Mock(pw_uid=1000, pw_gid=1001)),
            ("os.fchown", None), ("register", None), ("registered", False),
        ]:
            context = patch("fnos_container.prepare_volume." + target, return_value=value)
            setattr(self, target.split(".")[-1], context.start())
            self.addCleanup(context.stop)

    def test_create_private_directory(self):
        pv.prepare(*self.args)
        self.assertEqual(self.dest.stat().st_mode & 0o777, 0o700)
        self.fchown.assert_called_once()
        self.register.assert_called_once_with(1, self.args[2], "test")

    def test_symlink_is_never_adopted(self):
        self.dest.symlink_to(self.root)
        with self.assertRaises(ValueError):
            pv.prepare(*self.args)
        self.register.assert_not_called()
        self.fchown.assert_not_called()

    def test_mount_required(self):
        self.mountinfo.return_value = []
        with self.assertRaises(ValueError):
            pv.prepare(*self.args)
        self.assertFalse(self.dest.exists())

    def test_metadata_conflict_precedes_mkdir(self):
        self.registered.side_effect = ValueError("conflict")
        with self.assertRaises(ValueError):
            pv.prepare(*self.args)
        self.assertFalse(self.dest.exists())

    def test_no_duplicate_registration(self):
        self.registered.return_value = True
        pv.prepare(*self.args)
        self.register.assert_not_called()

    def test_system_user_rejected(self):
        self.getpwnam.return_value.pw_uid = 0
        with self.assertRaises(ValueError):
            pv.prepare(*self.args)
        self.register.assert_not_called()


class SeedTests(unittest.TestCase):
    @patch.object(runtime, "run")
    def test_missing_apps_is_optional_but_database_is_required(self, run):
        with tempfile.TemporaryDirectory() as tmp:
            def isolated(cmd, **kwargs):
                script = cmd[-1].replace("/usr/local/apps", tmp + "/apps")
                script = script.replace("/var/lib/postgresql", tmp + "/pg")
                return subprocess.run(["sh", "-c", script.replace("/seed-target", tmp)],
                                      capture_output=True)
            run.side_effect = isolated
            self.assertTrue(runtime.seed_volume("podman", "img", "/usr/local/apps", tmp))
            self.assertFalse(runtime.seed_volume("podman", "img", "/var/lib/postgresql", tmp))
