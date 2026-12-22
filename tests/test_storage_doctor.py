# SPDX-License-Identifier: MPL-2.0
"""Read-only diagnostics for bind mounts and local integration deployments."""
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fnos_container import cli
from fnos_container.cli import _check_mount_labels, _mount_mismatches
from fnos_container.config import Config
from fnos_container.runtime import RunSpec, build_run_args


class StorageDoctorTests(unittest.TestCase):
    def setUp(self):
        self.info = {"MountLabel": "system_u:object_r:container_file_t:s0:c12,c34"}
        self.cfg = Mock(container_name="fnos", web_local_only=False)
        self.cfg.volume_specs.return_value = [("/tmp/example", "/vol1", "Z")]
        self.add = Mock()

    @patch("os.getxattr")
    def test_private_label_compares_full_mcs(self, read):
        for categories, ok in (("c12,c34", True), ("c12,c35", False)):
            read.return_value = (
                f"unconfined_u:object_r:container_file_t:s0:{categories}\0".encode())
            _check_mount_labels(self.info, self.cfg.volume_specs(), self.add)
            self.assertEqual(self.add.call_args.args[1], ok)

    @patch("os.getxattr")
    def test_shared_and_manual_labels(self, read):
        read.return_value = b"system_u:object_r:container_file_t:s0"
        _check_mount_labels(self.info, [("/a", "/vol1", "z,ro"),
                                       ("/b", "/vol2", "ro")], self.add)
        read.assert_called_once_with("/a", "security.selinux")
        self.assertTrue(self.add.call_args.args[1])

    @patch("os.getxattr", side_effect=PermissionError("denied"))
    def test_unreadable_label_is_reported(self, read):
        _check_mount_labels(self.info, self.cfg.volume_specs(), self.add)
        self.add.assert_called_once_with("SELinux /vol1", False, "denied")

    @patch("fnos_container.cli.container_inspect")
    def test_actual_access_mode(self, inspect):
        mount = {"Source": "/tmp/example", "Destination": "/vol1"}
        inspect.return_value = {"Mounts": [mount]}
        for options in ("Z", "Z,ro"):
            self.cfg.volume_specs.return_value = [("/tmp/example", "/vol1", options)]
            for rw in (True, False):
                mount["RW"] = rw
                self.assertEqual(bool(_mount_mismatches("podman", self.cfg)),
                                 rw == ("ro" in options))

    def test_loopback_only(self):
        with self.assertRaises(ValueError):
            Config(web_local_only="false").validate()
        spec = RunSpec("podman", "test", "image", "test", 5666, 5667, [], [], {},
                       container_http_port=5668, web_local_only=True)
        args = build_run_args(spec)
        self.assertIn("127.0.0.1:5666:5668", args)
        self.assertIn("127.0.0.1:5667:5667", args)

    @patch("fnos_container.cli.container_inspect")
    def test_restart_detects_exposed_web(self, inspect):
        self.cfg.web_local_only = True
        self.cfg.http_port, self.cfg.https_port = 5666, 5667
        self.cfg.volume_specs.return_value = []
        bindings = {f"{p}/tcp": [{"HostPort": str(p), "HostIp": "127.0.0.1"}]
                    for p in (5666, 5667)}
        inspect.return_value = {"HostConfig": {"PortBindings": bindings}}
        self.assertFalse(_mount_mismatches("podman", self.cfg))
        bindings["5667/tcp"][0]["HostIp"] = ""
        self.assertTrue(_mount_mismatches("podman", self.cfg))

class StartupTests(unittest.TestCase):
    @patch("builtins.print")
    @patch.object(cli, "_open_loopback")
    def test_browser_origin_matches_cloud_callback_without_changing_probe(self, probe, output):
        cfg = Config(http_port=15666, https_port=15667, web_local_only=True)
        probe.return_value.__enter__.return_value.status = 200
        self.assertTrue(cli._wait_ready(cfg, "podman", 5))
        self.assertEqual(probe.call_args.args[0], "http://127.0.0.1:15666/")
        output.assert_called_once_with("Web 已就绪: http://localhost:15666/")

    @patch("builtins.print")
    @patch.object(cli, "run")
    @patch.object(cli, "ensure_io_uring_profile", return_value=None)
    @patch.object(cli, "_seed_data_dirs", return_value=True)
    @patch.object(cli, "container_state", return_value={"exists": False})
    @patch.object(cli, "_preflight_start", return_value=([], []))
    @patch.object(cli, "detect_runtime", return_value="podman")
    @patch.object(cli, "_load_cfg")
    def test_start_with_default_io_uring(self, load, detect, preflight, state,
                                         seed, profile, run, output):
        cfg = Config(storage_simulation=False, web_local_only=True)
        load.return_value = cfg
        run.return_value.stdout = "test"
        self.assertEqual(cli.cmd_start(Mock(wait=0)), 0)
        profile.assert_called_once_with("podman", cfg.data_path)
        self.assertIn("127.0.0.1:5666:5666", run.call_args.args[0])
        output.assert_any_call("本机 Web 入口: http://localhost:5666/")

    @patch("builtins.print")
    @patch.object(cli, "install_perm_shim", return_value={})
    def test_install_permission_shim(self, install, output):
        args = Mock(kind="perm", no_restart=True, shim=None)
        self.assertEqual(cli.cmd_compat_install(args), 0)
        self.assertFalse(install.call_args.kwargs["restart"])


class LocalConfigTests(unittest.TestCase):
    def test_local_volume_requires_empty_directory_and_new_config(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "config.json"
            volume = root / "volume"
            volume.mkdir()
            sentinel = volume / "existing"
            sentinel.touch()
            args = ["init", "--config", str(path), "--local-volume", str(volume)]
            with patch("builtins.print"):
                self.assertNotEqual(cli.main(args), 0)
                self.assertFalse(path.exists())
                sentinel.unlink()
                self.assertEqual(cli.main(args), 0)
                cfg = cli.cfgmod.load(path)
                self.assertTrue(cfg.web_local_only)
                self.assertTrue(cfg.volume_semantics)
                self.assertTrue(cfg.auto_volume_access)
                self.assertEqual(cfg.volume_mounts()[0].mount_options(), "Z")
                self.assertNotEqual(cli.main(args), 0)
