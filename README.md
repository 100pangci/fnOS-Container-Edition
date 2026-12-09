# fnOS-Container

[![unit-tests](https://github.com/100pangci/fnOS-Container-Edition/actions/workflows/tests.yml/badge.svg)](https://github.com/100pangci/fnOS-Container-Edition/actions/workflows/tests.yml)
[![License: MPL-2.0](https://img.shields.io/badge/License-MPL_2.0-brightgreen.svg)](LICENSE)
[![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue.svg)](pyproject.toml)

[English README](README.en.md)

在 **不使用 QEMU/KVM/VirtualBox 等虚拟机** 的前提下，把用户自行下载的官方 fnOS
系统镜像转换成一个 OCI 容器镜像，让完整的 fnOS 用户空间在 Docker/Podman 中运行，
共享宿主 Linux 内核。

本项目的目标是保留 fnOS 的 Web 桌面、账户系统、文件管理、应用中心与原生应用生态，
同时把原生系统对内核模块、块设备与裸机硬件的依赖隔离在容器边界之外。

> **重要声明**
>
> - 本项目是独立的社区实验，**不是飞牛（fnOS）官方项目**，与飞牛官方无隶属或
>   背书关系。“fnOS”“飞牛”等名称和商标归其权利人所有。
> - 本项目只分发原创代码、构建工具、配置模板与文档，**不包含也不分发** fnOS 的
>   专有二进制、RootFS、系统镜像或含这些内容的 OCI 镜像。
> - 构建所需的官方 ISO 必须由用户自行从官方渠道获取并在本地使用。
> - 不使用 QEMU、KVM、VirtualBox 或其他硬件虚拟化方案。
> - 不替换、不伪造授权状态，不绕过认证。
> - 容器不会自动格式化磁盘、修改分区或重建 RAID；任何破坏性存储操作都不在项目的
>   自动化范围内。
> - 请遵守 fnOS 的许可协议与当地法律。是否允许以容器方式运行，由用户自行确认。

## 当前状态

第一阶段（容器启动与 Web/账户验证）已经打通，部分能力仍在开发中：

| 能力 | 状态 |
|---|---|
| 读取官方 ISO、定位 `trimfs.tgz` | 已验证 |
| 从 ISO 流式重建 OCI 镜像 | 已验证 / 持续回归 |
| systemd 作为 PID 1 | 已验证 |
| Web 桌面（5666/5667） | 已验证 |
| 初始化与管理员账户 | 已验证 |
| 登录、桌面加载、重启后持久化 | 已验证 |
| CLI `start` 数据卷 seed 与 `restart` | 已验证 |
| 文件管理器完整存储卷 | 未完成（WebDAV 远程挂载已验证；受限 rootful 容器只读 loop 访问已验证，fnOS 原生存储未验证） |
| 虚拟本地卷元数据（阶段 A） | 默认关闭的实验能力已验证（兼容桥；设置页可见只读 `/vol1`，文件管理未打通） |
| 远程挂载（WebDAV 客户端） | 已验证（opt-in FUSE；挂载、读取、写入成功） |
| SMB / NFS / WebDAV 共享导出 | SMB 部分验证（可列出共享；读写受 `trim_perms` 限制）；WebDAV 服务未监听；NFS 已禁用 |
| 应用中心安装 FPK | 未验证（可加载应用列表；安装需要本地 `volumeID`，远程挂载不能替代） |
| 飞牛相册 / 影视 | 未验证（依赖存储卷与缩略图，受同一限制） |
| 嵌套 Docker | 第一阶段禁用 |
| 内核/引导升级 | 不支持（共享宿主内核） |

详细分析见 [docs/architecture.md](docs/architecture.md) 与
[docs/dependency-analysis.md](docs/dependency-analysis.md)；远程挂载配置见
[docs/remote-mount.md](docs/remote-mount.md)。

## 系统要求

- Linux 宿主，推荐 Fedora Server（SELinux Enforcing）或 Debian/Ubuntu。
- Podman（优先）或 Docker；Podman 需要 cgroup v2。
- Rootless Podman 需要 `/etc/subuid`、`/etc/subgid` 中为当前用户配置从属 UID/GID。
- Python 3.9+（本项目 CLI 仅使用标准库，无第三方依赖）。
- 足够的磁盘空间：ISO 约 3 GiB，导入后的镜像与数据目录通常需要 15 GiB 以上。
- 官方 fnOS x86_64 ISO（用户自行获取）。

## 快速开始

以下命令在仓库根目录执行。先确认镜像路径：

```bash
./fnos-container inspect /path/to/fnos_Mainland-PE_x86_1.2.1000_3039.iso
```

分析 RootFS 载荷（会流式读取 `trimfs.tgz`，不修改 ISO）：

```bash
./fnos-container inspect /path/to/fnos.iso --rootfs --json
```

构建 OCI 镜像。构建过程在本地完成，不会把任何 fnOS 文件写入仓库：

```bash
./fnos-container build /path/to/fnos.iso \
  --tag localhost/fnos-rootfs:1.2.1000 \
  --workdir /var/tmp/fnos-build
```

初始化本地配置（默认写入 `~/.config/fnos-container/config.json`）：

```bash
./fnos-container init --image localhost/fnos-rootfs:1.2.1000
```

启动容器：

```bash
./fnos-container start --wait 120
```

然后打开：

- HTTP: `http://127.0.0.1:5666/`
- HTTPS: `https://127.0.0.1:5667/`（自签名证书，浏览器需手动信任）

首次访问会进入 `/system` 初始化页面，创建超级管理员账户。之后可在登录页使用该
账户进入桌面。

### 实验性兼容桥（默认关闭）

阶段 A 的系统状态与只读虚拟卷元数据通过独立回环代理实现，不由 `start` 自动
启用：

```bash
podman exec fnos sh -lc \
  'mkdir -p /vol1 && printf "bridge read-only volume\n" > /vol1/README.txt'

./fnos-container bridge --upstream-port 5666 --virtual-volume
```

然后访问 `http://127.0.0.1:5668/`。该模式修复了设置页“本机信息”白屏，并在
存储页显示一个只读 `/vol1`；文件管理器、应用安装等仍未打通。边界与扩展方式见
[docs/bridge.md](docs/bridge.md)。

## CLI 命令

| 命令 | 说明 |
|---|---|
| `inspect <iso>` | 校验 ISO、显示版本、载荷大小与 SHA-256 |
| `inspect <iso> --rootfs` | 流式分析 `trimfs.tgz`（发行版、架构、服务文件、fstab） |
| `build <iso>` | 重打包 RootFS、注入兼容层、`podman import` 为 OCI 镜像 |
| `init` | 创建本地部署配置 |
| `start` | 创建并启动容器，可选 `--wait` 等待 Web 就绪 |
| `stop` / `restart` | 停止/重启容器 |
| `status` | 显示容器与镜像状态 |
| `logs` | 查看容器日志 |
| `doctor` | 检查运行时、rootless、cgroup、SELinux、端口、subuid 等 |
| `bridge` | 启动默认关闭的兼容桥：模拟系统状态与只读虚拟卷元数据 |

查看完整参数：

```bash
./fnos-container --help
./fnos-container build --help
```

## 配置

配置文件示例见 [examples/config.json](examples/config.json)，默认位置为
`~/.config/fnos-container/config.json`：

```json
{
  "version": 1,
  "image": "localhost/fnos-rootfs:1.2.1000",
  "container_name": "fnos",
  "hostname": "fnos",
  "http_port": 5666,
  "https_port": 5667,
  "data_dir": "/home/user/.local/share/fnos-container",
  "runtime": null,
  "extra_ports": [],
  "persist_postgres": true,
  "persist_trim_etc": true,
  "persist_trim_var": true,
  "persist_trim_logs": true,
  "persist_docker": false,
  "selinux_relabel": true,
  "ulimit_core_zero": true,
  "media_mounts": [],
  "storage_mode": "none",
  "loop_device": "",
  "loop_allow_sys_admin": false,
  "fuse_remote_mount": false
}
```

- `data_dir` 下会持久化 PostgreSQL、`/usr/trim/etc`、`/usr/trim/var`、日志等目录。
- `media_mounts` 用于把宿主目录 bind mount 到容器路径，例如
  `"/srv/media:/vol01"`。当前阶段这只是一个显式挂载点，fnOS 的卷注册流程尚未完成。
- `selinux_relabel` 为 true 时，数据卷会追加 `:Z` 标签。若宿主目录需要与宿主其他
  服务共享，请改用 `:z` 或自行管理标签，并评估安全影响。
- `ulimit_core_zero` 阻止容器内崩溃服务生成 core（避免宿主 `systemd-coredump`
  被 SELinux 拒绝并弹窗）。
- `storage_mode` 默认为 `none`。设为 `loop` 时，CLI 只把用户已在宿主绑定好的
  `/dev/loopN` 传入容器，并追加 `CAP_SYS_ADMIN`；它不会执行 `losetup`、`mkfs`
  或 LVM。该模式要求 rootful、`loop_allow_sys_admin: true`，且仅接受
  `/dev/loopN`，拒绝宿主磁盘。宿主与受限 rootful 容器中的只读 loop 访问已验证；
  fnOS 原生识别、卷创建和 LVM 尚未验证。风险与步骤见
  [docs/rootful-loop-storage.md](docs/rootful-loop-storage.md)，不是默认部署方案。
- `fuse_remote_mount` 默认为 false。设为 true 时，CLI 会向容器传入宿主
  `/dev/fuse` 并追加 `CAP_SYS_ADMIN`，使 fnOS 的“文件管理 → 远程挂载”
  能通过 rclone/FUSE 挂载 SMB/WebDAV/FTP/SFTP/NFS。CLI 不会自动创建或挂载
  任何远程存储；远程配置仍由用户在 fnOS UI 中完成。已验证 rootless Podman
  下 WebDAV 远程挂载的读取与写入。该能力需要宿主 FUSE 支持，且
  `CAP_SYS_ADMIN` 属于高风险能力，默认关闭。

## 安全模型

默认部署明确不使用以下方案：

- `--privileged`
- 把宿主 `/run/podman/podman.sock` 或 `/var/run/docker.sock` 暴露给 fnOS
- 挂载宿主块设备或 `/dev/mem`
- 关闭 SELinux 或修改宿主全局 SELinux 策略来“消除报错”
- 伪造许可证、绕过登录或替换授权组件

### 实验性虚拟卷例外（默认关闭）

项目已明确把“让 fnOS 看到虚拟本地卷”作为**刻意保留的实验能力**，用于研究
文件管理器与应用中心对本地卷的最小依赖。它和默认安全模型分离，默认关闭，
只允许在一次性测试容器中启用：

- 允许在容器命名空间内模拟 `/sys/block`、dm/LVM 名称、PARTUUID、挂载状态
  和容量，使 fnOS 把这些虚拟条目当作本地卷；
- 模拟对象只能是容器内的虚拟设备，不得传入、接管或格式化宿主块设备；
- 不执行宿主分区、格式化、LVM 或 device-mapper 操作；
- 不关闭 SELinux、不加载策略模块、不修改宿主文件标签；
- 不伪造许可证、登录或授权状态；
- 不承诺真实块 I/O、`trimafs`/`/fs` 语义、应用中心安装或相册/影视可用。

阶段 A 只读元数据 PoC 由默认关闭的 `fnos_bridge` 回环代理实现；它不进入
`/sys`、不创建块设备、不增加容器 capability。运行方式与 Provider 扩展说明见
[docs/bridge.md](docs/bridge.md)，安全边界、失败条件和回滚方式见
[docs/virtual-volume.md](docs/virtual-volume.md)。

已采用的约束：

- 移除会修改宿主分区、MAC、GPIO、风扇、LED 的服务启动链接。
- 不加载 fnOS 私有内核模块（`trimafs2`）。
- 容器内禁用会崩溃循环或依赖缺失内核能力的服务，并在
  `/etc/fnos-container/compat.json` 中记录原因。
- 数据目录按需持久化，重启后账户与配置可恢复。

## 构建原理

1. 直接读取 ISO9660 + Rock Ridge 目录，定位 `trimfs.tgz`，不复制或修改原始 ISO。
2. 流式解包 `trimfs.tgz`，注入兼容层：
   - 重写 `/etc/fstab`，移除 `trimafs` 挂载；
   - 移除会在容器内造成宿主副作用或崩溃循环的 systemd wants 链接；
   - mask `upower.service`；
   - 收紧 `lshw`、`dmidecode` 权限；
   - 创建容器所需的 `/proc`、`/sys`、`/dev`、`/run` 等目录；
   - 写入 `/etc/fnos-container/compat.json` 记录全部改动。
3. 重新压缩并流式传给 `podman import`，设置 `/sbin/init` 为入口、`SIGRTMIN+3`
   为停止信号，并写入来源 ISO/载荷的 SHA-256 标签。
4. 生成构建清单（manifest），便于审计来源与补丁。

## 目录结构

```
fnos-container                  # 仓库内启动器
pyproject.toml                  # Python 包配置
src/fnos_container/
  iso.py                        # ISO9660/Rock Ridge 读取
  rootfs.py                     # RootFS 分析、兼容补丁、镜像导入
  runtime.py                    # Podman/Docker 调用封装
  config.py                     # 本地配置
  cli.py                        # 命令行入口
src/fnos_bridge/
  protocol.py                   # HTTP/WebSocket 帧与 RPC 解析
  proxy.py                      # 回环反向代理与响应改写
  providers.py                  # 可扩展的系统/存储模拟 Provider
src/compat/
  storage_compat.c              # 实验性卷判定探针（默认不构建、不启用）
docs/
  architecture.md               # 架构与静态分析
  dependency-analysis.md        # 依赖与兼容性分析
  bridge.md                     # 兼容桥、Provider 与阶段 A 验证结果
  remote-mount.md               # FUSE 远程挂载配置与风险
  virtual-volume.md             # 虚拟卷实验层的安全边界与设计
tests/                          # 单元测试
```

## 开发与测试

```bash
python3 -m pytest        # 若已安装 pytest
python3 -m unittest discover -s tests -v
```

测试不依赖官方 ISO：ISO 解析测试使用合成的目录记录，配置/运行时测试使用纯数据。
当前仓库共有 **39 个单元测试**（含兼容桥协议、Provider 与代理辅助函数测试）。

跨发行版 CLI 测试（2026-11-16 实测）：

- Debian 12 基座镜像（`python:3.11-slim-bookworm`）：23 个单元测试通过；
- Ubuntu 24.04：安装 Python 3 后 23 个单元测试通过；
- Fedora：宿主环境 23 个单元测试通过。

GitHub Actions 也会在 Debian 12、Ubuntu 24.04、Fedora 上运行同一组测试。
这些结果只验证 CLI/配置的跨发行版兼容性，**不等于** fnOS 容器的真实运行验证。
真实 fnOS 启动、登录与存储实验目前只在 Fedora Server + Podman 环境完成。

## 已知限制

- 共享宿主内核意味着 fnOS 的内核模块、内核升级、硬件管理能力不可用。
- `trimafs` 缺失导致 `/fs` 聚合视图不可用；目录绑定和诊断性兼容探针都未形成替代方案，探针已停止作为功能实现。
- fnOS 1.2.1000 没有官方目录型存储接口：`stor.create` 只接受磁盘/RAID，远程
  驱动没有 `local`。仅把宿主目录 bind mount 到 `/vol01` 不会被识别为卷；
  `mount` 元数据写入后也会显示为“已移除”，因为本地卷校验依赖 LVM/dm 块设备。
- `src/compat/storage_compat.c` 仅在一次性实例中用于诊断，已验证单靠拦截
  `is_trim_storage` 不能形成正常卷：fnOS 的卷列表来自 `/sys/block` 块设备枚举，
  实际判定参数是 `nvme0n1`、`zram0` 等设备名。该探针不会进入默认构建，也不
  作为生产兼容层。
- 默认部署仍不伪造块设备，也未找到可用的 rootless 本地卷方案。宿主及受限 rootful
  容器的只读 loop 访问已通过，但 fnOS 原生识别、卷创建和 LVM 尚未验证；
  device-mapper 是宿主全局资源，rootful loop 不能保证所有操作都局限于专用镜像，
  因此不作为默认部署。
- 项目另设默认关闭的兼容桥，通过回环 HTTP/WebSocket 代理合成或改写 JSON-RPC
  元数据。阶段 A 已验证：设置页“本机信息”正常加载，存储页显示只读 `/vol1`。
  它不模拟 `/sys/block`、不创建块设备、不执行挂载或 LVM，也不能作为生产存储或
  应用安装承诺；实现与限制见 [docs/bridge.md](docs/bridge.md)，安全边界见
  [docs/virtual-volume.md](docs/virtual-volume.md)。
- 当前本地卷只完成只读元数据 PoC。文件管理器进一步调用 `file.lsDir`、`file.ls`
  等后端接口，仍返回“无可用存储空间”；应用中心安装与飞牛相册/影视因此未验证。
  现有实验尚未找到同时满足共享宿主内核与存储隔离要求的完整方案，但不能据此
  认定所有容器化路径均不可行；`/fs` 聚合视图仍需单独解决。
- 远程挂载使用 rclone/FUSE。rootless 容器需要显式启用 `fuse_remote_mount`，
  由 CLI 传入 `/dev/fuse` 和 `CAP_SYS_ADMIN`；WebDAV 读写已验证，SMB/FTP/SFTP/NFS
  远程挂载尚未逐一验证。
- 文件管理器目前仍显示“未创建存储空间”，即使兼容桥已让设置页显示虚拟卷；
  远程挂载类别可以使用。
- 应用中心可以加载应用列表，但安装流程需要选择存储卷；远程挂载是否可作为安装卷、
  本地卷受限时的安装行为尚未验证。相册、影视等依赖存储与下载源的功能同样未验证。
- 容器内的“运行时间”等系统信息可能显示宿主数据（共享 `/proc`）。
- 自签名 HTTPS 证书需要手动信任；生产部署建议由反向代理终止 TLS。

## 安全报告

请**不要**通过公开 Issue 报告安全漏洞。使用 GitHub 的私密漏洞报告功能：

<https://github.com/100pangci/fnOS-Container-Edition/security/advisories/new>

本项目涉及 `CAP_SYS_ADMIN`、`/dev/fuse`、只读 loop 设备等高风险 opt-in 能力；
报告时请说明配置、宿主环境与复现步骤。完整说明见 [SECURITY.md](SECURITY.md)。

## 贡献

欢迎提交问题、兼容性测试报告与代码。开始前请阅读 [CONTRIBUTING.md](CONTRIBUTING.md)。

- 请勿在仓库、Issue 或 PR 中上传 fnOS 的专有文件、RootFS、镜像或密钥。
- 提交前请确保没有把个人数据、宿主路径、内网地址或代理配置写入通用文件。
- 代码修改需要附带测试；提交前运行 `python3 -m unittest discover -s tests -v`。
- 涉及存储写入、块设备、`CAP_SYS_ADMIN` 或 SELinux 的改动，请在 PR 中单独说明
  威胁模型与回滚方式。

## 许可证

本项目采用 [Mozilla Public License 2.0](LICENSE)（MPL-2.0）。

Copyright © 2026 100pangci 与贡献者。

MPL-2.0 是文件级弱 copyleft：修改的 MPL 源文件需继续以 MPL-2.0 提供，其他文件
可以与不同许可证组合。分发时请保留 `LICENSE` 与源码文件中的许可证声明。

本项目不附带任何担保；使用 fnOS 镜像、容器运行时和高风险能力产生的风险由使用者
自行承担。
