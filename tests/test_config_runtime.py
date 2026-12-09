# SPDX-License-Identifier: MPL-2.0
"""Tests for configuration and container argument construction."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fnos_container.config import Config  # noqa: E402
from fnos_container.rootfs import RootfsInfo, build_manifest  # noqa: E402
from fnos_container.runtime import RunSpec, build_run_args  # noqa: E402


class ConfigTests(unittest.TestCase):
    def test_default_volumes(self):
        cfg = Config(data_dir="/tmp/fnos-test")
        specs = cfg.volume_specs()
        targets = {container for _, container, _ in specs}
        self.assertIn("/var/lib/postgresql", targets)
        self.assertIn("/usr/trim/etc", targets)
        self.assertIn("/usr/trim/var", targets)
        self.assertIn("/usr/trim/logs", targets)
        self.assertIn("/usr/local/apps", targets)
        self.assertTrue(all(relabel for _, _, relabel in specs))

    def test_persist_apps_can_be_disabled(self):
        cfg = Config(data_dir="/tmp/fnos-test", persist_apps=False)
        targets = {container for _, container, _ in cfg.volume_specs()}
        self.assertNotIn("/usr/local/apps", targets)

    def test_media_mount(self):
        cfg = Config(data_dir="/tmp/fnos-test",
                     media_mounts=["/srv/media:/vol01"])
        specs = cfg.volume_specs()
        self.assertIn(("/srv/media", "/vol01", True), specs)

    def test_invalid_media_mount(self):
        cfg = Config(data_dir="/tmp/fnos-test", media_mounts=["/srv/media"])
        with self.assertRaises(ValueError):
            cfg.volume_specs()

    def test_storage_simulation_defaults_on(self):
        cfg = Config(data_dir="/tmp/fnos-test")
        self.assertTrue(cfg.storage_simulation)
        self.assertEqual(cfg.simulation_port, 5668)
        self.assertEqual(cfg.simulation_volume_mount, "/vol1")

    def test_storage_mode_defaults_to_none(self):
        cfg = Config(data_dir="/tmp/fnos-test")
        self.assertEqual(cfg.storage_mode, "none")
        self.assertEqual(cfg.storage_devices(), ([], []))

    def test_loop_storage_requires_loop_device(self):
        cfg = Config(data_dir="/tmp/fnos-test", storage_mode="loop",
                     loop_allow_sys_admin=True)
        with self.assertRaises(ValueError):
            cfg.storage_devices()

    def test_loop_storage_rejects_host_disks(self):
        for device in ("/dev/sda", "/dev/nvme0n1", "/dev/loop", "/dev/loopX"):
            cfg = Config(data_dir="/tmp/fnos-test", storage_mode="loop",
                         loop_device=device, loop_allow_sys_admin=True)
            with self.assertRaises(ValueError):
                cfg.storage_devices()

    def test_loop_storage_requires_explicit_sys_admin(self):
        cfg = Config(data_dir="/tmp/fnos-test", storage_mode="loop",
                     loop_device="/dev/loop12")
        with self.assertRaises(ValueError):
            cfg.storage_devices()

    def test_loop_storage_returns_device_and_capability(self):
        cfg = Config(data_dir="/tmp/fnos-test", storage_mode="loop",
                     loop_device="/dev/loop12", loop_allow_sys_admin=True)
        self.assertEqual(cfg.storage_devices(), (["/dev/loop12"], ["SYS_ADMIN"]))

    def test_fuse_remote_mount_defaults_off(self):
        cfg = Config(data_dir="/tmp/fnos-test")
        self.assertFalse(cfg.fuse_remote_mount)
        self.assertEqual(cfg.remote_mount_devices(), ([], []))

    def test_fuse_remote_mount_returns_device_and_capability(self):
        cfg = Config(data_dir="/tmp/fnos-test", fuse_remote_mount=True)
        self.assertEqual(cfg.remote_mount_devices(), (["/dev/fuse"], ["SYS_ADMIN"]))

    def test_fuse_remote_mount_requires_boolean(self):
        cfg = Config(data_dir="/tmp/fnos-test", fuse_remote_mount="yes")
        with self.assertRaises(ValueError):
            cfg.remote_mount_devices()


class RuntimeArgsTests(unittest.TestCase):
    def _spec(self, volumes=None, devices=None, cap_add=None):
        return RunSpec(
            runtime="podman",
            name="fnos",
            image="localhost/fnos-rootfs:test",
            hostname="fnos",
            http_port=5666,
            https_port=5667,
            extra_ports=[],
            volumes=volumes or [],
            environment={"container": "podman"},
            ulimit_core_zero=True,
            devices=devices or [],
            cap_add=cap_add or [],
        )

    def test_no_privileged_or_host_socket(self):
        args = build_run_args(self._spec())
        self.assertNotIn("--privileged", args)
        self.assertNotIn("--pid=host", args)
        self.assertFalse(any("podman.sock" in a for a in args))
        self.assertFalse(any("docker.sock" in a for a in args))

    def test_default_has_no_devices_or_extra_capabilities(self):
        args = build_run_args(self._spec())
        self.assertNotIn("--device", args)
        self.assertNotIn("--cap-add", args)

    def test_opt_in_loop_device_and_capability(self):
        args = build_run_args(self._spec(devices=["/dev/loop12"], cap_add=["SYS_ADMIN"]))
        self.assertIn("--device", args)
        self.assertIn("/dev/loop12", args)
        self.assertIn("--cap-add", args)
        self.assertIn("SYS_ADMIN", args)
        self.assertNotIn("--privileged", args)

    def test_systemd_and_core_limit(self):
        args = build_run_args(self._spec())
        self.assertIn("--systemd=always", args)
        self.assertIn("core=0:0", args)

    def test_ports_and_volumes(self):
        spec = self._spec(volumes=[("/data/etc", "/usr/trim/etc", True)])
        args = build_run_args(spec)
        self.assertIn("5666:5666", args)
        self.assertIn("5667:5667", args)
        self.assertIn("/data/etc:/usr/trim/etc:Z", args)

    def test_http_port_can_target_simulation_bridge(self):
        spec = self._spec()
        spec.container_http_port = 5668
        args = build_run_args(spec)
        self.assertIn("5666:5668", args)
        self.assertIn("5667:5667", args)

    def test_environment(self):
        args = build_run_args(self._spec())
        self.assertIn("container=podman", args)


class ManifestTests(unittest.TestCase):
    def test_image_metadata_is_recorded(self):
        info = RootfsInfo(trim_version="1.2.1000", architecture="x86_64",
                          kernel_release="6.x-test", entry_count=3,
                          unpacked_size=1024, fstab_has_trimafs=True)
        iso_info = {"volume_id": "TRIM install", "payload_path": "trimfs.tgz",
                    "payload_size": 99, "trimfs_size": 100}
        manifest = build_manifest(
            Path("/tmp/fnos.iso"), "a" * 64, "b" * 64, iso_info, info,
            {"stage": 1}, {"tag": "localhost/fnos:test", "id": "sha256:" + "c" * 64},
        )
        self.assertEqual(manifest["source_image"]["sha256"], "a" * 64)
        self.assertEqual(manifest["payload"]["sha256"], "b" * 64)
        self.assertEqual(manifest["image"]["id"], "sha256:" + "c" * 64)
        self.assertEqual(manifest["patches"]["stage"], 1)


if __name__ == "__main__":
    unittest.main()
