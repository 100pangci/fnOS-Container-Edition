# SPDX-License-Identifier: MPL-2.0
"""Container-side directory and POSIX ACL reconciliation for opted-in volumes."""
import errno
import grp
import json
import os
import pwd
import re
import socket
import stat
import struct
import subprocess
import sys
from pathlib import Path
from uuid import UUID

BASE = Path("/usr/local/lib/fnos-container")
STATE = Path("/usr/trim/etc/fnos-container-access.json")
ACL = "system.posix_acl_access"
DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
UNDEF = 0xffffffff


def query(database, sql):
    proc = subprocess.run(
        ["psql", "-XAt", "-v", "ON_ERROR_STOP=1", "-d", database,
         "-c", "SELECT row_to_json(s) FROM (" + sql + ") s"],
        user="postgres", group="postgres", extra_groups=[], timeout=10,
        capture_output=True, text=True, check=True,
    )
    return [json.loads(line) for line in proc.stdout.splitlines()]


def check_accounts():
    """Read-only cross-check before allowing the worker to reconcile grants."""
    users = query('trim', 'SELECT uid FROM public.users WHERE uid >= 1000 AND uid <> 65534')
    group = grp.getgrnam('Users').gr_gid
    for row in users:
        if pwd.getpwuid(row['uid']).pw_gid != group:
            raise ValueError(f"用户 UID {row['uid']} 的主组不匹配")
    # 1.2.1202 sets is_uninstall even on running official store apps.
    apps = query('appcenter', """SELECT app_name FROM public.app
        WHERE is_docker IS NOT TRUE AND status IS DISTINCT FROM 'uninstalled'""")
    app_group = grp.getgrnam('AppUsers').gr_gid
    count = 0
    for row in apps:
        name = row['app_name']
        if not re.fullmatch(r'[A-Za-z0-9][\w.-]*', name):
            raise ValueError('应用名称异常')
        root = Path('/var/apps') / name
        if not (root / 'manifest').is_file() or not (root / 'target').is_dir():
            raise ValueError(f'已安装应用缺少清单或目标目录 {name}')
        privilege = root / 'config/privilege'
        if privilege.is_file():
            user = json.loads(privilege.read_text()).get('username')
            if user and user != 'root':
                if pwd.getpwnam(user).pw_gid != app_group:
                    raise ValueError(f'应用账户主组不匹配 {name}')
                count += 1
    return f'用户 {len(users)}，应用 {len(apps)}，独立应用账户 {count}'


def targets(volumes):
    """Use native users, per-volume exclusions and the actual mounted UUID."""
    mounts = {line.split()[4] for line in Path("/proc/self/mountinfo").read_text().splitlines()}
    for vol in volumes:
        root = vol["mount"]
        if vol["readOnly"] or root not in mounts or root != f"/vol{vol['id']}":
            continue
        st = os.lstat(root)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid or st.st_mode & 0o022:
            raise ValueError(f"unsafe volume root: {root}")
        if os.statvfs(root).f_flag & os.ST_RDONLY:
            raise ValueError(f"read-only volume root: {root}")
        # The metadata pair uniquely identifies a container-managed volume.
        # Never overwrite or silently adopt a different native record.
        volume_uuid = str(UUID(vol["uuid"]))
        vid = int(vol["id"])
        found = query("trim", f"SELECT id, uuid FROM public.mount WHERE id={vid} OR uuid='{volume_uuid}'")
        if not found:
            subprocess.run(
                ["psql", "-X", "-v", "ON_ERROR_STOP=1", "-d", "trim",
                 "-v", f"name={vol['name']}"],
                input=f"INSERT INTO public.mount (id,uuid,comment) VALUES ({vid},'{volume_uuid}',:'name');",
                user="postgres", group="postgres", extra_groups=[], timeout=10,
                text=True, check=True,
            )
        elif found != [{"id": vid, "uuid": volume_uuid}]:
            raise ValueError(f"volume metadata conflict for {root}")
    users = query("trim", """
        SELECT u.uid, m.id, m.uuid FROM public.users u CROSS JOIN public.mount m
        LEFT JOIN public.user_storage s ON s.uid=u.uid AND s.stor_uuid=m.uuid
        WHERE u.uid >= 1000 AND u.uid <> 65534 AND coalesce(s.disable,0)=0
    """)
    group = grp.getgrnam("Users").gr_gid
    homes = {}
    for vol in volumes:
        root = vol["mount"]
        if vol["readOnly"] or root not in mounts or root != f"/vol{vol['id']}":
            continue
        for row in users:
            if (row["id"], row["uuid"]) != (vol["id"], vol["uuid"]):
                continue
            try:
                user = pwd.getpwuid(row["uid"])
            except KeyError:
                continue
            if user.pw_gid == group:
                homes[f"{root}/{user.pw_uid}"] = user
    return homes


def ensure_home(path, user):
    root, leaf = path.rsplit("/", 1)
    parent = os.open(root, DIR)
    try:
        st = os.fstat(parent)
        if st.st_uid or st.st_mode & 0o022 or os.fstatvfs(parent).f_flag & os.ST_RDONLY:
            raise ValueError(f"unsafe or read-only volume root: {root}")
        try:
            os.mkdir(leaf, 0o700, dir_fd=parent)
        except FileExistsError:
            st = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
            if st.st_uid != user.pw_uid or not stat.S_ISDIR(st.st_mode):
                raise ValueError(f"unexpected home directory: {path}")
            return
        fd = os.open(leaf, DIR, dir_fd=parent)
        try:
            os.fchown(fd, user.pw_uid, user.pw_gid)
        finally:
            os.close(fd)
        print("created", path, flush=True)
    finally:
        os.close(parent)


def grants(homes):
    rows = query("appcenter", """
        SELECT a.app_name, r.path, r.user_group_id AS uid, r.perm
        FROM public.authorization_path r
        JOIN public.app_authorization_path p ON p.path=r.path
        JOIN public.app a ON a.id=p.app_id
        WHERE r.type='appuser' AND r.perm IN (0,4,6)
    """)
    group = grp.getgrnam("AppUsers").gr_gid
    wanted = {}
    denied = set()
    for row in rows:
        uid, name, path = row["uid"], row["app_name"], row["path"]
        if not re.fullmatch(r"[A-Za-z0-9][\w.-]*", name) or not uid:
            continue
        try:
            account = pwd.getpwuid(uid)
            privilege = json.loads((Path("/var/apps") / name / "config/privilege").read_text())
        except (KeyError, OSError, ValueError):
            continue
        if not isinstance(privilege, dict) or account.pw_gid != group:
            continue
        if account.pw_name != privilege.get("username"):
            continue
        parts = path.split("/")
        if len(parts) < 4 or parts[0] or any(
            x in ("", ".", "..", ".@#local") for x in parts[1:]
        ):
            continue
        home = "/".join(parts[:3])
        if home not in homes:
            continue
        # Validate the complete chain before granting search on any ancestor.
        try:
            os.close(open_dir(path))
        except (OSError, ValueError):
            continue
        if row["perm"] == 0:
            denied.add((path, uid))
            continue
        for i in range(3, len(parts) + 1):
            entry = wanted.setdefault("/".join(parts[:i]), {})
            entry[uid] = entry.get(uid, 0) | (row["perm"] if i == len(parts) else 0) | 1
    # A second authorized sibling may still require search on the same
    # home. Never let group/other permissions defeat an explicit denial.
    for path, uid in denied:
        wanted.setdefault(path, {})[uid] = 0
    return wanted


def open_dir(path, *, volume_root=None):
    """Pin directories below a single bind mount. Never follow a user link."""
    parts = path.split("/")
    if (len(parts) < 3 or parts[0] or not re.fullmatch(r"vol[1-9][0-9]*", parts[1])
            or not parts[2].isdigit() or any(p in ("", ".", "..") for p in parts[1:])):
        raise ValueError("invalid directory")
    fd = os.open(volume_root if volume_root is not None else "/" + parts[1], DIR)
    try:
        device = os.fstat(fd).st_dev
        for part in parts[2:]:
            child = os.open(part, DIR, dir_fd=fd)
            os.close(fd)
            fd = child
            st = os.fstat(fd)
            if st.st_uid != int(parts[2]) or st.st_dev != device:
                raise ValueError(f"foreign owner or mount: {path}")
        return fd
    except BaseException:
        os.close(fd)
        raise


def read_acl(fd):
    try:
        return os.getxattr(fd, ACL)
    except OSError as exc:
        if exc.errno != errno.ENODATA:
            raise
    mode = os.fstat(fd).st_mode
    return struct.pack("<I", 2) + b"".join(
        struct.pack("<HHI", tag, (mode >> shift) & 7, UNDEF)
        for tag, shift in ((1, 6), (4, 3), (32, 0))
    )


def compose(original, wanted):
    """Preserve manual named entries and never unmask latent permissions."""
    if not wanted:
        return original
    if original[:4] != struct.pack("<I", 2):
        raise ValueError("unknown POSIX ACL format")
    entries = {(tag, uid): perm for tag, perm, uid in struct.iter_unpack("<HHI", original[4:])}
    manual = set(entries)
    mask = entries.get((16, UNDEF), entries[4, UNDEF])
    for uid, perm in wanted.items():
        if (2, uid) in entries:
            if entries[2, uid] & mask != perm:
                raise ValueError(f"manual ACL conflicts with requested access for UID {uid}")
            continue
        entries[2, uid] = perm
        mask |= perm
    previous = entries.get((16, UNDEF), entries[4, UNDEF])
    for (tag, uid), perm in entries.items():
        if tag in (2, 4, 8) and perm & mask & ~previous:
            if (tag, uid) in manual:
                raise ValueError("refusing to widen a masked manual ACL")
    if any(tag == 2 for tag, _ in entries):
        entries[16, UNDEF] = mask
    return original[:4] + b"".join(
        struct.pack("<HHI", tag, perm, uid) for (tag, uid), perm in sorted(entries.items())
    )


def save(records, *, state=None):
    state = STATE if state is None else state
    tmp = state.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_NOFOLLOW | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(records, f)
    tmp.replace(state)


def reconcile(records, wanted):
    errors = []
    for path in sorted(set(records) | set(wanted)):
        try:
            fd = open_dir(path)
            try:
                st = os.fstat(fd)
                key = [st.st_dev, st.st_ino]
                current = read_acl(fd)
                old = records.get(path)
                if old and old["key"] != key:
                    raise ValueError("directory replaced, manual review required")
                if old and current.hex() not in (old["before"], old["after"]):
                    raise ValueError("ACL changed externally, manual review required")
                base = bytes.fromhex(old["before"]) if old else current
                new = compose(base, wanted.get(path, {}))
                if new != current:
                    if new != base:
                        records[path] = dict(key=key, before=base.hex(), after=new.hex())
                        save(records)
                    os.setxattr(fd, ACL, new)
                if new == base and old:
                    del records[path]
                    save(records)
            finally:
                os.close(fd)
        except (ValueError, OSError) as exc:
            errors.append(f"{path!r}: {exc}")
    return errors


def sync(clear=False):
    records = json.loads(STATE.read_text()) if STATE.exists() else {}
    wanted = {}
    errors = []
    if not clear:
        volumes = json.loads((BASE / "volumes.json").read_text())
        homes = targets(volumes)
        for path, user in list(homes.items()):
            try:
                ensure_home(path, user)
            except (ValueError, OSError) as exc:
                errors.append(str(exc))
                del homes[path]
        wanted = grants(homes)
    errors.extend(reconcile(records, wanted))
    if errors:
        raise ValueError("; ".join(errors))


if __name__ == "__main__":
    if "--check-accounts" in sys.argv:
        try:
            print(check_accounts())
        except (OSError, KeyError, ValueError, subprocess.SubprocessError) as exc:
            sys.exit(f'账户检查失败 {exc}')
    elif "--clear" in sys.argv:
        sync(clear=True)
    elif "--once" in sys.argv:
        sync()
    else:
        # A client can only request an early refresh. All identities and
        # grants come from PostgreSQL and NSS, never from the socket.
        runtime = Path("/run/fnos-volume-access")
        endpoint = runtime / "refresh.sock"
        endpoint.unlink(missing_ok=True)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(endpoint))
            listener.listen(4)
            listener.settimeout(5)
            client = None
            last_error = None
            while True:
                try:
                    sync()
                    last_error = None
                    (runtime / "error").unlink(missing_ok=True)
                except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
                    if str(exc) != last_error:
                        print(str(exc), file=sys.stderr, flush=True)
                        (runtime / "error").write_text(str(exc))
                        last_error = str(exc)
                finally:
                    if client:
                        client.close()
                        client = None
                try:
                    client, _ = listener.accept()
                except socket.timeout:
                    pass
