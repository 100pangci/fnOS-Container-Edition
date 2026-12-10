# SPDX-License-Identifier: MPL-2.0
"""Tests for the permission access shim and its installer."""

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fnos_container import perm_compat  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
SHIM_SOURCE = REPO_ROOT / "src" / "compat" / "perm_access.c"


def _compiler():
    for name in ("cc", "gcc", "clang"):
        path = shutil.which(name)
        if path:
            return path
    return None


class PermShimSelfTest(unittest.TestCase):
    def test_shim_source_self_tests(self):
        compiler = _compiler()
        if not compiler or not SHIM_SOURCE.is_file():
            self.skipTest("C compiler or shim source not available")
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / "perm_access_test"
            proc = subprocess.run(
                [
                    compiler,
                    "-DFNOS_PERM_SELFTEST",
                    "-O2",
                    "-Wall",
                    "-Wextra",
                    "-o",
                    str(binary),
                    str(SHIM_SOURCE),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            run = subprocess.run([str(binary)], capture_output=True, text=True, check=False)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(run.stdout.strip(), "ok")

    def test_build_shared_object(self):
        if not _compiler():
            self.skipTest("C compiler not available")
        with tempfile.TemporaryDirectory() as tmp:
            out = perm_compat.build_perm_shim(Path(tmp) / perm_compat.PERM_SHIM_NAME)
            self.assertTrue(out.is_file())
            self.assertGreater(out.stat().st_size, 4096)

    def test_default_services_cover_uploader(self):
        self.assertIn("trim_main.service", perm_compat.DEFAULT_SERVICES)
        self.assertIn("trim_upload.service", perm_compat.DEFAULT_SERVICES)


class EnsurePermShimTests(unittest.TestCase):
    ACTIVE = {"exists": True, "active": True, "enabled": "enabled"}

    def test_ensure_is_a_noop_when_already_loaded(self):
        status = {
            "shim_installed": True,
            "dropin_installed": True,
            "loaded_in_process": True,
            "up_to_date": True,
            "service_state": "active",
        }
        with mock.patch.object(perm_compat, "detect_runtime", return_value="podman"), \
             mock.patch.object(perm_compat, "_require_container"), \
             mock.patch.object(perm_compat, "install_global_preload",
                               return_value={"changed": False}), \
             mock.patch.object(perm_compat, "_unit_state", return_value=self.ACTIVE), \
             mock.patch.object(perm_compat, "wait_for_service", return_value=True), \
             mock.patch.object(perm_compat, "perm_shim_status", return_value=status), \
             mock.patch.object(perm_compat, "install_perm_shim") as installer:
            info = perm_compat.ensure_perm_shim(
                "fnos-test", services=("trim_main.service",)
            )
        installer.assert_not_called()
        self.assertEqual(info["action"], "already-loaded")
        self.assertTrue(info["loaded_in_process"])

    def test_ensure_installs_when_missing_and_verifies_load(self):
        missing = {
            "shim_installed": False,
            "dropin_installed": False,
            "loaded_in_process": False,
            "service_state": "active",
        }
        loaded = dict(missing, shim_installed=True, dropin_installed=True,
                      loaded_in_process=True)
        with mock.patch.object(perm_compat, "detect_runtime", return_value="podman"), \
             mock.patch.object(perm_compat, "_require_container"), \
             mock.patch.object(perm_compat, "install_global_preload",
                               return_value={"changed": False}), \
             mock.patch.object(perm_compat, "_unit_state", return_value=self.ACTIVE), \
             mock.patch.object(perm_compat, "wait_for_service", return_value=True), \
             mock.patch.object(perm_compat, "perm_shim_status",
                               side_effect=[missing, loaded]), \
             mock.patch.object(perm_compat, "install_perm_shim") as installer:
            info = perm_compat.ensure_perm_shim(
                "fnos-test", services=("trim_main.service",)
            )
        installer.assert_called_once()
        self.assertEqual(info["action"], "installed")
        self.assertTrue(info["loaded_in_process"])

    def test_ensure_fails_when_shim_not_loaded(self):
        missing = {
            "shim_installed": False,
            "dropin_installed": False,
            "loaded_in_process": False,
            "service_state": "active",
        }
        with mock.patch.object(perm_compat, "detect_runtime", return_value="podman"), \
             mock.patch.object(perm_compat, "_require_container"), \
             mock.patch.object(perm_compat, "install_global_preload",
                               return_value={"changed": False}), \
             mock.patch.object(perm_compat, "_unit_state", return_value=self.ACTIVE), \
             mock.patch.object(perm_compat, "wait_for_service", return_value=True), \
             mock.patch.object(perm_compat, "perm_shim_status", return_value=missing), \
             mock.patch.object(perm_compat, "install_perm_shim"):
            with self.assertRaises(perm_compat.RuntimeError):
                perm_compat.ensure_perm_shim(
                    "fnos-test", services=("trim_main.service",)
                )

    def test_ensure_skips_units_that_do_not_exist(self):
        with mock.patch.object(perm_compat, "detect_runtime", return_value="podman"), \
             mock.patch.object(perm_compat, "_require_container"), \
             mock.patch.object(perm_compat, "install_global_preload",
                               return_value={"changed": False}), \
             mock.patch.object(perm_compat, "_unit_state",
                               return_value={"exists": False, "active": False,
                                             "enabled": ""}), \
             mock.patch.object(perm_compat, "install_perm_shim") as installer:
            info = perm_compat.ensure_perm_shim(
                "fnos-test", services=("no_such_unit.service",)
            )
        installer.assert_not_called()
        self.assertEqual(info["services"]["no_such_unit.service"]["action"], "missing")
        self.assertFalse(info["loaded_in_process"])

    def test_ensure_never_starts_an_inactive_unit(self):
        with mock.patch.object(perm_compat, "detect_runtime", return_value="podman"), \
             mock.patch.object(perm_compat, "_require_container"), \
             mock.patch.object(perm_compat, "install_global_preload",
                               return_value={"changed": False}), \
             mock.patch.object(perm_compat, "_unit_state",
                               return_value={"exists": True, "active": False,
                                             "enabled": "static"}), \
             mock.patch.object(perm_compat, "perm_shim_status",
                               return_value={"shim_installed": True}), \
             mock.patch.object(perm_compat, "install_perm_shim") as installer:
            info = perm_compat.ensure_perm_shim(
                "fnos-test", services=("sysrestore.service",)
            )
        installer.assert_called_once()
        self.assertFalse(installer.call_args.kwargs["restart"])
        self.assertEqual(
            info["services"]["sysrestore.service"]["action"], "configured-inactive"
        )


class GlobalPreloadTests(unittest.TestCase):
    SHIM = "/usr/local/lib/fnos-container/perm_access.so"
    VOLUME = "/usr/local/lib/fnos-container/volume_semantics.so"

    def _run_ok(self, cmd, check=True, capture=True, input_text=None):
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def test_install_preserves_foreign_entries_and_deduplicates(self):
        with mock.patch.object(perm_compat, "detect_runtime", return_value="podman"), \
             mock.patch.object(perm_compat, "_require_container"), \
             mock.patch.object(perm_compat, "_read_global_preload",
                               return_value=["/opt/other.so", self.SHIM]), \
             mock.patch.object(perm_compat, "_write_global_preload") as writer, \
             mock.patch.object(perm_compat, "run", side_effect=self._run_ok):
            info = perm_compat.install_global_preload("fnos-test")
        self.assertTrue(info["changed"])
        self.assertEqual(
            info["entries"], [self.SHIM, self.VOLUME, "/opt/other.so"]
        )
        writer.assert_called_once()

    def test_install_is_a_noop_when_already_configured(self):
        with mock.patch.object(perm_compat, "detect_runtime", return_value="podman"), \
             mock.patch.object(perm_compat, "_require_container"), \
             mock.patch.object(perm_compat, "_read_global_preload",
                               return_value=[self.SHIM, self.VOLUME]), \
             mock.patch.object(perm_compat, "_write_global_preload") as writer, \
             mock.patch.object(perm_compat, "run", side_effect=self._run_ok):
            info = perm_compat.install_global_preload("fnos-test")
        self.assertFalse(info["changed"])
        writer.assert_not_called()

    def test_uninstall_removes_only_the_named_shim(self):
        with mock.patch.object(perm_compat, "detect_runtime", return_value="podman"), \
             mock.patch.object(perm_compat, "_require_container"), \
             mock.patch.object(perm_compat, "_read_global_preload",
                               return_value=[self.SHIM, self.VOLUME, "/opt/other.so"]), \
             mock.patch.object(perm_compat, "_write_global_preload") as writer, \
             mock.patch.object(perm_compat, "run", side_effect=self._run_ok):
            info = perm_compat.uninstall_global_preload("fnos-test")
        self.assertEqual(info["entries"], [self.VOLUME, "/opt/other.so"])
        self.assertEqual(info["removed"], [self.SHIM])
        writer.assert_called_once()


class PermInstallerTests(unittest.TestCase):
    def test_install_writes_merged_preload_and_restarts_one_service(self):
        calls = []

        def fake_run(cmd, check=True, capture=True, input_text=None):
            calls.append((list(cmd), input_text))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with tempfile.TemporaryDirectory() as tmp:
            shim = Path(tmp) / perm_compat.PERM_SHIM_NAME
            shim.write_bytes(b"not-a-real-so")
            with mock.patch.object(perm_compat, "detect_runtime", return_value="podman"), \
                 mock.patch.object(perm_compat, "_require_container"), \
                 mock.patch.object(perm_compat, "run", side_effect=fake_run):
                info = perm_compat.install_perm_shim(
                    "fnos-test", shim=shim, restart=True
                )

        self.assertEqual(info["service"], "trim_main.service")
        self.assertEqual(info["shim"], "/usr/local/lib/fnos-container/perm_access.so")
        joined = [" ".join(c) for c, _ in calls]
        self.assertTrue(any("cp" in line and "fnos-test:" in line for line in joined))
        self.assertTrue(any("systemctl restart trim_main.service" in line for line in joined))
        dropin_writes = [text for cmd, text in calls if "-c" in cmd and text]
        self.assertTrue(any(
            "Environment=LD_PRELOAD=/usr/local/lib/fnos-container/perm_access.so"
            ":/usr/local/lib/fnos-container/volume_semantics.so" in text
            for text in dropin_writes
        ))
        self.assertTrue(any(text.startswith("custom:") for text in dropin_writes))

    def test_install_rejects_unsafe_service_name(self):
        with self.assertRaises(perm_compat.RuntimeError):
            perm_compat.install_perm_shim("fnos-test", service="../evil")

    def test_uninstall_removes_dropins_for_each_service(self):
        calls = []

        def fake_run(cmd, check=True, capture=True, input_text=None):
            calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(perm_compat, "detect_runtime", return_value="podman"), \
             mock.patch.object(perm_compat, "_require_container"), \
             mock.patch.object(perm_compat, "_unit_state",
                               return_value={"exists": True, "active": True,
                                             "enabled": "enabled"}), \
             mock.patch.object(perm_compat, "run", side_effect=fake_run):
            perm_compat.uninstall_perm_shim(
                "fnos-test",
                services=("trim_main.service", "trim_upload.service"),
                restart=True,
                remove_shim=True,
            )

        joined = [" ".join(c) for c in calls]
        self.assertFalse(any("50-fnos-perm-access.conf" in line for line in joined))
        self.assertTrue(any("60-fnos-perm-access.conf" in line and "rm -f" in line
                            for line in joined))
        self.assertTrue(any("systemctl restart trim_upload.service" in line
                            for line in joined))
        self.assertTrue(any(
            "rm -f /usr/local/lib/fnos-container/perm_access.so" in line
            for line in joined
        ))


if __name__ == "__main__":
    unittest.main()
