# fnOS-Container

在 **不使用 QEMU/KVM/VirtualBox 等虚拟机** 的前提下，把用户自行下载的官方 fnOS
系统镜像转换成一个 OCI 容器镜像，让完整的 fnOS 用户空间在 Docker/Podman 中运行，
共享宿主 Linux 内核。

本项目的目标是保留 fnOS 的 Web 桌面、账户系统、文件管理、应用中心与原生应用生态，
同时把原生系统对内核模块、块设备与裸机硬件的依赖隔离在容器边界之外。

> **重要声明**
>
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
| 文件管理器完整存储卷 | 未完成（远程挂载已验证；本地存储卷提供 opt-in rootful loop 配置，未验证） |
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
  `/dev/loopN`，拒绝宿主磁盘。风险与步骤见
  [docs/rootful-loop-storage.md](docs/rootful-loop-storage.md)，当前**未验证**，
  不是默认部署方案。
- `fuse_remote_mount` 默认为 false。设为 true 时，CLI 会向容器传入宿主
  `/dev/fuse` 并追加 `CAP_SYS_ADMIN`，使 fnOS 的“文件管理 → 远程挂载”
  能通过 rclone/FUSE 挂载 SMB/WebDAV/FTP/SFTP/NFS。CLI 不会自动创建或挂载
  任何远程存储；远程配置仍由用户在 fnOS UI 中完成。已验证 rootless Podman
  下 WebDAV 远程挂载的读取与写入。该能力需要宿主 FUSE 支持，且
  `CAP_SYS_ADMIN` 属于高风险能力，默认关闭。

## 安全模型

本项目明确不使用以下方案：

- `--privileged`
- 把宿主 `/run/podman/podman.sock` 或 `/var/run/docker.sock` 暴露给 fnOS
- 挂载宿主块设备或 `/dev/mem`
- 关闭 SELinux 或修改宿主全局 SELinux 策略来“消除报错”
- 伪造许可证、绕过登录或替换授权组件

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
src/compat/
  storage_compat.c              # 实验性卷判定探针（默认不构建、不启用）
docs/
  architecture.md               # 架构与静态分析
  dependency-analysis.md        # 依赖与兼容性分析
  remote-mount.md               # FUSE 远程挂载配置与风险
tests/                          # 单元测试
```

## 开发与测试

```bash
python3 -m pytest        # 若已安装 pytest
python3 -m unittest discover -s tests -v
```

测试不依赖官方 ISO：ISO 解析测试使用合成的目录记录，配置/运行时测试使用纯数据。

跨发行版 CLI 测试（2026-11-16 实测）：

- Debian 12 基座镜像（`python:3.11-slim-bookworm`）：23 个单元测试通过；
- Ubuntu 24.04：安装 Python 3 后 23 个单元测试通过；
- Fedora：宿主环境 23 个单元测试通过。

GitHub Actions 也会在 Debian 12、Ubuntu 24.04、Fedora 上运行同一组测试。
这些结果只验证 CLI/配置的跨发行版兼容性，**不等于** fnOS 容器的真实运行验证。
真实 fnOS 启动、登录与存储实验目前只在 Fedora Server + Podman 环境完成。

## 已知限制

- 共享宿主内核意味着 fnOS 的内核模块、内核升级、硬件管理能力不可用。
- `trimafs` 缺失导致 `/fs` 聚合视图不可用；存储兼容层仍在开发。
- fnOS 1.2.1000 没有官方目录型存储接口：`stor.create` 只接受磁盘/RAID，远程
  驱动没有 `local`。仅把宿主目录 bind mount 到 `/vol01` 不会被识别为卷；
  `mount` 元数据写入后也会显示为“已移除”，因为本地卷校验依赖 LVM/dm 块设备。
- `src/compat/storage_compat.c` 仅在一次性实例中用于诊断，已验证单靠拦截
  `is_trim_storage` 不能形成正常卷：fnOS 的卷列表来自 `/sys/block` 块设备枚举，
  实际判定参数是 `nvme0n1`、`zram0` 等设备名。该探针不会进入默认构建，也不
  作为生产兼容层。
- 在“不伪造块设备、不触碰宿主磁盘”的约束下，文件管理器完整卷目前没有可行
  的 rootless 方案。专用 loop 镜像 + rootful 也不是安全保证：fnOS 需要 LVM，
  而 device-mapper 是宿主全局资源，容器内 LVM 可能扫描或影响宿主存储；该路径
  需要用户明确接受风险，不能作为默认部署。
- 因此在共享宿主内核的容器模型下，本地卷、应用中心安装、飞牛相册/影视的完整
  功能无法同时满足所有安全约束；要获得完整功能需要放宽约束或改用项目排除的
  虚拟机方案。
- 远程挂载使用 rclone/FUSE。rootless 容器需要显式启用 `fuse_remote_mount`，
  由 CLI 传入 `/dev/fuse` 和 `CAP_SYS_ADMIN`；WebDAV 读写已验证，SMB/FTP/SFTP/NFS
  远程挂载尚未逐一验证。
- 文件管理器目前仍显示“未创建存储空间”，这是本地卷未完成的预期状态；远程挂载
  类别可以使用。
- 应用中心可以加载应用列表，但安装流程需要选择存储卷；远程挂载是否可作为安装卷、
  本地卷受限时的安装行为尚未验证。相册、影视等依赖存储与下载源的功能同样未验证。
- 容器内的“运行时间”等系统信息可能显示宿主数据（共享 `/proc`）。
- 自签名 HTTPS 证书需要手动信任；生产部署建议由反向代理终止 TLS。

## 贡献

欢迎提交问题、兼容性测试报告与代码。请勿在仓库、Issue 或 PR 中上传 fnOS 的
专有文件、RootFS、镜像或密钥。提交前请确保没有把个人数据或宿主路径写入通用配置。

## 许可证

待定（TBD）。在许可证确定前，请勿将本项目用于再分发场景。
