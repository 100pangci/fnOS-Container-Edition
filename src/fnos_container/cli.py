# SPDX-License-Identifier: MPL-2.0
"""fnos-container command line interface."""

from __future__ import annotations

import argparse
import http.client
import io
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import tarfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import __version__, config as cfgmod, access_service, recovery
from .recovery import sha256_file as _sha256_file
from .iso import ExtentReader, IsoError, find_entry, read_entry_bytes, sha256_extent, verify_image
from .rootfs import (
    BuildOptions,
    RootfsInfo,
    build_manifest,
    import_image,
    inspect_tar,
    payload_sha256,
)
from .runtime import (
    RunSpec,
    build_run_args,
    container_inspect,
    container_state,
    detect_runtime,
    image_exists,
    image_inspect,
    is_rootless,
    run,
    runtime_version,
    seed_volume,
)
from .simulation import (
    install as install_simulation,
    status as simulation_status,
    uninstall as uninstall_simulation,
)
from .config import RELABLE_OPTIONS
from .io_uring import ensure_profile as ensure_io_uring_profile
from .io_uring import probe_upload_service
from .volume_compat import (
    DEFAULT_SERVICES as VOLUME_SERVICES,
    build_shim,
    ensure_shim,
    install_shim,
    shim_status,
    uninstall_shim,
)
from .perm_compat import (
    DEFAULT_SERVICES as PERM_SERVICES,
    build_perm_shim,
    ensure_perm_shim,
    install_perm_shim,
    perm_shim_status,
    uninstall_perm_shim,
)

PROG = "fnos-container"


def eprint(*args, **kwargs):
    print(*args, file=sys.stderr, **kwargs)


def _open_payload(iso_path: Path):
    """Return (iso_fh, reader, entry, iso_info). Caller must close iso_fh."""
    fh = open(iso_path, "rb")
    info = verify_image(iso_path)
    entry = find_entry(fh, "trimfs.tgz")
    reader = io.BufferedReader(ExtentReader(fh, entry.offset, entry.size), buffer_size=4 * 1024 * 1024)
    return fh, reader, entry, info


def cmd_inspect(args) -> int:
    iso_path = Path(args.image).expanduser()
    if not iso_path.is_file():
        eprint(f"错误：找不到镜像 {iso_path}")
        return 2
    try:
        info = verify_image(iso_path)
    except IsoError as exc:
        eprint(f"错误：{exc}")
        return 3

    result = {"image": str(iso_path), **info}
    if args.hash:
        eprint("计算 ISO SHA-256 ...")
        result["iso_sha256"] = _sha256_file(iso_path)
        eprint("计算 trimfs.tgz SHA-256 ...")
        with open(iso_path, "rb") as fh:
            entry = find_entry(fh, "trimfs.tgz")
            result["payload_sha256"] = sha256_extent(fh, entry)

    if args.rootfs:
        eprint("分析 RootFS 归档（流式）...")
        fh = open(iso_path, "rb")
        try:
            entry = find_entry(fh, "trimfs.tgz")
            reader = io.BufferedReader(ExtentReader(fh, entry.offset, entry.size))
            info_root = inspect_tar(reader)
            result["rootfs"] = {
                "os_release": info_root.os_release,
                "architecture": info_root.architecture,
                "trim_version": info_root.trim_version,
                "kernel_release": info_root.kernel_release,
                "entry_count": info_root.entry_count,
                "unpacked_size": info_root.unpacked_size,
                "top_level": info_root.top_level,
                "fstab_has_trimafs": info_root.fstab_has_trimafs,
            }
        finally:
            fh.close()

    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        print(f"镜像: {result['image']}")
        print(f"卷标: {result['volume_id']}")
        print(f"fnOS 版本: {result.get('trimfs_version')}")
        print(f"载荷: {result['payload_path']}  {result['payload_size']} 字节")
        print(f"解包后声明大小: {result.get('trimfs_size')} 字节")
        print(f"ISO 文件数: {result.get('file_count')}")
        if "iso_sha256" in result:
            print(f"ISO SHA-256: {result['iso_sha256']}")
            print(f"载荷 SHA-256: {result['payload_sha256']}")
        if "rootfs" in result:
            r = result["rootfs"]
            print(f"基础系统: {r['os_release'].get('PRETTY_NAME')}")
            print(f"架构: {r['architecture']}")
            print(f"fnOS 版本: {r['trim_version']}")
            print(f"内核: {r['kernel_release']}")
            print(f"归档条目: {r['entry_count']}, 解包大小: {r['unpacked_size']} 字节")
            print(f"fstab 含 trimafs: {r['fstab_has_trimafs']}")
    return 0


def cmd_build(args) -> int:
    iso_path = Path(args.image).expanduser()
    if not iso_path.is_file():
        eprint(f"错误：找不到镜像 {iso_path}")
        return 2
    runtime = detect_runtime(args.runtime)
    eprint(f"容器运行时: {runtime} ({runtime_version(runtime)})")
    if not args.skip_hash:
        eprint("计算 ISO SHA-256 ...")
        iso_sha = _sha256_file(iso_path)
    else:
        iso_sha = "skipped"

    workdir = Path(args.workdir).expanduser().resolve()
    workdir.mkdir(parents=True, exist_ok=True)

    try:
        info = verify_image(iso_path)
    except IsoError as exc:
        eprint(f"错误：{exc}")
        return 3

    eprint("校验载荷并分析 RootFS ...")
    fh, reader, entry, _ = _open_payload(iso_path)
    try:
        payload_sha = payload_sha256(reader)
    finally:
        fh.close()
    eprint(f"trimfs.tgz SHA-256: {payload_sha}")

    fh, reader, entry, _ = _open_payload(iso_path)
    try:
        rootfs_info = inspect_tar(reader)
    finally:
        fh.close()
    eprint(
        f"RootFS: {rootfs_info.os_release.get('PRETTY_NAME')} "
        f"{rootfs_info.architecture} fnOS {rootfs_info.trim_version} "
        f"({rootfs_info.entry_count} 条目, 解包 {rootfs_info.unpacked_size} 字节)"
    )

    labels = {
        "org.fnos-container.source.iso-sha256": iso_sha,
        "org.fnos-container.source.payload-sha256": payload_sha,
        "org.fnos-container.fnos-version": rootfs_info.trim_version or "unknown",
        "org.fnos-container.architecture": rootfs_info.architecture or "unknown",
        "org.fnos-container.generator": f"{PROG}/{__version__}",
    }
    options = BuildOptions(
        tag=args.tag,
        runtime=runtime,
        workdir=workdir,
        compression_level=args.compression_level,
        extra_labels=labels,
        dry_run=args.dry_run,
    )

    eprint(f"生成并导入 OCI 镜像 {args.tag} ...")
    fh, reader, entry, _ = _open_payload(iso_path)
    try:
        import_result = import_image(reader, options)
    finally:
        fh.close()

    patch_report = {"stage": 1, **import_result.get("patches", {})}
    inspected = {} if args.dry_run else image_inspect(runtime, args.tag)
    image_meta = {
        "tag": args.tag,
        "id": inspected.get("Id"),
        "digest": inspected.get("Digest"),
        "size": inspected.get("Size"),
    }
    manifest = build_manifest(
        iso_path, iso_sha, payload_sha, info, rootfs_info,
        patch_report, image_meta,
    )
    man_dir = workdir / "manifests"
    man_dir.mkdir(parents=True, exist_ok=True)
    safe = args.tag.replace("/", "_").replace(":", "_")
    man_path = man_dir / f"{safe}.json"
    man_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    if args.dry_run:
        print("dry-run 完成（未导入镜像）")
    else:
        print(f"镜像已构建: {args.tag}")
    print(f"构建清单: {man_path}")
    if not args.skip_hash:
        print(f"ISO SHA-256: {iso_sha}")
    print(f"载荷 SHA-256: {payload_sha}")
    return 0


def cmd_init(args) -> int:
    path = Path(args.config).expanduser() if args.config else None
    if args.local_volume:
        path = path or cfgmod.DEFAULT_CONFIG_PATH
        if path.exists():
            raise ValueError("--local-volume 仅适用于新配置，已有部署请手动配置 volumes")
        root = Path(args.local_volume).expanduser()
        if root.is_symlink() or (root.exists() and (not root.is_dir() or any(root.iterdir()))):
            raise ValueError("--local-volume 需要独立的空目录，启动时将以 :Z 标记")
        root = root.resolve()
        data = path.resolve().with_name(path.stem + "-data")
        if data.is_symlink() or (data.exists() and (not data.is_dir() or any(data.iterdir()))):
            raise ValueError(f"新部署需要独立的数据目录：{data}")
        cfg = cfgmod.Config(data_dir=str(data), web_local_only=True, volume_semantics=True,
                            auto_volume_access=True,
                            volumes=[{"mount": "/vol1", "host_path": str(root),
                                      "relabel": "private", "read_only": False}])
        cfg.validate()
        if root.is_relative_to(cfg.data_path) or path.resolve().is_relative_to(root):
            raise ValueError("卷目录必须独立于持久化数据和配置文件")
        cfgmod.save(cfg, path)
        created = True
    else:
        cfg, path, created = cfgmod.init(path, force=args.force)
    cfg.data_path.mkdir(parents=True, exist_ok=True)
    print(("已创建配置" if created else "配置已存在") + f": {path}")
    print(f"数据目录: {cfg.data_path}")
    if args.image:
        cfg.image = args.image
        cfgmod.save(cfg, path)
        print(f"默认镜像: {cfg.image}")
    return 0


def _load_cfg(args):
    return cfgmod.load(Path(args.config).expanduser() if args.config else None)


def _simulation_settings(cfg) -> tuple:
    port = cfg.simulation_port
    if not isinstance(port, int) or not 1024 <= port <= 65535:
        raise ValueError("simulation_port must be an integer in 1024..65535")
    if port in (5666, 5667):
        raise ValueError("simulation_port must not be 5666 or 5667 (used by nginx)")
    return port, cfg.bridge_volumes()


def _apply_storage_simulation(cfg, runtime: str, *, announce: bool = True) -> bool:
    """Install/verify the in-container metadata simulation bridge."""
    if not cfg.storage_simulation:
        return True
    try:
        port, volumes = _simulation_settings(cfg)
    except ValueError as exc:
        eprint(f"错误：{exc}")
        return False
    if announce:
        if volumes:
            mounts = ", ".join(item["mount"] for item in volumes)
            eprint(
                f"启用存储模拟：{mounts} 将按真实目录容量呈现；"
                f"HTTP 端口 {cfg.http_port} 将发布到容器内桥接端口 {port}。"
            )
        else:
            eprint(
                "存储模拟：未配置目录卷，只提供网络/系统信息桥接；"
                "存储页不会显示虚构卷。"
            )
    try:
        info = install_simulation(
            cfg.container_name, runtime=runtime, port=port, volumes=volumes,
        )
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        eprint(f"错误：存储模拟服务安装失败：{exc}")
        return False
    if announce:
        print(
            f"存储模拟: {info['action']} ({info['service']}, pid={info['pid']}, "
            f"卷数={len(info.get('volumes') or [])})"
        )
    if not info.get("active"):
        eprint("错误：存储模拟服务未处于 active，浏览器仍会看到未模拟的存储状态。")
        return False
    return True


def _published_container_port(runtime: str, container: str, host_port: int):
    """Return the container port published on ``host_port``, if inspectable."""
    info = container_inspect(runtime, container)
    bindings = (info.get("HostConfig") or {}).get("PortBindings") or {}
    for key, values in bindings.items():
        target = key.split("/", 1)[0]
        if not target.isdigit():
            continue
        for item in values or []:
            if str(item.get("HostPort", "")) == str(host_port):
                return int(target)
    return None


def _container_seccomp(runtime: str, container: str):
    """Return the seccomp profile path configured for ``container``."""
    info = container_inspect(runtime, container)
    for item in (info.get("HostConfig") or {}).get("SecurityOpt") or []:
        key, _, value = str(item).partition("=")
        if key == "seccomp":
            return value or None
    return None


def _seccomp_mismatch(runtime: str, container: str, wanted) -> bool:
    """True when the running container cannot see the intended profile.

    Podman/Docker only apply ``--security-opt seccomp=`` at creation time;
    ``--replace`` is required to change it.  Comparing realpaths tolerates
    data_dir relocation.
    """
    actual = _container_seccomp(runtime, container)
    if actual in (None, "unconfined"):
        # "unconfined" also covers the runtime default; io_uring would be
        # blocked there, so treat it as a mismatch when a profile is wanted.
        return bool(wanted)
    if wanted is None:
        return True
    try:
        return os.path.realpath(actual) != os.path.realpath(str(wanted))
    except OSError:
        return True


def _check_mount_labels(info, specs, add):
    """Compare bind roots with the runtime's SELinux mount label, read-only."""
    expected = (info.get("MountLabel") or "").split(":", 2)
    for host, target, options in specs:
        flags = options.split(",")
        if not {"Z", "z"}.intersection(flags):
            continue
        name = f"SELinux {target}"
        if len(expected) != 3:
            add(name, False, "容器缺少 MountLabel，无法核对标签")
            continue
        wanted = expected[2] if "Z" in flags else expected[2].split(":", 1)[0] + ":s0"
        try:
            label = os.getxattr(host, "security.selinux").rstrip(b"\0").decode()
        except OSError as exc:
            add(name, False, str(exc))
            continue
        actual = label.split(":", 2)[-1]
        detail = label
        if actual != wanted:
            detail += f"（期望 {wanted}，检查是否有其他容器用 :Z 重标此目录）"
        add(name, actual == wanted, detail)


def _mount_mismatches(runtime: str, cfg) -> list:
    info = container_inspect(runtime, cfg.container_name)
    if not info:
        return [f"容器 {cfg.container_name} 不存在"]
    actual = {m["Destination"]: m for m in info.get("Mounts") or []
              if isinstance(m, dict) and m.get("Destination") and m.get("Source")}
    expected = cfg.volume_specs()
    mismatches = []
    if cfg.web_local_only:
        bindings = (info.get("HostConfig") or {}).get("PortBindings") or {}
        for port in (cfg.http_port, cfg.https_port):
            addresses = {item.get("HostIp") for items in bindings.values()
                         for item in items or [] if str(item.get("HostPort")) == str(port)}
            if addresses != {"127.0.0.1"}:
                mismatches.append(f"Web 端口 {port} 未确认仅绑定回环地址")
    for host, container, _options in expected:
        source = actual.get(container, {}).get("Source")
        if source is None:
            mismatches.append(f"{container} 未挂载（期望 {host}）")
        elif os.path.realpath(source) != os.path.realpath(host):
            mismatches.append(f"{container} 挂载到 {source}（期望 {host}）")
        elif actual[container].get("RW") == ("ro" in _options.split(",")):
            mode = "ro" if actual[container]["RW"] else "rw"
            mismatches.append(f"{container} 读写模式不符（期望 {mode}）")
    expected_targets = {container for _host, container, _options in expected}
    for destination in actual:
        if destination.startswith("/vol") and destination not in expected_targets:
            mismatches.append(f"{destination} 仍被挂载但配置中不存在")
    return mismatches


def _apply_volume_semantics(cfg, runtime: str, *, announce: bool = True) -> bool:
    """Install/verify the opt-in shims when ``volume_semantics`` is enabled.

    Two shims are managed: the volume semantics shim (trash/ACL) and the
    permission access shim (the magic ``faccessat`` used by libnperm).  The
    permission shim is installed after the volume one so its drop-in wins the
    ``LD_PRELOAD`` key and lists both libraries.

    Everything runs inside the container: shared objects under
    /usr/local/lib/fnos-container, systemd drop-ins and service restarts.  No
    host mount, block device or SELinux change.
    """
    if not cfg.volume_semantics:
        return True
    if announce:
        eprint(
            "启用卷语义兼容（回收站/ACL/权限判定）：将向容器注入 shim，写入"
            " /etc/ld.so.preload，并重启文件、应用中心、sysinfo、共享、备份等"
            "已运行的 fnOS 服务（不启动未运行的服务，避免触发一次性任务）。"
            "进行中的 Web/WebSocket 会话会短暂中断。"
        )
    try:
        info = ensure_shim(cfg.container_name, runtime=runtime)
        perm_info = ensure_perm_shim(cfg.container_name, runtime=runtime)
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        eprint(f"错误：卷语义兼容安装失败：{exc}")
        return False
    if announce:
        for service, entry in info["services"].items():
            print(
                f"卷语义兼容: {entry['action']} ({service}, {entry['shim']})"
            )
        for service, entry in perm_info["services"].items():
            print(
                f"权限兼容: {entry['action']} ({service}, {entry['shim']})"
            )
    if not info.get("loaded_in_process"):
        eprint("错误：shim 已安装但未加载到 trim 进程，回收站/ACL 不会生效。")
        return False
    if not perm_info.get("loaded_in_process"):
        eprint(
            "错误：权限 shim 已安装但未加载到目标服务，文件管理器权限判定不会生效。"
        )
        return False
    return True


def _prepare_volume_paths(cfg) -> None:
    """Validate and, where explicitly configured, create host directories.

    Nothing here discovers host disks or changes partitions.  A missing host
    directory for a read-write volume is created only because the operator put
    it in the configuration; a read-only volume must already exist.  Existing
    permissions are never changed silently.
    """
    cfg.data_path.mkdir(parents=True, exist_ok=True)
    if not os.access(cfg.data_path, os.W_OK | os.X_OK):
        raise ValueError(f"data directory is not writable: {cfg.data_path}")

    for enabled, sub, _target in cfg.persist_entries():
        if not enabled:
            continue
        path = cfg.data_path / sub
        path.mkdir(parents=True, exist_ok=True)
        if not path.is_dir():
            raise ValueError(f"data path is not a directory: {path}")

    volumes = cfg.volume_mounts()
    for volume in volumes:
        path = Path(volume.host_path)
        if path.exists():
            if not path.is_dir():
                raise ValueError(
                    f"volume host path is not a directory: {path} ({volume.mount})"
                )
        else:
            if volume.read_only:
                raise ValueError(
                    f"read-only volume host path does not exist: {path} ({volume.mount})"
                )
            path.mkdir(parents=True, exist_ok=False, mode=0o755)
            if cfg.auto_volume_access:
                # A restrictive umask can remove traversal of the bind root
                # for both Users and AppUsers. Only adjust a newly made root.
                fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    mode = os.fstat(fd).st_mode & 0o7777
                    if mode & 0o011 != 0o011:
                        os.fchmod(fd, mode | 0o011)
                finally:
                    os.close(fd)
            eprint(f"已创建目录卷宿主目录: {path} -> {volume.mount}")
        if not os.access(path, os.R_OK | os.X_OK):
            raise ValueError(
                f"volume host path is not readable by the current user: "
                f"{path} ({volume.mount})"
            )
        if not volume.read_only and not os.access(path, os.W_OK):
            raise ValueError(
                f"volume host path is not writable by the current user: "
                f"{path} ({volume.mount}); fix ownership/ACL or mount it read-only"
            )
        if _selinux_mode() == "Enforcing" and volume.relabel == "none":
            eprint(
                f"提示：{volume.mount} 使用 relabel=none；若容器内出现 EACCES，"
                "应在确认授权后把该卷改为 relabel=private 或由管理员预先设置标签。"
            )

    # Generic legacy media mounts that are not /volN volumes.
    volume_mounts = {volume.mount for volume in volumes}
    for spec in cfg.media_mounts:
        host_raw, container = cfg._parse_legacy_media(spec)
        if container in volume_mounts:
            continue
        path = Path(host_raw)
        if path.exists():
            if not path.is_dir():
                raise ValueError(f"media mount host path is not a directory: {path}")
        else:
            path.mkdir(parents=True, exist_ok=True, mode=0o755)
            eprint(f"已创建媒体挂载宿主目录: {path}")
        if not os.access(path, os.R_OK | os.X_OK):
            raise ValueError(f"media mount host path is not readable: {path}")


def _seed_data_dirs(cfg, runtime: str) -> bool:
    """Seed only enabled persistent directories; failure is fatal."""
    option = RELABLE_OPTIONS[cfg.persist_relabel]
    for enabled, sub, target in cfg.persist_entries():
        if not enabled:
            continue
        host = cfg.data_path / sub
        if host.exists():
            if not host.is_dir():
                eprint(f"错误：数据目录不是目录: {host}")
                return False
            try:
                if any(host.iterdir()):
                    continue
            except OSError as exc:
                eprint(f"错误：无法读取数据目录 {host}: {exc}")
                return False
        eprint(f"初始化数据目录 {sub} ...")
        if not seed_volume(runtime, cfg.image, target, str(host), options=option):
            eprint(
                f"错误：{sub} 初始化失败。已停止启动，避免运行缺少初始化数据的新容器。"
            )
            return False
    return True


def _preflight_start(cfg, runtime: str) -> tuple:
    """Validate everything that can be checked before touching an old container."""
    cfg.validate()
    if not image_exists(runtime, cfg.image):
        raise RuntimeError(
            f"镜像不存在: {cfg.image}\n"
            f"请先运行 `{PROG} build <fnos.iso> --tag {cfg.image}`"
        )
    if cfg.storage_simulation:
        _simulation_settings(cfg)
    _prepare_volume_paths(cfg)

    loop_devices, loop_caps = cfg.storage_devices()
    if loop_devices and is_rootless(runtime):
        raise RuntimeError(
            "storage_mode=loop 需要 rootful Podman/Docker；当前检测到 rootless。\n"
            "该模式仅用于用户明确接受风险的一次性/专用环境，不是默认部署。"
        )

    fuse_devices, fuse_caps = cfg.remote_mount_devices()
    if fuse_devices:
        if not os.path.exists("/dev/fuse"):
            raise RuntimeError(
                "fuse_remote_mount=true 需要宿主提供 /dev/fuse。\n"
                "请确认内核 FUSE 支持已启用；本工具不会加载内核模块或修改宿主。"
            )
        if not os.access("/dev/fuse", os.R_OK | os.W_OK):
            raise RuntimeError(
                "当前用户无法读写 /dev/fuse。\n"
                "请检查设备权限，或由管理员为运行容器的用户授予访问权限。"
            )

    devices = list(loop_devices)
    for device in fuse_devices:
        if device not in devices:
            devices.append(device)
    cap_add = list(loop_caps)
    for capability in fuse_caps:
        if capability not in cap_add:
            cap_add.append(capability)
    return devices, cap_add


def _check_accounts(cfg, runtime):
    script = Path(__file__).with_name('access_sync.py').read_text(encoding='utf-8')
    return run([runtime, 'exec', '-i', cfg.container_name, 'python3', '-I', '-', '--check-accounts'],
               input_text=script, check=False)


def _browser_url(cfg):
    # The account login redirect normalizes 127.0.0.1 to localhost in nasURL.
    # The popup's postMessage target must match the opener's exact origin.
    # Keep the numeric loopback for port publishing and readiness probes.
    return f"http://localhost:{cfg.http_port}/"


def _wait_ready(cfg, runtime, seconds, *, check_services=False):
    url = f"http://127.0.0.1:{cfg.http_port}/"
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            with _open_loopback(url, timeout=min(3, max(0.1, deadline - time.monotonic()))) as resp:
                ready = resp.status in (200, 302)
        except (http.client.HTTPException, OSError):
            ready = False
        if ready and check_services:
            checks = ['systemctl is-active --quiet trim_main.service']
            if cfg.persist_postgres:
                checks.append('runuser -u postgres -- psql -XAt -d trim -c "SELECT 1" >/dev/null')
            if cfg.auto_volume_access:
                checks.extend(['systemctl is-active --quiet fnos-volume-access.service',
                               'test -S /run/fnos-volume-access/refresh.sock',
                               'test ! -e /run/fnos-volume-access/error'])
            ready = run([runtime, 'exec', cfg.container_name, 'timeout', '5', 'sh', '-ec', '\n'.join(checks)],
                        check=False).returncode == 0
        if ready:
            print(f"Web 已就绪: {_browser_url(cfg)}")
            return True
        time.sleep(min(2, max(0, deadline - time.monotonic())))
    return False


def _guard_existing(cfg, info):
    if info.get('Name', '').lstrip('/') != cfg.container_name or not info.get('Id'):
        raise ValueError('无法确认原容器身份')
    sources = {m['Destination']: Path(m['Source']) for m in info.get('Mounts', [])
               if m.get('Source') and m.get('Destination')}
    for target, path in sources.items():
        if target in cfgmod.RESERVED_CONTAINER_PATHS or cfgmod.VOLUME_MOUNT_RE.fullmatch(target):
            if not path.is_dir():
                raise ValueError(f'原容器挂载源缺失，拒绝创建空目录替代 {path}')
    for host, target, _ in cfg._persist_specs():
        if target not in sources or sources[target].resolve() != Path(host).resolve():
            raise ValueError(f'原容器持久化挂载不匹配 {target}，请先核对配置')


def cmd_start(args) -> int:
    cfg = _load_cfg(args)
    return _start(cfg, detect_runtime(args.runtime or cfg.runtime), args.replace, args.wait)


def _start(cfg, runtime, replace, wait):
    if wait < 0:
        raise ValueError('--wait 不能为负数')
    cfg.validate()
    existing = container_state(runtime, cfg.container_name)
    if existing['exists'] and not replace:
        eprint(f"容器 {cfg.container_name} 已存在（{existing['status']}）。使用 restart 或 --replace。")
        return 5
    original = None
    launch_image = cfg.image
    layer = recovery.pending_layer(cfg)
    if existing['exists']:
        if layer:
            raise ValueError('已有同名容器，拒绝将待恢复快照写入现有实例')
        original = container_inspect(runtime, cfg.container_name)
        _guard_existing(cfg, original)
        if runtime == 'podman':
            recovery.require_local(runtime)
            image = image_inspect(runtime, cfg.image)
            if image.get('Id', '').removeprefix('sha256:') != original.get('Image'):
                raise ValueError('镜像 ID 已变化，请用 upgrade --image 新镜像 --to 独立目录，避免原库被迁移')
            launch_image = original['Image']
    if layer:
        recovery.require_local(runtime)
        if any(not p.is_dir() or p.is_symlink() for p in recovery.inventory(cfg).values()):
            raise ValueError('待恢复实例缺少数据目录或卷')
    try:
        devices, cap_add = _preflight_start(cfg, runtime)
    except (ValueError, RuntimeError, OSError) as exc:
        eprint(f"错误：启动前检查失败：{exc}")
        return 9

    # Empty restored directories are intentional. Never seed or re-label a
    # previous container's mounts while its services may still be writing.
    if not original and not layer and not _seed_data_dirs(cfg, runtime):
        return 10

    seccomp_profile = None
    if cfg.io_uring:
        seccomp_profile = ensure_io_uring_profile(runtime, cfg.data_path)
        if seccomp_profile is None:
            eprint(
                "警告: 无法为容器准备 io_uring seccomp profile；"
                "上传服务将保持不可用（其余功能不受影响）。"
            )
        else:
            eprint(f"io_uring seccomp profile: {seccomp_profile}")

    spec = RunSpec(
        runtime=runtime,
        name=cfg.container_name,
        image=launch_image,
        hostname=cfg.hostname,
        http_port=cfg.http_port,
        https_port=cfg.https_port,
        web_local_only=cfg.web_local_only,
        extra_ports=cfg.extra_ports,
        container_http_port=cfg.simulation_port if cfg.storage_simulation else 5666,
        volumes=cfg.volume_specs(),
        environment={"container": "podman"},
        ulimit_core_zero=cfg.ulimit_core_zero,
        devices=devices,
        cap_add=cap_add,
        seccomp_profile=str(seccomp_profile) if seccomp_profile else None,
    )
    cmd = build_run_args(spec)

    with tempfile.TemporaryDirectory(prefix='fnos-rebuild-') as scratch:
        return _launch(cfg, runtime, cmd, original, layer, wait, Path(scratch))


def _launch(cfg, runtime, cmd, original, layer, wait, scratch):
    name = cfg.container_name
    stopped = renamed = False
    cid = None
    timeout = False
    was_running = original and original['State']['Running']
    backup_name = f"{name}-fnos-backup-{int(time.time())}-{os.getpid()}"
    try:
        if original:
            old_id = original['Id']
            if was_running:
                run([runtime, 'stop', '-t', '45', old_id])
                stopped = True
            if runtime == 'podman':
                recovery.stopped(cfg, old_id)
                layer = scratch / 'system.tar'
                recovery.offline('capture', cid=old_id, archive=layer)
                level = recovery.private_level(original)
                if level:
                    cmd[3:3] = ['--security-opt', 'label=level:' + level]
            run([runtime, 'rename', old_id, backup_name])
            renamed = True
            eprint(f"旧容器已保留为备份: {backup_name}")
        if layer:
            # Populate the new writable layer before PID 1, PostgreSQL and the
            # ACL service can observe missing accounts or application metadata.
            cmd = [runtime, 'create', *cmd[3:]]
        eprint("启动: " + " ".join(cmd))
        proc = run(cmd)
        cid = proc.stdout.strip()
        if layer:
            recovery.offline('install', cid=cid, archive=layer)
            run([runtime, 'start', cid])
        print(f"容器已启动: {cid[:12]}")
        if cfg.storage_simulation and not _apply_storage_simulation(cfg, runtime):
            raise RuntimeError("存储模拟服务安装失败")
        if cfg.volume_semantics and not _apply_volume_semantics(cfg, runtime):
            raise RuntimeError("卷语义兼容层安装失败")
        if layer and cfg.persist_postgres and cfg.persist_apps:
            result = _check_accounts(cfg, runtime)
            if result.returncode:
                raise RuntimeError(result.stderr.strip() or '账户检查失败')
        if cfg.auto_volume_access:
            access_service.configure(cfg.container_name, runtime, True)
        guarded = bool(original or layer)
        if (guarded or wait) and not _wait_ready(cfg, runtime, wait or 120, check_services=guarded):
            timeout = True
            if not guarded:
                eprint(f'警告：{wait} 秒内 Web 未就绪，请检查 `{PROG} logs`')
                return 6
            raise RuntimeError(f'{wait or 120} 秒内 Web 或关键服务未就绪')
        if not guarded and not wait:
            print(f"本机 Web 入口: {_browser_url(cfg)}")
    except (Exception, KeyboardInterrupt) as exc:
        eprint(f"错误：新容器启动失败：{exc}")
        # Never remove an unrelated container that won a race for this name.
        if cid:
            # Give the database a normal shutdown before releasing the binds.
            run([runtime, 'stop', '-t', '45', cid], check=False)
            if run([runtime, 'rm', cid], check=False).returncode:
                eprint(f'无法移除新容器 {cid}，请检查容器状态后再恢复旧实例')
                return 9
        if renamed and run([runtime, 'rename', old_id, name], check=False).returncode:
            eprint(f'旧容器仍保留为 {backup_name}，无法恢复原名')
            return 9
        if stopped:
            run([runtime, 'start', old_id])
            eprint(f'已重新启动旧容器 {name}，共用目录中的写入不会自动撤销。')
        if not isinstance(exc, (ValueError, RuntimeError, OSError, subprocess.SubprocessError,
                                KeyboardInterrupt)):
            raise
        return 6 if timeout else 9
    if renamed and run([runtime, 'rm', old_id], check=False).returncode:
        eprint(f'新容器已就绪，旧容器 {backup_name} 未能删除，请勿同时启动。')
    if layer and not original:
        layer.unlink()
        (layer.parent / 'sha256').unlink()
        layer.parent.rmdir()
    return 0


def cmd_stop(args) -> int:
    cfg = _load_cfg(args)
    cfg.validate()
    runtime = detect_runtime(args.runtime or cfg.runtime)
    run([runtime, "stop", "-t", str(args.timeout), cfg.container_name])
    print("已停止")
    return 0


def _local_instance(args):
    cfg = _load_cfg(args)
    cfg.validate()
    recovery.require_local(detect_runtime(cfg.runtime or 'podman'))
    info = container_inspect('podman', cfg.container_name)
    _guard_existing(cfg, info)
    mismatches = _mount_mismatches('podman', cfg)
    if mismatches:
        raise ValueError('；'.join(mismatches))
    return cfg, info


def cmd_backup(args):
    cfg, _ = _local_instance(args)
    dest = Path(args.output).expanduser().absolute()
    recovery.backup(cfg, dest)
    print(f'离线备份完成，含账户凭据，请私密保存 {dest}')
    return 0


def cmd_restore(args):
    src = Path(args.backup).expanduser().resolve()
    if args.verify_only:
        recovery.verify(src)
        print('备份文件清单与 SHA-256 校验通过')
    else:
        recovery.require_local(detect_runtime('podman'))
        path = recovery.restore(src, Path(args.to).expanduser().absolute(), args.name)
        print(f'已恢复到独立目录，尚未启动。请核对镜像和端口后使用 {PROG} start --config {path}')
    return 0


def _resume(cfg, cid, wait):
    run(['podman', 'start', cid])
    if not _wait_ready(cfg, 'podman', wait, check_services=True):
        raise RuntimeError(f'已启动 {cfg.container_name}，但无法确认服务就绪，请检查日志')


def cmd_upgrade(args):
    cfg, old = _local_instance(args)
    dest = Path(args.to).expanduser().absolute()
    name = args.name or cfg.container_name + '-upgrade'
    image = image_inspect('podman', args.image)
    if not image.get('Id') or not (image.get('Labels') or {}).get('org.fnos-container.fnos-version'):
        raise ValueError('请指定由 fnos-container 构建的本地镜像')
    # Pin the image ID, even if the operator moves the tag during the copy.
    image_id = image['Id']
    recovery.check_sources(cfg, dest)
    recovery.relocated(cfg, dest, name, image_id)
    if args.wait <= 0 or dest.exists() or dest.is_symlink() or container_inspect('podman', name):
        raise ValueError('升级需要新的目录和容器名，--wait 必须大于零')
    running = old['State']['Running']
    if running:
        run(['podman', 'stop', '-t', '45', old['Id']])
    try:
        path = recovery.clone(cfg, dest, name, image_id, old['Id'])
        new = cfgmod.load(path)
        result = _start(new, 'podman', False, args.wait)
        if result:
            raise RuntimeError(f'升级副本启动失败，退出码 {result}')
        current = container_inspect('podman', name)
        previous = Path(args.config).expanduser() if args.config else cfgmod.DEFAULT_CONFIG_PATH
        (dest / 'previous.json').write_text(json.dumps({
            'config': str(previous.resolve()), 'id': old['Id'], 'current': current['Id'],
        }, indent=2))
    except (Exception, KeyboardInterrupt):
        if running:
            if container_state('podman', name).get('running'):
                eprint(f'副本 {name} 仍在运行，原容器保持停止，请核对状态。')
            else:
                eprint('升级未完成，正在重新启动原实例。')
                _resume(cfg, old['Id'], args.wait)
        raise
    print(f'升级副本已就绪，请改用配置 {path}。原容器和原目录已保留。')
    print(f'回退命令 {PROG} rollback --config {path}')
    return 0


def cmd_rollback(args):
    cfg, current = _local_instance(args)
    record = json.loads(Path(args.config).expanduser().with_name('previous.json').read_text())
    if (args.wait <= 0 or not isinstance(record, dict) or
            not all(isinstance(record.get(k), str) and record[k] for k in ('current', 'config', 'id')) or
            record['current'] != current['Id'] or record['current'] == record['id']):
        raise ValueError('升级副本身份不匹配或等待时间无效')
    previous = cfgmod.load(Path(record['config']))
    previous.validate()
    old = recovery.stopped(previous, record['id'])
    _guard_existing(previous, old)
    mismatches = _mount_mismatches('podman', previous)
    if mismatches:
        raise ValueError('；'.join(mismatches))
    running = current['State']['Running']
    if running:
        run(['podman', 'stop', '-t', '45', current['Id']])
    try:
        _resume(previous, old['Id'], args.wait)
    except (Exception, KeyboardInterrupt):
        if running:
            if container_state('podman', previous.container_name).get('running'):
                run(['podman', 'stop', '-t', '45', old['Id']])
            run(['podman', 'start', current['Id']])
        raise
    print(f"已切回原实例 {record['config']}。升级后的新增数据仍在副本中，未合并。")
    return 0


def cmd_restart(args) -> int:
    cfg = _load_cfg(args)
    runtime = detect_runtime(args.runtime or cfg.runtime)
    try:
        cfg.validate()
        _guard_existing(cfg, container_inspect(runtime, cfg.container_name))
        _simulation_settings(cfg) if cfg.storage_simulation else None
        _prepare_volume_paths(cfg)
    except (ValueError, RuntimeError, OSError) as exc:
        eprint(f"错误：重启前检查失败：{exc}")
        return 9
    want = cfg.simulation_port if cfg.storage_simulation else 5666
    published = _published_container_port(runtime, cfg.container_name, cfg.http_port)
    if published is not None and published != want:
        eprint(
            f"错误：容器当前的 HTTP 端口发布为 5666->{published}，与"
            f"`storage_simulation={'true' if cfg.storage_simulation else 'false'}`"
            f" 所需的 {want} 不一致。请运行 `{PROG} start --replace` 重建容器。"
        )
        return 9
    mismatches = _mount_mismatches(runtime, cfg)
    if mismatches:
        eprint(
            "错误：容器实际挂载与配置不一致，restart 不会应用新的挂载：\n  "
            + "\n  ".join(mismatches)
            + f"\n请运行 `{PROG} start --replace` 重建容器。"
        )
        return 9
    wanted_seccomp = ensure_io_uring_profile(runtime, cfg.data_path) if cfg.io_uring else None
    if _seccomp_mismatch(runtime, cfg.container_name, wanted_seccomp):
        eprint(
            "错误：容器当前的 seccomp profile 与 io_uring 配置不一致，restart 不会应用它。"
            f"\n请运行 `{PROG} start --replace` 重建容器。"
        )
        return 9
    proc = run([runtime, "restart", "-t", str(args.timeout), cfg.container_name],
               check=False)
    if proc.returncode != 0:
        eprint(f"错误：容器重启失败：{(proc.stderr or proc.stdout or '').strip()}")
        return 9
    print("已重启")
    if not cfg.auto_volume_access:
        access_service.configure(cfg.container_name, runtime, False)
    if cfg.storage_simulation:
        if not _apply_storage_simulation(cfg, runtime):
            return 9
    else:
        try:
            info = uninstall_simulation(cfg.container_name, runtime=runtime)
            print(f"存储模拟: 已停用 ({info.get('service')})")
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            eprint(f"警告：停用存储模拟服务失败：{exc}")
    if cfg.volume_semantics:
        if not _apply_volume_semantics(cfg, runtime):
            return 9
    else:
        try:
            info = uninstall_shim(cfg.container_name, runtime=runtime)
            perm_info = uninstall_perm_shim(cfg.container_name, runtime=runtime)
            volume_services = ", ".join(
                entry["service"] for entry in info.get("services", [])
            )
            perm_services = ", ".join(
                entry["service"] for entry in perm_info.get("services", [])
            )
            print(
                f"卷语义兼容: 已停用 ({volume_services});"
                f" 权限兼容: 已停用 ({perm_services})"
            )
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            eprint(f"警告：卸载卷语义兼容层失败：{exc}")
    if cfg.auto_volume_access:
        access_service.configure(cfg.container_name, runtime, True)
    print(f"本机 Web 入口: {_browser_url(cfg)}")
    return 0


def cmd_status(args) -> int:
    cfg = _load_cfg(args)
    runtime = detect_runtime(args.runtime or cfg.runtime)
    state = container_state(runtime, cfg.container_name)
    web = _web_status(cfg.http_port)
    semantics = {"enabled": cfg.volume_semantics}
    try:
        configured_volumes = cfg.bridge_volumes()
        volumes_error = None
    except ValueError as exc:
        configured_volumes = []
        volumes_error = str(exc)
    volumes = {
        "configured": configured_volumes,
        "error": volumes_error,
        "mismatches": _mount_mismatches(runtime, cfg) if state.get("exists") else [],
    }
    simulation = {
        "enabled": cfg.storage_simulation,
        "container_http_port": cfg.simulation_port if cfg.storage_simulation else 5666,
        "published_container_port": _published_container_port(
            runtime, cfg.container_name, cfg.http_port),
    }
    if state.get("status") == "running":
        try:
            semantics["shim"] = shim_status(cfg.container_name, runtime=runtime)
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            semantics["error"] = str(exc)
        try:
            semantics["perm_shim"] = {
                service: perm_shim_status(
                    cfg.container_name, runtime=runtime, service=service
                )
                for service in PERM_SERVICES
            }
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            semantics["perm_error"] = str(exc)
        if cfg.storage_simulation:
            try:
                simulation["service"] = simulation_status(
                    cfg.container_name, runtime=runtime)
            except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
                simulation["error"] = str(exc)
    service_volumes = (simulation.get("service") or {}).get("volumes") or []
    if cfg.storage_simulation:
        def shape(items):
            return sorted(
                (item.get("mount"), item.get("uuid"), item.get("name"),
                 bool(item.get("readOnly")))
                for item in items if isinstance(item, dict)
            )
        simulation["volumes_consistent"] = shape(service_volumes) == shape(configured_volumes)
    if args.json:
        simulation["effective"] = (
            simulation["published_container_port"] == simulation["container_http_port"]
        )
        print(json.dumps(
            {"container": state, "web": web, "image": cfg.image,
             "volumes": volumes,
             "storage_simulation": simulation, "volume_semantics": semantics},
            indent=2,
            ensure_ascii=False,
        ))
        return 0
    print(f"镜像: {cfg.image}")
    print(f"容器: {cfg.container_name}  状态: {state['status']}")
    if state.get("pid"):
        print(f"PID: {state['pid']}")
    print(f"Web: {_browser_url(cfg)}  ({web})")
    print(f"HTTPS: https://localhost:{cfg.https_port}/")
    print("本机登录飞牛账号时请用上面的 HTTP 入口，保留 localhost 以接收登录弹窗的回传。")
    if volumes.get("error"):
        print(f"目录卷配置: 无效 ({volumes['error']})")
    elif volumes["configured"]:
        for item in volumes["configured"]:
            mode = "ro" if item.get("readOnly") else "rw"
            print(
                f"目录卷: {item.get('mount')}  {item.get('name')}  {mode}  "
                f"uuid={item.get('uuid')}"
            )
    else:
        print("目录卷: 未配置")
    for mismatch in volumes.get("mismatches") or []:
        print(f"警告: 挂载不一致: {mismatch}")
    if cfg.storage_simulation:
        svc = simulation.get("service") or {}
        published = simulation.get("published_container_port")
        expected = simulation["container_http_port"]
        effective = published == expected
        print(
            "存储模拟: 已启用"
            f"  期望容器端口: {expected}"
            f"  实际发布: {published if published is not None else '未知'}"
            f"  服务: {'active' if svc.get('active') else 'inactive'}"
        )
        if published is not None and not effective:
            print(
                "警告: HTTP 端口仍直连 nginx，模拟未生效。"
                f"请运行 `{PROG} start --replace` 重建容器。"
            )
        if state.get("status") == "running" and not simulation.get("volumes_consistent"):
            print(
                "警告: 桥接服务中的卷列表与配置不一致；"
                f"请运行 `{PROG} restart` 重新部署桥接服务。"
            )
    else:
        print("存储模拟: 未启用（存储页可能显示“已移除”，系统信息可能报网络异常）")
    if cfg.volume_semantics:
        shim = semantics.get("shim") or {}
        active = shim.get("loaded_in_process")
        print(f"卷语义兼容: 已启用  运行中加载: {'是' if active else '否'}")
    else:
        print("卷语义兼容: 未启用（回收站/原生 ACL 需显式开启）")
    if cfg.io_uring:
        actual = _container_seccomp(runtime, cfg.container_name) if state.get("exists") else None
        print(f"io_uring: 已启用  容器 profile: {actual or '未设置（需 start --replace）'}")
    else:
        print("io_uring: 未启用（上传服务不可用）")
    return 0


_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _open_loopback(url: str, timeout: float = 3):
    """Open a loopback URL without consulting http_proxy/https_proxy."""
    return _LOOPBACK_OPENER.open(url, timeout=timeout)


def _web_status(port: int) -> str:
    url = f"http://127.0.0.1:{port}/"
    try:
        with _open_loopback(url) as resp:
            return f"HTTP {resp.status}"
    except (urllib.error.URLError, OSError):
        return "不可达"


def _parse_hostport(value: str, default_host: str = "127.0.0.1") -> tuple:
    value = value.strip()
    if value.startswith("["):
        host, _, port = value[1:].partition("]:")
        if not port:
            raise ValueError(f"invalid address: {value!r}")
        return host, int(port)
    if ":" in value:
        host, port = value.rsplit(":", 1)
        return host or default_host, int(port)
    return default_host, int(value)


def _loopback_host(host: str) -> bool:
    return host in ("127.0.0.1", "localhost", "::1")


def cmd_bridge(args) -> int:
    """Run the compatibility bridge in the foreground for debugging.

    Managed deployments are provisioned separately by ``start`` as an
    in-container systemd service; this command installs nothing.  Virtual-volume
    metadata is on by default (disable with ``--no-virtual-volume``).  It only
    rewrites JSON-RPC metadata; it never opens block devices or changes SELinux.
    """
    import asyncio

    from fnos_bridge import BridgeProxy, BridgeState, ProviderRegistry, default_providers

    upstream_host = args.upstream_host or "127.0.0.1"
    if args.upstream_port:
        upstream_port = args.upstream_port
    else:
        cfg = _load_cfg(args)
        upstream_port = cfg.http_port
    listen_host, listen_port = _parse_hostport(args.listen)
    if not _loopback_host(listen_host):
        raise ValueError("bridge 只允许监听回环地址（127.0.0.1/localhost/::1）")
    if not _loopback_host(upstream_host):
        raise ValueError("bridge 的 upstream 只允许是回环 fnOS 端口")

    mount = args.volume_mount
    if ".." in Path(mount).parts or mount.startswith("/dev"):
        raise ValueError("--volume-mount 不能包含 .. 或指向 /dev")
    match = re.fullmatch(r"/vol([1-9][0-9]*)", mount)
    if match is None:
        raise ValueError("--volume-mount 必须是容器内的 /volN（N 为正整数，例如 /vol1）")
    volume_id = int(match.group(1))

    volumes = []
    if args.volumes_file:
        raw = Path(args.volumes_file).expanduser().read_text(encoding="utf-8")
        volumes = json.loads(raw)
        if not isinstance(volumes, list):
            raise ValueError("--volumes-file must contain a JSON list")
    state = BridgeState(
        virtual_volume=args.virtual_volume and (bool(volumes) if args.volumes_file else True),
        volumes=volumes,
        volume_name=args.volume_name,
        volume_id=volume_id,
        volume_mount=mount,
        volume_size=args.volume_size,
        volume_read_only=args.volume_read_only,
        interface_name=args.interface_name,
        interface_address=args.interface_address,
        interface_mac=args.interface_mac,
    )
    registry = ProviderRegistry(default_providers(state))
    proxy = BridgeProxy(
        listen_host,
        listen_port,
        upstream_host,
        upstream_port,
        registry,
        state,
        verbose=args.verbose,
    )

    async def _run():
        try:
            await proxy.serve_forever()
        except asyncio.CancelledError:
            pass
        finally:
            await proxy.close()

    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        print("\n已停止。")
    return 0


def cmd_logs(args) -> int:
    cfg = _load_cfg(args)
    runtime = detect_runtime(args.runtime or cfg.runtime)
    cmd = [runtime, "logs", "--tail", str(args.tail)]
    if args.follow:
        cmd.append("-f")
    cmd.append(cfg.container_name)
    return run(cmd, check=False, capture=False).returncode


def cmd_sync_access(args) -> int:
    cfg = _load_cfg(args)
    cfg.validate()
    runtime = detect_runtime(args.runtime or cfg.runtime)
    if cfg.auto_volume_access:
        mismatches = _mount_mismatches(runtime, cfg)
        if mismatches:
            raise ValueError("；".join(mismatches))
        installed = run([runtime, "exec", cfg.container_name, "cat",
                         access_service.SIM_DIR + "/volumes.json"])
        if json.loads(installed.stdout) != cfg.bridge_volumes():
            raise ValueError("容器内卷配置不一致，请先应用存储模拟配置")
    access_service.configure(cfg.container_name, runtime, cfg.auto_volume_access)
    print("目录与 ACL 自动同步已启用" if cfg.auto_volume_access else "目录与 ACL 自动同步已停用")
    return 0


def cmd_prepare_volume(args) -> int:
    cfg = _load_cfg(args)
    cfg.validate()
    runtime = detect_runtime(args.runtime or cfg.runtime)
    volume = next((v for v in cfg.volume_mounts() if v.mount == args.mount), None)
    if not volume or volume.read_only or not cfg.storage_simulation or not cfg.volume_semantics:
        raise ValueError("需要配置可写目录卷，同时启用 storage_simulation 和 volume_semantics")
    mismatches = _mount_mismatches(runtime, cfg)
    if mismatches:
        raise ValueError("；".join(mismatches))
    script = Path(__file__).with_name("prepare_volume.py").read_text(encoding="utf-8")
    result = run([runtime, "exec", "-i", cfg.container_name, "python3", "-I", "-",
                  volume.mount, str(volume.volume_id), volume.uuid, volume.name, args.user],
                 input_text=script, check=False)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "目录卷准备失败")
    print(result.stdout.strip())
    return 0


def cmd_doctor(args) -> int:
    cfg = _load_cfg(args)
    runtime = detect_runtime(args.runtime or cfg.runtime)
    checks = []

    def add(name, ok, detail):
        checks.append({"check": name, "ok": ok, "detail": detail})

    add("container runtime", True, f"{runtime} {runtime_version(runtime)}")
    add("rootless", is_rootless(runtime), "rootless" if is_rootless(runtime) else "rootful")
    cgroup_v2 = os.path.exists("/sys/fs/cgroup/cgroup.controllers")
    add("cgroup v2", cgroup_v2, "unified hierarchy" if cgroup_v2 else "cgroup v1 or not mounted")
    selinux = _selinux_mode()
    add("selinux", selinux in ("Enforcing", "not available"), selinux)
    add("image", image_exists(runtime, cfg.image), cfg.image)
    state = container_state(runtime, cfg.container_name)
    running = state.get("running", False)
    add("container", running, f"{cfg.container_name}: {state.get('status', 'missing')}")
    add("web", _web_status(cfg.http_port).startswith("HTTP"), f"port {cfg.http_port}")
    add("data dir", os.access(cfg.data_path, os.W_OK), str(cfg.data_path))
    port_free = _port_free(cfg.http_port) or running
    add("port", port_free, f"{cfg.http_port} {'free' if _port_free(cfg.http_port) else 'in use'}")

    try:
        volumes = cfg.volume_mounts()
    except ValueError as exc:
        add("volume config", False, str(exc))
        volumes = []
    for volume in volumes:
        path = Path(volume.host_path)
        readable = path.is_dir() and os.access(path, os.R_OK | os.X_OK)
        writable = (not volume.read_only) and os.access(path, os.W_OK)
        ok = readable and (writable or volume.read_only)
        mode = "ro" if volume.read_only else "rw"
        add(
            f"volume {volume.mount}",
            ok,
            f"{path} ({mode}, relabel={volume.relabel})",
        )
    if running:
        mismatches = _mount_mismatches(runtime, cfg)
        add("container mounts", not mismatches,
            "consistent" if not mismatches else "; ".join(mismatches))
        if selinux in ("Enforcing", "Permissive"):
            _check_mount_labels(container_inspect(runtime, cfg.container_name),
                                cfg.volume_specs(), add)
        for volume in volumes:
            probe = run([runtime, "exec", cfg.container_name, "sh", "-c",
                         'cd "$1" && ls -A >/dev/null', "sh", volume.mount], check=False)
            add(f"container access {volume.mount}", probe.returncode == 0,
                "可列出目录" if not probe.returncode else probe.stderr.strip())
            if cfg.volume_semantics and cfg.storage_simulation and not volume.read_only:
                script = Path(__file__).with_name("prepare_volume.py").read_text(encoding="utf-8")
                probe = run([runtime, "exec", "-i", cfg.container_name, "python3", "-I", "-",
                             "--check", str(volume.volume_id), volume.uuid],
                            input_text=script, check=False)
                add(f"native volume {volume.mount}", probe.returncode == 0,
                    "ID 和 UUID 一致" if not probe.returncode else
                    probe.stderr.strip() or "未登记，请在创建用户后运行 prepare-volume")
        if cfg.persist_postgres and cfg.persist_apps:
            accounts = _check_accounts(cfg, runtime)
            add('user and application accounts', accounts.returncode == 0,
                accounts.stdout.strip() or accounts.stderr.strip())
        if cfg.auto_volume_access:
            worker = run([runtime, "exec", cfg.container_name, "systemctl", "is-active",
                          access_service.SERVICE], check=False)
            error = run([runtime, "exec", cfg.container_name, "cat",
                         "/run/fnos-volume-access/error"], check=False)
            add("volume access sync", worker.returncode == 0 and error.returncode != 0,
                error.stdout.strip() or worker.stdout.strip())
        if cfg.volume_semantics:
            for service in VOLUME_SERVICES:
                for kind, status in (("volume_semantics", shim_status),
                                     ("perm_access", perm_shim_status)):
                    try:
                        report = status(cfg.container_name, runtime=runtime, service=service)
                        loaded = bool(report.get("loaded_in_process"))
                        detail = "已加载" if loaded else "未加载"
                        if report.get("maps_error"):
                            detail = "无法确认进程映射，" + report["maps_error"]
                        add(f"{kind} {service}", loaded, detail)
                    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
                        add(f"{kind} {service}", False, str(exc))
        if cfg.storage_simulation:
            try:
                svc = simulation_status(cfg.container_name, runtime=runtime)
                add("storage bridge", svc.get("active", False),
                    f"{svc.get('service')} volumes={len(svc.get('volumes') or [])}")
            except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
                add("storage bridge", False, str(exc))

    if runtime == "podman" and is_rootless(runtime):
        subuid = _subid_ok("/etc/subuid")
        subgid = _subid_ok("/etc/subgid")
        add("subuid", subuid, "/etc/subuid")
        add("subgid", subgid, "/etc/subgid")

    if cfg.fuse_remote_mount:
        fuse_ok = os.path.exists("/dev/fuse") and os.access("/dev/fuse", os.R_OK | os.W_OK)
        add("fuse remote mount", fuse_ok, "/dev/fuse (opt-in; grants CAP_SYS_ADMIN)")

    if cfg.io_uring:
        add("io_uring seccomp", ensure_io_uring_profile(runtime, cfg.data_path) is not None,
            "derived from the runtime default profile; SELinux stays enforcing")
    if running:
        upload = probe_upload_service(runtime, cfg.container_name)
        detail = (f"trim_upload: {upload.get('active')}"
                  f" socket={'yes' if upload.get('socket') else 'no'}")
        if upload.get("io_uring_error"):
            detail += ("; 日志仍报告 io_uring 错误，请核对 seccomp 和 SELinux AVC，"
                       "参见 docs/bridge.md")
        add("upload service", upload.get("active") is True and upload.get("socket") is True, detail)

    trimafs = _module_present("trimafs2")
    add("trimafs (expected absent)", not trimafs,
        "host kernel does not provide trimafs2; storage compatibility layer is used")

    if args.json:
        print(json.dumps(checks, indent=2, ensure_ascii=False))
    else:
        for c in checks:
            mark = "OK  " if c["ok"] else "WARN"
            print(f"[{mark}] {c['check']}: {c['detail']}")
    return 0 if all(c["ok"] for c in checks) else 1


def cmd_compat_build(args) -> int:
    kind = getattr(args, "kind", "volume")
    default_name = "perm_access.so" if kind == "perm" else "volume_semantics.so"
    output = Path(args.output or default_name)
    if kind == "perm":
        path = build_perm_shim(output, cc=args.cc)
        print(f"已构建权限兼容 shim: {path}")
        return 0
    path = build_shim(output, cc=args.cc)
    print(f"已构建兼容 shim: {path}")
    return 0


def cmd_compat_install(args) -> int:
    kind = getattr(args, "kind", "volume")
    if not args.no_restart:
        eprint(
            f"提示：安装将为 {args.service} 注入 LD_PRELOAD 并重启该服务，"
            "进行中的 Web/WebSocket 会话会短暂中断（容器本身不重启）。"
        )
    if kind == "perm":
        info = install_perm_shim(
            args.container,
            runtime=args.runtime,
            service=args.service,
            shim=Path(args.shim) if args.shim else None,
            restart=not args.no_restart,
            cc=args.cc,
        )
    else:
        info = install_shim(
            args.container,
            runtime=args.runtime,
            service=args.service,
            shim=Path(args.shim) if args.shim else None,
            restart=not args.no_restart,
            cc=args.cc,
        )
    print(json.dumps(info, indent=2, ensure_ascii=False))
    return 0


def cmd_compat_uninstall(args) -> int:
    kind = getattr(args, "kind", "volume")
    if kind == "perm":
        info = uninstall_perm_shim(
            args.container,
            runtime=args.runtime,
            services=(args.service,),
            restart=not args.no_restart,
            remove_shim=args.remove_shim,
        )
    else:
        info = uninstall_shim(
            args.container,
            runtime=args.runtime,
            services=(args.service,),
            restart=not args.no_restart,
            remove_shim=args.remove_shim,
        )
    print(json.dumps(info, indent=2, ensure_ascii=False))
    return 0


def cmd_compat_status(args) -> int:
    kind = getattr(args, "kind", "volume")
    if kind == "perm":
        info = perm_shim_status(
            args.container, runtime=args.runtime, service=args.service
        )
    else:
        info = shim_status(args.container, runtime=args.runtime, service=args.service)
    if args.json:
        print(json.dumps(info, indent=2, ensure_ascii=False))
        return 0
    for key, value in info.items():
        print(f"{key}: {value}")
    return 0


def _selinux_mode() -> str:
    try:
        return subprocess.run(["getenforce"], capture_output=True, text=True, timeout=5).stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "not available"


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def _subid_ok(path: str) -> bool:
    try:
        user = subprocess.run(["id", "-un"], capture_output=True, text=True, timeout=5).stdout.strip()
        with open(path, encoding="utf-8") as fh:
            return any(line.startswith(user + ":") for line in fh)
    except (OSError, subprocess.SubprocessError):
        return False


def _module_present(name: str) -> bool:
    try:
        proc = subprocess.run(["modinfo", name], capture_output=True, text=True, timeout=5)
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROG,
        description="将官方 fnOS 镜像转换为可在 Podman/Docker 中运行的 OCI 容器",
    )
    parser.add_argument("--version", action="version", version=f"{PROG} {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("inspect", help="检查官方 ISO 与 RootFS 载荷")
    p.add_argument("image")
    p.add_argument("--hash", action="store_true", help="计算 ISO 与载荷 SHA-256")
    p.add_argument("--rootfs", action="store_true", help="流式分析 RootFS 归档")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_inspect)

    p = sub.add_parser("build", help="构建 OCI 镜像")
    p.add_argument("image")
    p.add_argument("--tag", default="localhost/fnos-rootfs:latest")
    p.add_argument("--runtime", choices=["podman", "docker"])
    p.add_argument("--workdir", default=".work")
    p.add_argument("--compression-level", type=int, default=1, choices=range(1, 10))
    p.add_argument("--skip-hash", action="store_true", help="跳过 ISO 全文件哈希（不推荐）")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_build)

    p = sub.add_parser("init", help="生成本地部署配置")
    p.add_argument("--config")
    p.add_argument("--image")
    p.add_argument("--force", action="store_true")
    p.add_argument("--local-volume", metavar="DIR",
                   help="新配置使用独立空目录作为 /vol1（:Z），开启卷语义，Web 仅限本机")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("start", help="启动容器")
    p.add_argument("--config")
    p.add_argument("--runtime", choices=["podman", "docker"])
    p.add_argument("--replace", action="store_true")
    p.add_argument("--wait", type=int, default=0, help="等待 Web 就绪的秒数，重建和恢复默认检查 120 秒")
    p.set_defaults(func=cmd_start)

    p = sub.add_parser('backup', help='备份已正常停止的本机 Podman 实例和所有目录卷')
    p.add_argument('--config')
    p.add_argument('--output', required=True, metavar='DIR', help='尚不存在的备份目录')
    p.set_defaults(func=cmd_backup, runtime='podman')

    p = sub.add_parser('restore', help='校验可信备份，恢复到独立新目录，不启动容器')
    p.add_argument('backup', metavar='BACKUP_DIR')
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument('--verify-only', action='store_true', help='仅校验清单和文件 SHA-256')
    group.add_argument('--to', metavar='DIR', help='尚不存在的目标目录')
    p.add_argument('--name', help='新容器名，默认追加 -restored')
    p.set_defaults(func=cmd_restore)

    p = sub.add_parser('upgrade', help='停机复制到新目录并用指定本地镜像启动副本，保留原实例')
    p.add_argument('--config')
    p.add_argument('--image', required=True)
    p.add_argument('--to', required=True, metavar='DIR')
    p.add_argument('--name', help='新容器名，默认追加 -upgrade')
    p.add_argument('--wait', type=int, default=120)
    p.set_defaults(func=cmd_upgrade, runtime='podman')

    p = sub.add_parser('rollback', help='停止升级副本并启动原实例，副本的新数据不会合并')
    p.add_argument('--config', required=True, help='升级生成的副本配置')
    p.add_argument('--wait', type=int, default=120)
    p.set_defaults(func=cmd_rollback, runtime='podman')

    p = sub.add_parser("stop", help="停止容器")
    p.add_argument("--config")
    p.add_argument("--runtime", choices=["podman", "docker"])
    p.add_argument("--timeout", type=int, default=30)
    p.set_defaults(func=cmd_stop)

    p = sub.add_parser("restart", help="重启容器")
    p.add_argument("--config")
    p.add_argument("--runtime", choices=["podman", "docker"])
    p.add_argument("--timeout", type=int, default=30)
    p.set_defaults(func=cmd_restart)

    p = sub.add_parser("status", help="查看状态")
    p.add_argument("--config")
    p.add_argument("--runtime", choices=["podman", "docker"])
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("logs", help="查看容器日志")
    p.add_argument("--config")
    p.add_argument("--runtime", choices=["podman", "docker"])
    p.add_argument("--tail", type=int, default=200)
    p.add_argument("-f", "--follow", action="store_true")
    p.set_defaults(func=cmd_logs)

    p = sub.add_parser("sync-access", help="按 auto_volume_access 配置启停用户目录和 ACL 自动同步")
    p.add_argument("--config")
    p.add_argument("--runtime", choices=["podman", "docker"])
    p.set_defaults(func=cmd_sync_access)

    p = sub.add_parser("prepare-volume", help="显式登记可写目录卷并初始化指定用户目录")
    p.add_argument("--config")
    p.add_argument("--runtime", choices=["podman", "docker"])
    p.add_argument("--mount", required=True, help="已配置的目录卷，例如 /vol1")
    p.add_argument("--user", required=True, help="已创建的 fnOS 用户名")
    p.set_defaults(func=cmd_prepare_volume)

    p = sub.add_parser("doctor", help="环境与部署自检")
    p.add_argument("--config")
    p.add_argument("--runtime", choices=["podman", "docker"])
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser(
        "bridge",
        help="启动兼容桥（实验性、默认关闭；模拟系统状态与只读虚拟卷元数据）",
    )
    p.add_argument("--config")
    p.add_argument("--listen", default="127.0.0.1:5668", help="桥监听地址，仅允许回环")
    p.add_argument("--upstream-host", default="127.0.0.1")
    p.add_argument("--upstream-port", type=int, default=0, help="默认使用配置中的 http_port")
    p.add_argument(
        "--virtual-volume",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="只读虚拟卷元数据（默认启用；用 --no-virtual-volume 关闭）",
    )
    p.add_argument("--volume-name", default="vol1")
    p.add_argument("--volume-mount", default="/vol1")
    p.add_argument(
        "--volumes-file",
        help="JSON list of real /volN directory volumes (same format as the managed service)",
    )
    p.add_argument(
        "--volume-size", type=int, default=0,
        help="legacy metadata size hint; 0 measures the mount with statvfs",
    )
    p.add_argument("--volume-read-only", action=argparse.BooleanOptionalAction,
                   default=False)
    p.add_argument("--interface-name", default="eth0")
    p.add_argument("--interface-address", default="192.0.2.10")
    p.add_argument("--interface-mac", default="02:00:00:00:00:01")
    p.add_argument("-v", "--verbose", action="store_true")
    p.set_defaults(func=cmd_bridge, runtime=None)

    p = sub.add_parser(
        "compat",
        help="卷语义兼容 shim（实验性：删除拦截/回收站、POSIX ACL mask 修复）",
    )
    compat = p.add_subparsers(dest="compat_command", required=True)

    q = compat.add_parser("build", help="构建兼容 shim")
    q.add_argument("--kind", choices=["volume", "perm"], default="volume",
                   help="shim 类型：volume（回收站/ACL）或 perm（权限判定）")
    q.add_argument("--output", help="输出路径（默认 volume_semantics.so 或 perm_access.so）")
    q.add_argument("--cc", help="指定 C 编译器（默认 cc/gcc/clang）")
    q.set_defaults(func=cmd_compat_build)

    q = compat.add_parser(
        "install",
        help="把 shim 安装到已运行的容器并为单个 systemd 服务启用",
    )
    q.add_argument("--kind", choices=["volume", "perm"], default="volume")
    q.add_argument("--container", required=True)
    q.add_argument("--runtime", choices=["podman", "docker"])
    q.add_argument("--service", default="trim_main.service")
    q.add_argument("--shim", help="使用预先构建的 .so（默认现场构建）")
    q.add_argument("--no-restart", action="store_true", help="只写配置，不重启服务")
    q.add_argument("--cc", help="指定 C 编译器（默认 cc/gcc/clang）")
    q.set_defaults(func=cmd_compat_install)

    q = compat.add_parser("uninstall", help="移除 drop-in（可选删除 .so）")
    q.add_argument("--kind", choices=["volume", "perm"], default="volume")
    q.add_argument("--container", required=True)
    q.add_argument("--runtime", choices=["podman", "docker"])
    q.add_argument("--service", default="trim_main.service")
    q.add_argument("--no-restart", action="store_true")
    q.add_argument("--remove-shim", action="store_true")
    q.set_defaults(func=cmd_compat_uninstall)

    q = compat.add_parser("status", help="查看 shim 安装与加载状态")
    q.add_argument("--kind", choices=["volume", "perm"], default="volume")
    q.add_argument("--container", required=True)
    q.add_argument("--runtime", choices=["podman", "docker"])
    q.add_argument("--service", default="trim_main.service")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=cmd_compat_status)

    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except FileNotFoundError as exc:
        eprint(f"错误：{exc}")
        return 2
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        eprint(f"错误：{exc}")
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
