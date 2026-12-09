# SPDX-License-Identifier: MPL-2.0
"""fnos-container command line interface."""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import __version__, config as cfgmod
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
)
from .volume_compat import (
    build_shim,
    ensure_shim,
    install_shim,
    shim_status,
    uninstall_shim,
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


def _sha256_file(path: Path) -> str:
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(16 * 1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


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
    mount = cfg.simulation_volume_mount
    if re.fullmatch(r"/vol[1-9][0-9]*", mount or "") is None:
        raise ValueError("simulation_volume_mount must be /volN (N >= 1)")
    return port, mount


def _apply_storage_simulation(cfg, runtime: str, *, announce: bool = True) -> bool:
    """Install/verify the in-container metadata simulation bridge."""
    if not cfg.storage_simulation:
        return True
    try:
        port, mount = _simulation_settings(cfg)
    except ValueError as exc:
        eprint(f"错误：{exc}")
        return False
    if announce:
        eprint(
            f"启用存储模拟：容器内 {mount} 将以正常卷元数据呈现；"
            f"HTTP 端口 {cfg.http_port} 将发布到容器内桥接端口 {port}。"
        )
    try:
        info = install_simulation(
            cfg.container_name, runtime=runtime, port=port, volume_mount=mount,
        )
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        eprint(f"错误：存储模拟服务安装失败：{exc}")
        return False
    if announce:
        print(f"存储模拟: {info['action']} ({info['service']}, pid={info['pid']})")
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


def _apply_volume_semantics(cfg, runtime: str, *, announce: bool = True) -> bool:
    """Install/verify the opt-in shim when ``volume_semantics`` is enabled.

    Everything runs inside the container: a shared object under
    /usr/local/lib/fnos-container, a systemd drop-in for trim_main.service and
    one service restart.  No host mount, block device or SELinux change.
    """
    if not cfg.volume_semantics:
        return True
    if announce:
        eprint(
            "启用卷语义兼容（回收站/ACL）：将向 trim_main.service 注入 shim 并"
            "重启该服务，进行中的 Web/WebSocket 会话会短暂中断。"
        )
    try:
        info = ensure_shim(cfg.container_name, runtime=runtime)
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        eprint(f"错误：卷语义兼容安装失败：{exc}")
        return False
    if announce:
        print(f"卷语义兼容: {info['action']} ({info['shim']})")
    if not info.get("loaded_in_process"):
        eprint("错误：shim 已安装但未加载到 trim 进程，回收站/ACL 不会生效。")
        return False
    return True


def cmd_start(args) -> int:
    cfg = _load_cfg(args)
    runtime = detect_runtime(args.runtime or cfg.runtime)
    if cfg.storage_simulation:
        try:
            _simulation_settings(cfg)
        except ValueError as exc:
            eprint(f"错误：{exc}")
            return 9
    if not image_exists(runtime, cfg.image):
        eprint(f"错误：镜像不存在: {cfg.image}\n请先运行 `{PROG} build <fnos.iso> --tag {cfg.image}`")
        return 4
    existing = container_state(runtime, cfg.container_name)
    if existing["exists"]:
        eprint(f"容器 {cfg.container_name} 已存在（{existing['status']}）。使用 restart 或 --replace。")
        if not args.replace:
            return 5
        run([runtime, "rm", "-f", cfg.container_name], check=False)

    cfg.data_path.mkdir(parents=True, exist_ok=True)
    for host, container, _ in cfg.volume_specs():
        Path(host).mkdir(parents=True, exist_ok=True)

    # Seed first-start content from the image where a volume shadows it.
    seeds = {
        "postgresql": "/var/lib/postgresql",
        "trim-etc": "/usr/trim/etc",
        "trim-var": "/usr/trim/var",
        "trim-logs": "/usr/trim/logs",
    }
    if cfg.persist_apps:
        seeds["apps"] = "/usr/local/apps"
    for sub, target in seeds.items():
        host = cfg.data_path / sub
        if host.exists() and any(host.iterdir()):
            continue
        eprint(f"初始化数据目录 {sub} ...")
        if not seed_volume(runtime, cfg.image, target, str(host)):
            eprint(f"警告：{sub} 初始化失败，继续")

    loop_devices, loop_caps = cfg.storage_devices()
    if loop_devices and is_rootless(runtime):
        eprint(
            "错误：storage_mode=loop 需要 rootful Podman/Docker；当前检测到 rootless。\n"
            "该模式仅用于用户明确接受风险的一次性/专用环境，不是默认部署。"
        )
        return 7

    fuse_devices, fuse_caps = cfg.remote_mount_devices()
    if fuse_devices:
        if not os.path.exists("/dev/fuse"):
            eprint(
                "错误：fuse_remote_mount=true 需要宿主提供 /dev/fuse。\n"
                "请确认内核 FUSE 支持已启用；本工具不会加载内核模块或修改宿主。"
            )
            return 8
        if not os.access("/dev/fuse", os.R_OK | os.W_OK):
            eprint(
                "错误：当前用户无法读写 /dev/fuse。\n"
                "请检查设备权限，或由管理员为运行容器的用户授予访问权限。"
            )
            return 8

    devices = list(loop_devices)
    for device in fuse_devices:
        if device not in devices:
            devices.append(device)
    cap_add = list(loop_caps)
    for capability in fuse_caps:
        if capability not in cap_add:
            cap_add.append(capability)

    spec = RunSpec(
        runtime=runtime,
        name=cfg.container_name,
        image=cfg.image,
        hostname=cfg.hostname,
        http_port=cfg.http_port,
        https_port=cfg.https_port,
        extra_ports=cfg.extra_ports,
        container_http_port=cfg.simulation_port if cfg.storage_simulation else 5666,
        volumes=cfg.volume_specs(),
        environment={"container": "podman"},
        ulimit_core_zero=cfg.ulimit_core_zero,
        devices=devices,
        cap_add=cap_add,
    )
    cmd = build_run_args(spec)
    eprint("启动: " + " ".join(cmd))
    proc = run(cmd)
    cid = (proc.stdout or "").strip()[:12]
    print(f"容器已启动: {cid}")

    if cfg.storage_simulation and not _apply_storage_simulation(cfg, runtime):
        return 9
    if cfg.volume_semantics and not _apply_volume_semantics(cfg, runtime):
        return 9

    if args.wait:
        deadline = time.time() + args.wait
        url = f"http://127.0.0.1:{cfg.http_port}/"
        while time.time() < deadline:
            try:
                with _open_loopback(url) as resp:
                    if resp.status in (200, 302):
                        print(f"Web 已就绪: {url}")
                        return 0
            except (urllib.error.URLError, ConnectionError, TimeoutError, OSError):
                pass
            time.sleep(2)
        eprint(f"警告：{args.wait} 秒内 Web 未就绪，请检查 `{PROG} logs`")
        return 6
    return 0


def cmd_stop(args) -> int:
    cfg = _load_cfg(args)
    runtime = detect_runtime(args.runtime or cfg.runtime)
    run([runtime, "stop", "-t", str(args.timeout), cfg.container_name], check=False)
    print("已停止")
    return 0


def cmd_restart(args) -> int:
    cfg = _load_cfg(args)
    runtime = detect_runtime(args.runtime or cfg.runtime)
    want = cfg.simulation_port if cfg.storage_simulation else 5666
    published = _published_container_port(runtime, cfg.container_name, cfg.http_port)
    if published is not None and published != want:
        eprint(
            f"错误：容器当前的 HTTP 端口发布为 5666->{published}，与"
            f"`storage_simulation={'true' if cfg.storage_simulation else 'false'}`"
            f" 所需的 {want} 不一致。请运行 `{PROG} start --replace` 重建容器。"
        )
        return 9
    run([runtime, "restart", "-t", str(args.timeout), cfg.container_name], check=False)
    print("已重启")
    if cfg.storage_simulation and not _apply_storage_simulation(cfg, runtime):
        return 9
    if cfg.volume_semantics and not _apply_volume_semantics(cfg, runtime):
        return 9
    return 0


def cmd_status(args) -> int:
    cfg = _load_cfg(args)
    runtime = detect_runtime(args.runtime or cfg.runtime)
    state = container_state(runtime, cfg.container_name)
    web = _web_status(cfg.http_port)
    semantics = {"enabled": cfg.volume_semantics}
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
        if cfg.storage_simulation:
            try:
                simulation["service"] = simulation_status(
                    cfg.container_name, runtime=runtime)
            except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
                simulation["error"] = str(exc)
    if args.json:
        simulation["effective"] = (
            simulation["published_container_port"] == simulation["container_http_port"]
        )
        print(json.dumps(
            {"container": state, "web": web, "image": cfg.image,
             "storage_simulation": simulation, "volume_semantics": semantics},
            indent=2,
            ensure_ascii=False,
        ))
        return 0
    print(f"镜像: {cfg.image}")
    print(f"容器: {cfg.container_name}  状态: {state['status']}")
    if state.get("pid"):
        print(f"PID: {state['pid']}")
    print(f"Web: http://127.0.0.1:{cfg.http_port}/  ({web})")
    print(f"HTTPS: https://127.0.0.1:{cfg.https_port}/")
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
    else:
        print("存储模拟: 未启用（存储页可能显示“已移除”，系统信息可能报网络异常）")
    if cfg.volume_semantics:
        shim = semantics.get("shim") or {}
        active = shim.get("loaded_in_process")
        print(f"卷语义兼容: 已启用  运行中加载: {'是' if active else '否'}")
    else:
        print("卷语义兼容: 未启用（回收站/原生 ACL 需显式开启）")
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

    state = BridgeState(
        virtual_volume=args.virtual_volume,
        volume_name=args.volume_name,
        volume_id=volume_id,
        volume_mount=mount,
        volume_size=args.volume_size,
        volume_read_only=True,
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
    add("selinux", True, selinux)
    add("image", image_exists(runtime, cfg.image), cfg.image)
    state = container_state(runtime, cfg.container_name)
    running = state.get("running", False)
    add("container", running, f"{cfg.container_name}: {state.get('status', 'missing')}")
    add("web", _web_status(cfg.http_port).startswith("HTTP"), f"port {cfg.http_port}")
    add("data dir", os.access(cfg.data_path, os.W_OK), str(cfg.data_path))
    port_free = _port_free(cfg.http_port) or running
    add("port", port_free, f"{cfg.http_port} {'free' if _port_free(cfg.http_port) else 'in use'}")

    if runtime == "podman" and is_rootless(runtime):
        subuid = _subid_ok("/etc/subuid")
        subgid = _subid_ok("/etc/subgid")
        add("subuid", subuid, "/etc/subuid")
        add("subgid", subgid, "/etc/subgid")

    if cfg.fuse_remote_mount:
        fuse_ok = os.path.exists("/dev/fuse") and os.access("/dev/fuse", os.R_OK | os.W_OK)
        add("fuse remote mount", fuse_ok, "/dev/fuse (opt-in; grants CAP_SYS_ADMIN)")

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
    output = Path(args.output)
    path = build_shim(output, cc=args.cc)
    print(f"已构建兼容 shim: {path}")
    return 0


def cmd_compat_install(args) -> int:
    if not args.no_restart:
        eprint(
            f"提示：安装将为 {args.service} 注入 LD_PRELOAD 并重启该服务，"
            "进行中的 Web/WebSocket 会话会短暂中断（容器本身不重启）。"
        )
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
    info = uninstall_shim(
        args.container,
        runtime=args.runtime,
        service=args.service,
        restart=not args.no_restart,
        remove_shim=args.remove_shim,
    )
    print(json.dumps(info, indent=2, ensure_ascii=False))
    return 0


def cmd_compat_status(args) -> int:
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
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("start", help="启动容器")
    p.add_argument("--config")
    p.add_argument("--runtime", choices=["podman", "docker"])
    p.add_argument("--replace", action="store_true")
    p.add_argument("--wait", type=int, default=0, help="等待 Web 就绪的秒数")
    p.set_defaults(func=cmd_start)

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
    p.add_argument("--volume-size", type=int, default=8 * 1024**3)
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

    q = compat.add_parser("build", help="构建 volume_semantics.so")
    q.add_argument("--output", default="volume_semantics.so")
    q.add_argument("--cc", help="指定 C 编译器（默认 cc/gcc/clang）")
    q.set_defaults(func=cmd_compat_build)

    q = compat.add_parser(
        "install",
        help="把 shim 安装到已运行的容器并为单个 systemd 服务启用",
    )
    q.add_argument("--container", required=True)
    q.add_argument("--runtime", choices=["podman", "docker"])
    q.add_argument("--service", default="trim_main.service")
    q.add_argument("--shim", help="使用预先构建的 .so（默认现场构建）")
    q.add_argument("--no-restart", action="store_true", help="只写配置，不重启服务")
    q.add_argument("--cc", help="指定 C 编译器（默认 cc/gcc/clang）")
    q.set_defaults(func=cmd_compat_install)

    q = compat.add_parser("uninstall", help="移除 drop-in（可选删除 .so）")
    q.add_argument("--container", required=True)
    q.add_argument("--runtime", choices=["podman", "docker"])
    q.add_argument("--service", default="trim_main.service")
    q.add_argument("--no-restart", action="store_true")
    q.add_argument("--remove-shim", action="store_true")
    q.set_defaults(func=cmd_compat_uninstall)

    q = compat.add_parser("status", help="查看 shim 安装与加载状态")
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
    except (ValueError, RuntimeError) as exc:
        eprint(f"错误：{exc}")
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
