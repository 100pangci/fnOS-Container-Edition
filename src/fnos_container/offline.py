# SPDX-License-Identifier: MPL-2.0
"""Offline operations run by local Podman in its own UID/GID namespace."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tarfile
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

if __name__ == "__main__":
    # Invoked as python -I /absolute/path/offline.py. Never import from the cwd.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import access_sync
else:
    from . import access_sync


# These are deployment state outside the bind mounts. In particular, /var/apps
# contains real files as well as links into /usr/local/apps and /volN.
ACCOUNTS = ("etc/passwd", "etc/group", "etc/shadow", "etc/gshadow")
FILES = ACCOUNTS + ("etc/passwd_uid_curr", "etc/subuid", "etc/subgid", "etc/device_id",
                    "etc/samba/smb.custom.conf", "var/lib/samba/private/passdb.tdb",
                    "var/lib/samba/private/secrets.tdb")
TREES = ("var/apps", "var/apps_ui", "usr/data", "etc/samba/users")
TAR = ["tar", "--numeric-owner", "--acls", "--xattrs", "--xattrs-include=user.*"]


@contextmanager
def mounted(cid, expected):
    info = json.loads(subprocess.check_output(["podman", "container", "inspect", cid]))[0]
    if info["Id"] != cid or info["State"]["Status"] not in expected or info["State"]["Running"]:
        raise ValueError("容器身份或离线状态已改变")
    root = Path(subprocess.check_output(["podman", "mount", cid], text=True).strip())
    try:
        if not root.is_absolute() or root == Path("/") or not root.is_dir():
            raise ValueError("无效的容器根目录")
        yield root
    finally:
        subprocess.run(["podman", "unmount", cid], stdout=subprocess.DEVNULL, check=True)


def layer_paths(root):
    paths = []
    for name in FILES + TREES:
        path = root / name
        if path.resolve() != path:
            raise ValueError(f"容器状态路径含符号链接 {name}")
        if not path.exists() and name not in ACCOUNTS:
            continue
        if not (path.is_file() if name in FILES else path.is_dir()):
            raise ValueError(f"容器状态路径缺失或类型异常 {name}")
        paths.append(name)
    return paths


def identities(lines, *, users):
    result = {}
    for line in lines:
        if not line.strip():
            continue
        parts = line.rstrip().split(b':')
        if len(parts) != (7 if users else 4) or not parts[0] or parts[0] in result:
            raise ValueError('账户或组文件记录格式异常')
        numbers = tuple(int(s) for s in parts[2:4 if users else 3])
        if numbers[0] == 0 and parts[0] != b'root':
            raise ValueError('拒绝额外的 UID/GID 0 记录')
        result[parts[0]] = numbers
    return result


def validate_layer(archive, root):
    """Do not replace a new image's system accounts with an incompatible set."""
    layer_paths(root)
    seen = {}
    with tarfile.open(archive, 'r:') as tar:
        for entry in tar:
            name = entry.name
            path = PurePosixPath(name)
            if (name in seen or '..' in path.parts or str(path) != name or
                    not (name in FILES or any(path.is_relative_to(t) for t in TREES))):
                raise ValueError(f"非预期的容器状态路径 {name}")
            if (not (entry.isfile() or entry.isdir() or entry.issym() or entry.islnk()) or
                    (name in TREES and not entry.isdir()) or
                    (entry.islnk() and (entry.linkname not in seen or not seen[entry.linkname].isfile()
                                        or entry.linkname in FILES)) or
                    any(str(parent) in seen and not seen[str(parent)].isdir() for parent in path.parents)):
                raise ValueError(f'容器状态归档包含无效链接或特殊文件 {name}')
            seen[name] = entry
            if name in FILES and (not entry.isfile() or entry.uid != 0 or entry.mode & 0o022):
                raise ValueError(f"容器状态文件类型或权限异常 {name}")
            if name in ("etc/shadow", "etc/gshadow") and entry.mode & 0o007:
                raise ValueError(f"凭据文件权限异常 {name}")
            if name in ("etc/passwd", "etc/group"):
                users = name == 'etc/passwd'
                source = identities(tar.extractfile(entry), users=users)
                base = identities((root / name).read_bytes().splitlines(), users=users)
                if any(source.get(key) != value for key, value in base.items()):
                    raise ValueError(f"新镜像系统账号或 UID/GID 有变化，拒绝覆盖 {name}")
    if not set(ACCOUNTS).issubset(seen):
        raise ValueError("容器账号快照不完整")


def check_acls(etc, volumes, rebind=False):
    """Only a verified copy may change inode numbers in the ACL journal."""
    state = Path(etc) / access_sync.STATE.name
    if state.is_symlink():
        raise ValueError("ACL 记录不能是符号链接")
    if not state.exists():
        return
    records = json.loads(state.read_text())
    for path, record in records.items():
        mount = '/' + path.split('/')[1]
        fd = access_sync.open_dir(path, volume_root=volumes[mount])
        try:
            st = os.fstat(fd)
            key = [st.st_dev, st.st_ino]
            if not rebind and record['key'] != key:
                raise ValueError(f"ACL 目录已被替换 {path}")
            if access_sync.read_acl(fd).hex() not in (record['before'], record['after']):
                raise ValueError(f"ACL 与同步记录不一致 {path}")
            record['key'] = key
        finally:
            os.close(fd)
    if rebind and records:
        access_sync.save(records, state=state)


def pack(root, archive, names):
    subprocess.run(TAR + ["--create", "--sparse", "--file", str(archive),
                          "--directory", str(root), "--", *names], check=True)


def unpack(archive, root):
    subprocess.run(TAR + ["--extract", "--same-owner", "--same-permissions",
                          "--file", str(archive), "--directory", str(root)], check=True)


def main(action, params):
    os.umask(0o077)
    os.environ.pop('TAR_OPTIONS', None)
    archive = params.get('archive')
    if action == 'capture':
        with mounted(params['cid'], ('exited', 'stopped')) as root:
            pack(root, archive, layer_paths(root))
    elif action == 'install':
        with mounted(params['cid'], ('created', 'configured')) as root:
            validate_layer(archive, root)
            unpack(archive, root)
    elif action == 'backup':
        check_acls(params['etc'], params['volumes'])
        for target, source in params['copies']:
            pack(source, target, ['.'])
    elif action in ('restore', 'clone'):
        if action == 'clone':
            check_acls(params['old_etc'], params['old_volumes'])
        for target, source in params['copies']:
            Path(target).mkdir(parents=True, exist_ok=False)
            if action == 'restore':
                unpack(source, target)
            else:
                subprocess.run(['cp', '-a', '--reflink=auto', '--no-preserve=context',
                                '--', source + '/.', target], check=True)
        check_acls(params['etc'], params['volumes'], rebind=True)
    else:
        raise ValueError('未知的离线操作')


if __name__ == '__main__':
    try:
        main(sys.argv[1], json.load(sys.stdin))
    except (ValueError, OSError, KeyError, IndexError, TypeError, subprocess.SubprocessError,
            tarfile.TarError) as exc:
        sys.exit(f"离线操作失败 {exc}")
