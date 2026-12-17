# SPDX-License-Identifier: MPL-2.0
"""Explicit preparation of one configured bind mount inside a running fnOS."""
import os
import pwd
import stat
import subprocess
import sys
from uuid import UUID


def registered(volume_id, uuid):
    """Check both unique keys before touching a user directory."""
    result = subprocess.run(
        ["runuser", "-u", "postgres", "--", "psql", "-XAt", "-d", "trim",
         "-v", "ON_ERROR_STOP=1", "-v", f"vid={volume_id}", "-v", f"uuid={uuid}"],
        input="""SELECT id = :'vid'::integer AND uuid = :'uuid'
                 FROM public.mount WHERE id = :'vid'::integer OR uuid = :'uuid';""",
        text=True, check=True, stdout=subprocess.PIPE,
    )
    value = result.stdout.strip()
    if value not in ("", "t"):
        raise ValueError("existing mount ID or UUID conflicts with this configuration")
    return value == "t"


def register(volume_id, uuid, name):
    # Both id and uuid are unique. An existing exact pair is a no-op.
    # A conflicting id or uuid raises a unique violation without changing it.
    sql = """
    INSERT INTO public.mount (id, uuid, comment)
    SELECT :'vid'::integer, :'uuid', :'name'
    WHERE NOT EXISTS (
        SELECT 1 FROM public.mount WHERE id = :'vid'::integer AND uuid = :'uuid'
    );
    """
    subprocess.run(
        ["runuser", "-u", "postgres", "--", "psql", "-X", "-d", "trim",
         "-v", "ON_ERROR_STOP=1", "-v", f"vid={volume_id}",
         "-v", f"uuid={uuid}", "-v", f"name={name}"],
        input=sql, text=True, check=True,
    )


def prepare(mount, volume_id, uuid, name, user):
    account = pwd.getpwnam(user)
    uid = account.pw_uid
    if uid < 1000 or uid == 65534:
        raise ValueError("expected a fnOS user account")
    if not any(line.split()[4] == mount for line in mountinfo()):
        raise ValueError(f"{mount} is not a mount point")
    root = os.open(mount, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if os.fstatvfs(root).f_flag & os.ST_RDONLY:
            raise ValueError(f"{mount} is read-only")
        volume_id, uuid = int(volume_id), str(UUID(uuid))
        exists = registered(volume_id, uuid)
        leaf = str(uid)
        try:
            os.mkdir(leaf, mode=0o700, dir_fd=root)
        except FileExistsError:
            existing = os.stat(leaf, dir_fd=root, follow_symlinks=False)
            if not stat.S_ISDIR(existing.st_mode) or existing.st_uid != uid:
                raise ValueError(f"refusing to change existing {mount}/{uid}")
        else:
            fd = os.open(leaf, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
            try:
                if os.fstat(fd).st_uid != os.geteuid():
                    raise ValueError("unexpected directory owner")
                os.fchown(fd, uid, account.pw_gid)
            finally:
                os.close(fd)
        if not exists:
            register(volume_id, uuid, name)
        print(f"{mount}/{uid} ready")
    finally:
        os.close(root)


def mountinfo():
    with open("/proc/self/mountinfo", encoding="utf-8", errors="replace") as source:
        return source.readlines()


if __name__ == "__main__":
    try:
        if sys.argv[1] == "--check":
            sys.exit(0 if registered(*sys.argv[2:]) else 1)
        prepare(*sys.argv[1:])
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as exc:
        sys.exit(str(exc))
