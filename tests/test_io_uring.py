# SPDX-License-Identifier: MPL-2.0
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fnos_container.io_uring import (  # noqa: E402
    IO_URING_SYSCALLS,
    IoUringError,
    derived_profile,
    ensure_profile,
    probe_upload_service,
)

BASE_PROFILE = {
    "defaultAction": "SCMP_ACT_ERRNO",
    "defaultErrnoRet": 38,
    "archMap": [],
    "syscalls": [
        {"names": ["read", "write"], "action": "SCMP_ACT_ALLOW"},
        {"names": ["mount"], "action": "SCMP_ACT_ERRNO", "errnoRet": 1},
    ],
}

# Real Fedora 45 default profile shape: no io_uring syscall anywhere.
FEDORA_EXCERPT = dict(BASE_PROFILE)


class UploadProbeTests(unittest.TestCase):
    @mock.patch("shutil.which", return_value="podman")
    @mock.patch("fnos_container.io_uring._run")
    def test_inactive_service_still_reads_error(self, run, which):
        run.side_effect = [
            mock.Mock(returncode=3, stdout="failed", stderr=""),
            mock.Mock(returncode=1),
            mock.Mock(stdout="io_uring_setup failed: Operation not permitted"),
        ]
        info = probe_upload_service("podman", "fnos")
        self.assertFalse(info["active"])
        self.assertFalse(info["socket"])
        self.assertTrue(info["io_uring_error"])


class DerivedProfileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)
        self.source = self.tmp / "default.json"
        self.source.write_text(json.dumps(FEDORA_EXCERPT))

    def test_io_uring_is_added_while_every_default_rule_is_kept(self):
        target = derived_profile(self.source, self.tmp / "derived.json")
        data = json.loads(target.read_text())
        self.assertEqual(data["defaultAction"], "SCMP_ACT_ERRNO")
        self.assertEqual(data["defaultErrnoRet"], 38)
        # Existing rules preserved verbatim, in order.
        self.assertEqual(data["syscalls"][:2], FEDORA_EXCERPT["syscalls"])
        last = data["syscalls"][-1]
        self.assertEqual(last["action"], "SCMP_ACT_ALLOW")
        self.assertEqual(last["names"], IO_URING_SYSCALLS)

    def test_unconfined_is_never_generated(self):
        target = derived_profile(self.source, self.tmp / "derived.json")
        text = target.read_text()
        self.assertNotIn("SCMP_ACT_UNCONFINED", text)
        self.assertNotIn('"SCMP_ACT_ALLOW"\n  ],\n  "syscalls": []', text)

    def test_existing_io_uring_rules_are_left_untouched(self):
        source = self.tmp / "future.json"
        source.write_text(json.dumps({
            "defaultAction": "SCMP_ACT_ERRNO",
            "syscalls": [{"names": ["io_uring_setup"], "action": "SCMP_ACT_ALLOW"}],
        }))
        target = derived_profile(source, self.tmp / "derived2.json")
        # Nothing appended: the runtime already allows it.
        self.assertEqual(target, source)

    def test_invalid_profile_is_an_error(self):
        bad = self.tmp / "bad.json"
        bad.write_text("{not json")
        with self.assertRaises(IoUringError):
            derived_profile(bad, self.tmp / "out.json")

    def test_ensure_profile_without_runtime_profile_returns_none(self):
        with mock.patch("fnos_container.io_uring.default_seccomp_profile",
                        return_value=None):
            self.assertIsNone(ensure_profile("podman", self.tmp))

    def test_ensure_profile_caches_in_data_dir(self):
        with mock.patch("fnos_container.io_uring.default_seccomp_profile",
                        return_value=self.source):
            first = ensure_profile("podman", self.tmp)
            self.assertEqual(first, self.tmp / "seccomp-io_uring.json")
            self.assertTrue(first.is_file())
            second = ensure_profile("podman", self.tmp)
            self.assertEqual(second, first)

    def test_cache_write_is_atomic(self):
        target = self.tmp / "derived.json"
        with mock.patch("fnos_container.io_uring.default_seccomp_profile",
                        return_value=self.source):
            ensure_profile("podman", self.tmp)
        # No stray temporary files remain after a successful write.
        leftovers = [p.name for p in self.tmp.iterdir() if ".tmp." in p.name]
        self.assertEqual(leftovers, [])
        self.assertTrue((self.tmp / "seccomp-io_uring.json").is_file())


if __name__ == "__main__":
    unittest.main()
