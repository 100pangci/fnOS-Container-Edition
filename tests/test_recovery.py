# SPDX-License-Identifier: MPL-2.0
import io
import json
import os
import shutil
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from fnos_container import access_sync, cli, config, offline, recovery


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.src = self.root / 'source'
        self.dest = self.root / 'destination'
        self.backup = self.root / 'backup'
        self.cfg = config.Config(image='test', data_dir=str(self.src / 'data'),
                                 extra_ports=['5005:5005'], volumes=[
                                     dict(mount='/vol1', host_path=str(self.src / 'volume')),
                                     dict(mount='/vol3', host_path=str(self.src / 'readonly'),
                                          read_only=True)])
        for path in recovery.inventory(self.cfg).values():
            path.mkdir(parents=True)
        self.info = dict(Name='fnos', Id='old', Image='image-id',
                         Mounts=[dict(Source=h, Destination=t, RW=True) for h, t, _
                                 in self.cfg.volume_specs()], State=dict(Status='exited',
                                                                         Running=False, ExitCode=0))

    def make_backup(self):
        def write(action, **kwargs):
            if action == 'capture':
                kwargs['archive'].write_bytes(b'layer')
            else:
                for name, _ in kwargs['copies']:
                    name.write_bytes(b'archive')

        with patch.object(recovery, 'container_inspect', return_value=self.info), \
                patch.object(recovery, 'offline', side_effect=write):
            recovery.backup(self.cfg, self.backup)

    def test_verify_and_restore_remaps_every_directory(self):
        self.make_backup()
        self.assertEqual(self.backup.stat().st_mode & 0o077, 0)
        self.assertEqual(recovery.verify(self.backup).image, 'image-id')
        with patch.object(recovery, 'offline') as worker:
            new = config.load(recovery.restore(self.backup, self.dest, None))
        self.assertTrue(new.web_local_only)
        self.assertEqual(new.extra_ports, [])
        self.assertNotEqual(new.container_name, self.cfg.container_name)
        self.assertEqual(new.bridge_volumes(), self.cfg.bridge_volumes())
        for dst, src in worker.call_args.kwargs['copies']:
            self.assertTrue(dst.is_relative_to(self.dest))
            self.assertTrue(src.is_relative_to(self.backup))
        recovery.pending_layer(new).write_bytes(b'changed')
        with self.assertRaises(ValueError):
            recovery.pending_layer(new)

    def test_tampering_aborts_before_creating_destination(self):
        self.make_backup()
        (self.backup / 'vol1.tar').write_bytes(b'x')
        with self.assertRaisesRegex(ValueError, 'vol1.tar'):
            recovery.restore(self.backup, self.dest, None)
        self.assertFalse(self.dest.exists())

    def test_missing_and_unexpected_archives(self):
        self.make_backup()
        path = self.backup / 'manifest.json'
        manifest = json.loads(path.read_text())
        manifest['sha256']['../outside'] = manifest['sha256'].pop('vol1.tar')
        path.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, '清单'):
            recovery.verify(self.backup)

    def test_failed_backup_does_not_publish_manifest(self):
        with patch.object(recovery, 'container_inspect', return_value=self.info), \
                patch.object(recovery, 'offline', side_effect=RuntimeError('interrupted')):
            with self.assertRaises(RuntimeError):
                recovery.backup(self.cfg, self.backup)
        self.assertFalse((self.backup / 'manifest.json').exists())

    def test_refuse_running_abnormal_or_replaced_source(self):
        for changes in [dict(Running=True), dict(ExitCode=137), dict(Status='unknown')]:
            info = dict(self.info, State={**self.info['State'], **changes})
            with patch.object(recovery, 'container_inspect', return_value=info):
                with self.assertRaises(ValueError):
                    recovery.backup(self.cfg, self.backup)
        with patch.object(recovery, 'container_inspect', return_value=self.info):
            with self.assertRaises(ValueError):
                recovery.stopped(self.cfg, 'unexpected')
        self.assertFalse(self.backup.exists())

    def test_never_overwrite_reuse_or_copy_into_source(self):
        self.make_backup()
        for target in (self.src / 'volume/backup', self.cfg.data_path / 'backup'):
            with self.assertRaises(ValueError):
                recovery.check_sources(self.cfg, target)
        for dest, name in [(self.src, None), (self.dest, 'fnos'), (self.backup / 'sub', None)]:
            with self.assertRaises(ValueError):
                recovery.restore(self.backup, dest, name)
        self.assertFalse(self.dest.exists())

    def test_missing_bind_source_not_recreated(self):
        source = self.cfg.data_path / 'postgresql'
        source.rmdir()
        args = SimpleNamespace(runtime='podman', replace=True, wait=1)
        with patch.object(cli, '_load_cfg', return_value=self.cfg), \
                patch.object(cli, 'detect_runtime', return_value='podman'), \
                patch.object(cli, 'container_state', return_value={'exists': True}), \
                patch.object(cli, 'container_inspect', return_value=self.info), \
                patch.object(cli, 'run') as run, patch('builtins.print'):
            with self.assertRaisesRegex(ValueError, '挂载源缺失'):
                cli.cmd_start(args)
            self.assertEqual(cli.cmd_restart(args), 9)
            run.assert_not_called()
        self.assertFalse(source.exists())

    def test_image_change_rejected_before_stop(self):
        with patch.object(cli, 'container_state', return_value={'exists': True}), \
                patch.object(cli, 'container_inspect', return_value=self.info), \
                patch.object(cli, 'image_inspect', return_value={'Id': 'another'}), \
                patch.object(recovery, 'require_local'), patch.object(cli, 'run') as run:
            with self.assertRaisesRegex(ValueError, 'upgrade'):
                cli._start(self.cfg, 'podman', True, 0)
            run.assert_not_called()

    def test_stale_rollback_does_not_stop_current_instance(self):
        args = SimpleNamespace(config=str(self.root / 'config.json'), wait=30)
        previous = dict(id='old', current='replaced', config='/unused')
        (self.root / 'previous.json').write_text(json.dumps(previous))
        with patch.object(cli, '_local_instance', return_value=(self.cfg, self.info)), \
                patch.object(cli, 'run') as run:
            with self.assertRaisesRegex(ValueError, '身份不匹配'):
                cli.cmd_rollback(args)
            run.assert_not_called()

    def test_refuse_uncovered_mounts_and_unpersisted_apps(self):
        self.cfg.media_mounts = [str(self.src / 'legacy') + ':/share']
        with self.assertRaises(ValueError):
            recovery.inventory(self.cfg)
        self.cfg.media_mounts = []
        self.cfg.persist_apps = False
        with self.assertRaises(ValueError):
            recovery.inventory(self.cfg)

    def test_new_managed_root_allows_traversal_under_private_umask(self):
        self.cfg.auto_volume_access = self.cfg.volume_semantics = True
        root = self.src / 'volume'
        root.rmdir()
        mask = os.umask(0o077)
        try:
            with patch.object(cli, '_selinux_mode', return_value='off'), patch('builtins.print'):
                cli._prepare_volume_paths(self.cfg)
                self.assertEqual(root.stat().st_mode & 0o777, 0o711)
                root.chmod(0o700)
                cli._prepare_volume_paths(self.cfg)
                self.assertEqual(root.stat().st_mode & 0o777, 0o700)
        finally:
            os.umask(mask)

    def test_rebind_only_verified_acls(self):
        home = self.src / 'volume' / str(os.getuid())
        home.mkdir(mode=0o700)
        fd = os.open(home, access_sync.DIR)
        try:
            raw = access_sync.read_acl(fd).hex()
        finally:
            os.close(fd)
        state = self.cfg.data_path / 'trim-etc' / access_sync.STATE.name
        path = '/vol1/' + home.name
        state.write_text(json.dumps({path: dict(key=[1, 2], before=raw, after=raw)}))
        params = recovery.acl_params(self.cfg)
        with self.assertRaisesRegex(ValueError, '替换'):
            offline.check_acls(**params)
        offline.check_acls(**params, rebind=True)
        self.assertEqual(json.loads(state.read_text())[path]['key'],
                         [home.stat().st_dev, home.stat().st_ino])
        home.chmod(0o710)
        with self.assertRaisesRegex(ValueError, '不一致'):
            offline.check_acls(**params, rebind=True)
        home.rmdir()
        home.symlink_to(self.src)
        with self.assertRaises(OSError):
            offline.check_acls(**params, rebind=True)

    @unittest.skipUnless(shutil.which('tar'), 'GNU tar required')
    def test_archive_round_trip_preserves_links_modes_and_content(self):
        src = self.src / 'volume'
        (src / 'data').write_bytes(b'payload')
        (src / 'data').chmod(0o600)
        (src / 'link').symlink_to('/vol1/data')
        os.link(src / 'data', src / 'hardlink')
        self.dest.mkdir()
        offline.pack(src, self.root / 'vol.tar', ['.'])
        offline.unpack(self.root / 'vol.tar', self.dest)
        self.assertEqual((self.dest / 'data').read_bytes(), b'payload')
        self.assertEqual(os.readlink(self.dest / 'link'), '/vol1/data')
        self.assertTrue((self.dest / 'hardlink').samefile(self.dest / 'data'))
        self.assertEqual((self.dest / 'data').stat().st_mode & 0o777, 0o600)

    def test_layer_rejects_unknown_paths_and_conflicting_ids(self):
        (self.src / 'etc').mkdir()
        files = {'etc/passwd': b'root:x:0:0::/:/bin/sh\n', 'etc/group': b'root:x:0:\n',
                 'etc/shadow': b'', 'etc/gshadow': b''}
        for name, data in files.items():
            (self.src / name).write_bytes(data)

        def make_layer(extra):
            with tarfile.open(self.backup, 'w') as tar:
                for name, data in {**files, **extra}.items():
                    entry = tarfile.TarInfo(name)
                    entry.mode = 0o600
                    entry.size = len(data)
                    tar.addfile(entry, io.BytesIO(data))

        make_layer({})
        offline.validate_layer(self.backup, self.src)
        for extra in [{'var/apps/../../escape': b''}, {'etc/other': b''},
                      {'etc/group': b'root:x:42:\n'}, {'etc/passwd': b'other:x:0:1::/:/bin/sh\n'}]:
            make_layer(extra)
            with self.assertRaises(ValueError):
                offline.validate_layer(self.backup, self.src)


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.cfg = config.Config(storage_simulation=False, persist_apps=False)
        self.old = dict(Id='old', State=dict(Running=True),
                        MountLabel='system_u:object_r:container_file_t:s0:c10,c20')
        self.events = []

    def launch(self, ready, failure=None):
        def run(cmd, **kwargs):
            self.events.append(cmd)
            if cmd[1] == failure:
                raise RuntimeError('runtime failed')
            return SimpleNamespace(returncode=0, stdout='candidate')

        def wait(*args, **kwargs):
            self.events.append(['web', args[2]])
            return ready

        with patch.object(cli, 'run', side_effect=run), patch.object(cli, '_wait_ready', side_effect=wait), \
                patch.object(recovery, 'stopped'), patch.object(recovery, 'offline') as worker, \
                patch('builtins.print'):
            result = cli._launch(self.cfg, 'podman', ['podman', 'run', '-d', 'image'],
                                 self.old, None, 0, Path('/unused'))
            self.assertEqual(worker.call_args_list[0].args[0], 'capture')
            return result

    def test_default_replace_health_check_precedes_removal(self):
        self.assertEqual(self.launch(True), 0)
        self.assertEqual(self.events[-2:], [['web', 120], ['podman', 'rm', 'old']])
        self.assertIn('label=level:s0:c10,c20', self.events[2])

    def test_incomplete_http_response_is_retried(self):
        response = Mock(status=200)
        handle = unittest.mock.MagicMock()
        handle.__enter__.return_value = response
        with patch.object(cli, '_open_loopback', side_effect=[cli.http.client.BadStatusLine(''), handle]), \
                patch.object(cli.time, 'sleep'), patch('builtins.print'):
            self.assertTrue(cli._wait_ready(self.cfg, 'podman', 5))

    def test_timeout_restores_old_and_removes_only_owned_id(self):
        self.assertEqual(self.launch(False), 6)
        self.assertEqual(self.events[-3:], [['podman', 'rm', 'candidate'],
                                            ['podman', 'rename', 'old', 'fnos'],
                                            ['podman', 'start', 'old']])

    def test_creation_failure_never_removes_unknown_container(self):
        self.old['State']['Running'] = False
        self.assertEqual(self.launch(False, 'create'), 9)
        self.assertFalse(any(e[1] in ('rm', 'start', 'stop') for e in self.events))
        self.assertEqual(self.events[-1], ['podman', 'rename', 'old', 'fnos'])

    def test_failed_upgrade_restarts_original_only_if_previously_running(self):
        args = SimpleNamespace(to='/unused', name='new', wait=90, image='new-image')
        image = dict(Id='new-id', Labels={'org.fnos-container.fnos-version': 'test'})
        self.cfg.persist_apps = True
        for running in (True, False):
            self.old['State']['Running'] = running
            with patch.object(cli, '_local_instance', return_value=(self.cfg, self.old)), \
                    patch.object(cli, 'image_inspect', return_value=image), \
                    patch.object(cli, 'container_inspect', return_value={}), \
                    patch.object(cli, 'container_state', return_value={}), \
                    patch.object(recovery, 'check_sources'), patch.object(cli, 'run'), \
                    patch.object(recovery, 'clone', side_effect=OSError('full')), \
                    patch.object(cli, '_resume') as resume, patch('builtins.print'):
                with self.assertRaises(OSError):
                    cli.cmd_upgrade(args)
                self.assertEqual(resume.called, running)

    def test_missing_app_account_blocks_sync(self):
        with patch.object(access_sync, 'query', side_effect=[[], [{'app_name': 'audio'}]]), \
                patch.object(access_sync.grp, 'getgrnam', return_value=Mock(gr_gid=901)), \
                patch.object(Path, 'is_file', return_value=True), patch.object(Path, 'is_dir', return_value=True), \
                patch.object(Path, 'read_text', return_value='{"username":"audio"}'), \
                patch.object(access_sync.pwd, 'getpwnam', side_effect=KeyError('audio')):
            with self.assertRaises(KeyError):
                access_sync.check_accounts()
