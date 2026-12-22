# SPDX-License-Identifier: MPL-2.0
"""Exercise a disposable instance only. No login or existing deployment needed."""
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from fnos_container import cli, config
from fnos_container.runtime import container_inspect, run

IMAGE = os.environ.get('FNOS_LIVE_RECOVERY_IMAGE')
SETUP = r'''
groupadd --system fncheckapp
useradd --system -M -g AppUsers -G fncheckapp,OfficialAppUsers -s /usr/sbin/nologin fncheckapp
useradd -M -u 1029 -g Users -s /usr/sbin/nologin fncheckuser
mkdir -p /usr/local/apps/@appcenter/fncheck /var/apps/fncheck/config /var/apps_ui /vol1/1029/check /vol1/1029/managed
ln -s /usr/local/apps/@appcenter/fncheck /var/apps/fncheck/target
ln -s /var/apps/fncheck/target /var/apps_ui/fncheck
echo '{"username":"fncheckapp"}' > /var/apps/fncheck/config/privilege
echo 'appname=fncheck' > /var/apps/fncheck/manifest
echo sample > /var/apps/fncheck/target/canary
echo content > /vol1/1029/check/test
chown -R fncheckuser:Users /vol1/1029
chmod 700 /vol1/1029 /vol1/1029/check /vol1/1029/managed
setfacl -m u:fncheckapp:--x /vol1/1029
setfacl -m u:fncheckapp:r-x /vol1/1029/check
runuser -u postgres -- psql -XAt -v ON_ERROR_STOP=1 -d trim -c \
    'INSERT INTO public.users(uid) VALUES (1029);'
runuser -u postgres -- psql -XAt -v ON_ERROR_STOP=1 -v uid="$(id -u fncheckapp)" -d appcenter <<'SQL'
BEGIN;
INSERT INTO public.app(app_name,is_stop,is_uninstall,is_docker,status)
    VALUES ('fncheck',true,true,false,'running') RETURNING id AS appid \gset
INSERT INTO public.app_authorization_path(app_id,path) VALUES (:appid,'/vol1/1029/managed');
INSERT INTO public.authorization_path(path,user_group_id,perm,type)
    VALUES ('/vol1/1029/managed',:uid,4,'appuser');
COMMIT;
SQL
'''
CHECK = r'''
id fncheckapp
id fncheckuser
test "$(runuser -u postgres -- psql -XAt -d trim -c 'SELECT uid FROM public.users WHERE uid=1029')" = 1029
test "$(cat /var/apps_ui/fncheck/canary)" = sample
test "$(runuser -u fncheckapp -- cat /vol1/1029/check/test)" = content
if runuser -u fncheckapp -- test -w /vol1/1029/check; then exit 9; fi
runuser -u fncheckapp -- test -r /vol1/1029/managed
if runuser -u fncheckapp -- test -w /vol1/1029/managed; then exit 9; fi
stat -c '%u %g %a' /etc/shadow /etc/passwd /var/apps/fncheck/config/privilege
systemctl is-active fnos-volume-access.service
python3 -I /usr/local/lib/fnos-container/access_sync.py --check-accounts | grep -F '独立应用账户 1'
test "$(runuser -u fncheckuser -- cat /vol2/原有资料.txt)" = '挂载前的文件'
test "$(runuser -u fncheckuser -- cat '/vol2/测试 子目录/sample.txt')" = 'nested'
python3 -I -c 'import os; assert os.statvfs("/vol2").f_flag & os.ST_RDONLY'
'''


@unittest.skipUnless(IMAGE, 'set FNOS_LIVE_RECOVERY_IMAGE to a local fnOS Podman image')
class LiveRecoveryTests(unittest.TestCase):
    def test_cold_restore_replace_and_upgrade(self):
        root = Path(tempfile.mkdtemp(prefix='fnos-recovery-'))
        self.addCleanup(subprocess.run, ['podman', 'unshare', 'rm', '-rf', '--', str(root)], check=True)
        # Ordinary host files, present before the first container exists. No
        # fnOS-specific directory layout, upload or change of ownership.
        existing = root / 'existing'
        nested = existing / '测试 子目录'
        nested.mkdir(parents=True)
        for folder in (existing, nested):
            folder.chmod(0o755)
        for file, content in ((existing / '原有资料.txt', '挂载前的文件'), (nested / 'sample.txt', 'nested')):
            file.write_text(content, encoding='utf-8')
            file.chmod(0o644)

        def snapshot():
            files = {}
            for item in existing.rglob('*'):
                st = item.stat()
                files[item.name] = (st.st_ino, st.st_uid, st.st_gid, st.st_mode, st.st_mtime_ns,
                                    item.read_bytes() if item.is_file() else None)
            return files

        before = snapshot()
        name = 'fnos-recovery-' + uuid.uuid4().hex[:12]
        for suffix in ('', '-restored', '-upgrade'):
            self.addCleanup(run, ['podman', 'rm', '-f', '--ignore', name + suffix])
        with socket.socket() as http, socket.socket() as https:
            for sock in (http, https):
                sock.bind(('127.0.0.1', 0))
            cfg = config.Config(container_name=name, image=IMAGE, data_dir=str(root / 'data'),
                                http_port=http.getsockname()[1], https_port=https.getsockname()[1],
                                web_local_only=True, volume_semantics=True, auto_volume_access=True,
                                runtime='podman', volumes=[
                                    dict(host_path=str(root / 'vol1'), mount='/vol1', relabel='private'),
                                    dict(host_path=str(existing), mount='/vol2', read_only=True, relabel='private'),
                                ])
        path = config.save(cfg, root / 'config.json')

        def command(action, *args, conf=path):
            self.assertEqual(cli.main([action, '--config', str(conf), *map(str, args)]), 0)

        def execute(script, suffix=''):
            return run(['podman', 'exec', name + suffix, 'sh', '-ec', script]).stdout

        command('start', '--wait', 120)
        execute(SETUP)
        for _ in range(30):
            if not run(['podman', 'exec', name, 'test', '-f',
                        '/usr/trim/etc/fnos-container-access.json'], check=False).returncode:
                break
            time.sleep(1)
        initial = execute(CHECK)
        old = container_inspect('podman', name)
        with patch.object(cli, '_wait_ready', return_value=False):
            self.assertEqual(cli.main(['start', '--config', str(path), '--replace']), 6)
        self.assertEqual(container_inspect('podman', name)['Id'], old['Id'])
        self.assertTrue(cli._wait_ready(cfg, 'podman', 120, check_services=True))
        self.assertEqual(execute(CHECK), initial)
        command('start', '--replace')
        self.assertNotEqual(container_inspect('podman', name)['Id'], old['Id'])
        self.assertEqual(execute(CHECK), initial)
        command('stop', '--timeout', 45)
        command('backup', '--output', root / 'backup')
        self.assertEqual(cli.main(['restore', str(root / 'backup'), '--to', str(root / 'restore')]), 0)
        restored = root / 'restore/config.json'
        command('start', conf=restored)
        self.assertEqual(execute(CHECK, '-restored'), initial)
        execute('systemctl stop fnos-volume-access.service\n'
                'python3 -I /usr/local/lib/fnos-container/access_sync.py --clear\n'
                'if runuser -u fncheckapp -- test -r /vol1/1029/managed; then exit 9; fi\n'
                'runuser -u fncheckapp -- test -r /vol1/1029/check', '-restored')
        command('stop', conf=restored)
        command('upgrade', '--image', IMAGE, '--to', root / 'upgrade')
        self.assertEqual(execute(CHECK, '-upgrade'), initial)
        execute('touch /vol1/only-in-upgrade', '-upgrade')
        command('rollback', conf=root / 'upgrade/config.json')
        execute('test ! -e /vol1/only-in-upgrade')
        self.assertEqual(execute(CHECK), initial)
        self.assertEqual(snapshot(), before)
