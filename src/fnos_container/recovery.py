# SPDX-License-Identifier: MPL-2.0
"""Local Podman cold backups, side-by-side restores and upgrade copies."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
from dataclasses import replace
from pathlib import Path

from . import config
from .runtime import container_inspect, run


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as source:
        for chunk in iter(lambda: source.read(4 * 1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def require_local(runtime):
    if runtime != 'podman' or os.environ.get('CONTAINER_HOST') or os.environ.get('CONTAINER_CONNECTION'):
        raise ValueError('离线复制需要本机 Podman 和本机用户命名空间')


def offline(action, **params):
    run(['podman', 'unshare', sys.executable, '-I', str(Path(__file__).with_name('offline.py')),
         action], input_text=json.dumps(params, default=str))


def stopped(cfg, expected_id=None):
    info = container_inspect('podman', cfg.container_name)
    state = info.get('State', {})
    if (info.get('Name', '').lstrip('/') != cfg.container_name or not info.get('Id') or
            (expected_id and expected_id != info['Id']) or state.get('Running') or
            state.get('Status') not in ('exited', 'stopped') or state.get('ExitCode') != 0):
        raise ValueError('需要正常停止的原容器，请先确认容器身份并正常关机')
    return info


def inventory(cfg):
    """Return known archive names only, never paths supplied by a manifest."""
    cfg.validate()
    if (cfg.storage_mode != 'none' or cfg.persist_docker or cfg.fuse_remote_mount or
            not all((cfg.persist_postgres, cfg.persist_trim_etc, cfg.persist_trim_var,
                     cfg.persist_apps)) or any(not config.VOLUME_MOUNT_RE.fullmatch(
                         cfg._parse_legacy_media(spec)[1]) for spec in cfg.media_mounts)):
        raise ValueError('完整备份需要持久化数据库、trim-etc、trim-var 和应用，仅支持本机 /volN 目录卷')
    result = {f'data-{sub}.tar': cfg.data_path / sub
              for enabled, sub, _ in cfg.persist_entries() if enabled}
    for volume in cfg.volume_mounts():
        result[volume.mount[1:] + '.tar'] = Path(volume.host_path)
    return result


def check_destination(cfg, dest):
    target = dest.resolve()
    if ':' in str(target) or target.is_relative_to(cfg.data_path.resolve()) or any(
            target.is_relative_to(Path(v.host_path).resolve()) for v in cfg.volume_mounts()):
        raise ValueError('输出路径不能包含冒号或位于原实例数据目录和卷中')


def check_sources(cfg, dest):
    check_destination(cfg, dest)
    sources = list(inventory(cfg).values())
    for i, source in enumerate(sources):
        if not source.is_absolute() or source.is_symlink() or not source.is_dir():
            raise ValueError(f'源目录不存在或不是独立目录 {source}')
        source = source.resolve()
        if str(source) in config.RESERVED_HOST_ROOTS:
            raise ValueError(f'输出与源目录冲突或源目录受保护 {source}')
        for other in sources[:i]:
            if source.is_relative_to(other.resolve()) or other.resolve().is_relative_to(source):
                raise ValueError('不支持嵌套的源目录')


def acl_params(cfg):
    return dict(etc=cfg.data_path / 'trim-etc',
                volumes={v.mount: v.host_path for v in cfg.volume_mounts()})


def fresh_directory(dest):
    if dest.is_symlink() or dest.exists():
        raise ValueError(f'目标必须是尚不存在的新目录 {dest}')
    dest.mkdir(mode=0o700, parents=True, exist_ok=False)


def backup(cfg, dest):
    info = stopped(cfg)
    check_sources(cfg, dest)
    fresh_directory(dest)
    files = inventory(cfg)
    config.save(replace(cfg, image=info['Image'], runtime='podman'), dest / 'config.json').chmod(0o600)
    offline('capture', cid=info['Id'], archive=dest / 'system.tar')
    offline('backup', copies=[(dest / name, path) for name, path in files.items()], **acl_params(cfg))
    latest = stopped(cfg, info['Id'])
    if info['State'].get('StartedAt') != latest['State'].get('StartedAt'):
        raise ValueError('复制期间容器发生过启动')
    hashes = {name: sha256_file(dest / name) for name in ['config.json', 'system.tar', *files]}
    # Publish the manifest only after all copies succeeded.
    tmp = dest / 'manifest.tmp'
    tmp.write_text(json.dumps({'version': 1, 'sha256': hashes}, indent=2))
    tmp.replace(dest / 'manifest.json')


def verify(src):
    path = src / 'manifest.json'
    if path.is_symlink() or not path.is_file():
        raise ValueError('备份缺少有效清单，可能尚未完成')
    manifest = json.loads(path.read_text())
    if not isinstance(manifest, dict) or manifest.get('version') != 1:
        raise ValueError('不支持的备份格式')
    hashes = manifest.get('sha256')
    if not isinstance(hashes, dict) or 'config.json' not in hashes:
        raise ValueError('缺少配置校验值')

    def check(name):
        path = src / name
        if path.is_symlink() or not path.is_file() or sha256_file(path) != hashes[name]:
            raise ValueError(f'备份校验失败 {name}')

    check('config.json')
    cfg = config.load(src / 'config.json')
    if set(hashes) != {'config.json', 'system.tar', *inventory(cfg)}:
        raise ValueError('备份文件清单不完整或含未知文件')
    for name in hashes.keys() - {'config.json'}:
        check(name)
    return cfg


def relocated(cfg, dest, name, image):
    volumes = [dict(host_path=str(dest / v.mount[1:]), mount=v.mount, name=v.name,
                    uuid=v.uuid, read_only=v.read_only, relabel=v.relabel, disk_type=v.disk_type)
               for v in cfg.volume_mounts()]
    new = replace(cfg, data_dir=str(dest / 'data'), volumes=volumes, media_mounts=[],
                  container_name=name, image=image, runtime='podman')
    if new.container_name == cfg.container_name:
        raise ValueError('副本必须使用独立的容器名')
    new.validate()
    return new


def pending_path(cfg):
    return cfg.data_path / '.fnos-recovery'


def stage_layer(cfg, *, src=None, cid=None):
    pending = pending_path(cfg)
    fresh_directory(pending)
    archive = pending / 'system.tar'
    if src is not None:
        shutil.copyfile(src / 'system.tar', archive)
        archive.chmod(0o600)
    else:
        offline('capture', cid=cid, archive=archive)
    (pending / 'sha256').write_text(sha256_file(archive))


def pending_layer(cfg):
    pending = pending_path(cfg)
    if not pending.exists() and not pending.is_symlink():
        return None
    archive = pending / 'system.tar'
    if (pending.is_symlink() or pending.stat().st_uid != os.getuid() or
            pending.stat().st_mode & 0o077 or archive.is_symlink() or
            not archive.is_file() or sha256_file(archive) != (pending / 'sha256').read_text()):
        raise ValueError('待恢复的账户和应用快照损坏或权限不安全')
    return archive


def restore(src, dest, name):
    cfg = verify(src)
    check_destination(cfg, dest)
    if dest.resolve().is_relative_to(src.resolve()):
        raise ValueError('不能恢复到备份目录中')
    new = relocated(cfg, dest, name or cfg.container_name + '-restored', cfg.image)
    # Restoring a backup must never expose the old service ports implicitly.
    new.web_local_only = True
    new.extra_ports = []
    fresh_directory(dest)
    offline('restore', copies=[(path, src / key) for key, path in inventory(new).items()],
            **acl_params(new))
    stage_layer(new, src=src)
    return config.save(new, dest / 'config.json')


def clone(cfg, dest, name, image, cid):
    """Copy the stopped instance for an upgrade. Original mounts stay untouched."""
    old = stopped(cfg, cid)
    check_sources(cfg, dest)
    new = relocated(cfg, dest, name, image)
    sources = inventory(cfg)
    fresh_directory(dest)
    offline('clone', copies=[(path, sources[key]) for key, path in inventory(new).items()],
            **acl_params(new), **{'old_' + k: v for k, v in acl_params(cfg).items()})
    stage_layer(new, cid=cid)
    if stopped(cfg, cid)['State'].get('StartedAt') != old['State'].get('StartedAt'):
        raise ValueError('复制期间原容器发生过启动')
    return config.save(new, dest / 'config.json')


def private_level(info):
    # A replacement using :Z must not invalidate the old instance's MCS label.
    label = info.get('MountLabel') or ''
    level = label.split(':', 3)[-1]
    return level if re.fullmatch(r's0:c\d+(?:,c\d+)*', level) else None
