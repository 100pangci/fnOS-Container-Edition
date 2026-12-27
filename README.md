# fnOS-Container

<a name="project-top"></a>

<p align="center"><img src=".github/readme-banner.svg" width="100%" alt="Containers / Linux — Run fnOS in a container"></p>

<p align="center"><a href="README.en.md">English</a> · <strong>简体中文</strong></p>

<p align="center"><a href="#guide-1">当前状态</a> &nbsp; · &nbsp; <a href="#guide-3">快速开始</a> &nbsp; · &nbsp; <a href="#guide-2">系统要求</a></p>

[![unit-tests](https://github.com/100pangci/fnOS-Container-Edition/actions/workflows/tests.yml/badge.svg)](https://github.com/100pangci/fnOS-Container-Edition/actions/workflows/tests.yml)
[![License: MPL-2.0](https://img.shields.io/badge/License-MPL_2.0-brightgreen.svg)](LICENSE)
[![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue.svg)](pyproject.toml)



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

<a name="guide-1"></a>

## 当前状态

已从启动与 Web 登录验证推进到可写目录卷、用户隔离和原生应用的实际运行。
2026-12-17 在 **fnOS 1.2.1202 / Fedora 45 / rootless Podman 6.2.1 / SELinux Enforcing** 上验收了 XFS 目录卷，未挂载宿主块设备。12 月 22 日补测了已有文件只读挂载、容器重建和恢复。
项目仍处于实验阶段，请使用独立目录测试并备份重要数据。

| 能力 | 状态 |
|---|---|
| 读取官方 ISO、定位 `trimfs.tgz` | 已验证 |
| 从 ISO 流式重建 OCI 镜像 | 已验证 / 持续回归 |
| systemd 作为 PID 1 | 已验证 |
| Web 桌面（5666/5667） | 已验证 |
| 初始化与管理员账户 | 已验证 |
| 登录、桌面加载、重启后持久化 | 已验证 |
| CLI `start` 数据卷 seed 与 `restart` | 已验证 |
| 同镜像重建、冷备份恢复、升级回退 | 重建和恢复后可登录、播放音乐与影视、查看相册缩略图。升级回退使用同一镜像，跨版本迁移待验证，详见[恢复说明](docs/recovery.md) |
| 直接读取已有文件 | [只读挂载已有目录](docs/acceptance.md#直接读取已有文件)，管理员可在文件管理器内浏览、下载，内容校验通过 |
| 可写目录卷 | fnOS 1.2.1202 已验证新建、复制、移动、重命名、下载、跨用户隔离与重启持久化，支持[自动初始化和应用授权](docs/acceptance.md) |
| 回收站 / 原生 ACL（bind 目录卷） | 已验证（opt-in `volume_semantics`；trash/restore/clear 与内核级 ACL 强制实测） |
| 文件管理器上传 | 已验证网页拖拽、下载比对及签名上传 SHA-256 校验 |
| 存储元数据 | 桥默认开启，按目录所在文件系统报告容量。可写目录卷需要单独配置，不支持原生磁盘管理 |
| 远程挂载（WebDAV 客户端） | 已验证（opt-in FUSE；挂载、读取、写入成功） |
| SMB / WebDAV 共享导出 | 容器内 SMB 认证读写、删除通过；WebDAV 列目录、建目录、读写、删除及只读保护通过。尚未发布共享端口或验证局域网客户端 |
| NFS 共享 | 未启用、未验证 |
| 应用中心安装 FPK | 已验证（官方商店应用经 REST 下载、安装、启动、停止；`install_type=root` 装入 `/usr/local/apps`，`persist_apps` 持久化。卷安装型应用与 Web UI 点击流程待验证） |
| 飞牛音乐、相册、影视 | 已验证音乐扫描和播放、相册上传和缩略图、影视扫描和原画播放，详见[验收记录](docs/acceptance.md) |
| 自动卷登记与应用 ACL 同步 | 已验证，完整重启后自动补齐缺失用户目录，音乐读写与影视只读权限仍有效 |
| 嵌套 Docker / Docker Compose | 禁用 / 未验证 |
| 内核/引导升级 | 不支持（共享宿主内核） |

完整验收结果与部署方式见 [docs/acceptance.md](docs/acceptance.md)。详细分析见 [docs/architecture.md](docs/architecture.md) 与
[docs/dependency-analysis.md](docs/dependency-analysis.md)；远程挂载配置见
[docs/remote-mount.md](docs/remote-mount.md)；应用中心流程与字段见
[docs/app-center.md](docs/app-center.md)。

<a name="guide-2"></a>

## 系统要求

- Linux 宿主，推荐 Fedora Server（SELinux Enforcing）或 Debian/Ubuntu。
- Podman（优先）或 Docker；Podman 需要 cgroup v2。
- Rootless Podman 需要 `/etc/subuid`、`/etc/subgid` 中为当前用户配置从属 UID/GID。
- Python 3.9+（本项目 CLI 仅使用标准库，无第三方依赖）。
- 可写目录卷/卷语义兼容层需要宿主 C 编译工具链（`cc`、GCC 或 Clang、开发头文件），生成的共享库须与容器 libc 兼容。普通 Web 桌面模式不需要编译。
- 足够的磁盘空间：ISO 约 3 GiB，导入后的镜像与数据目录通常需要 15 GiB 以上。
- 官方 fnOS x86_64 ISO（用户自行获取）。

<a name="guide-3"></a>

## 快速开始

自行从官方渠道下载 fnOS x86_64 ISO（最近验收版本为 1.2.1202），安装 Python 3、Podman 以及 C 编译工具链后，克隆本仓库：

```bash
git clone https://github.com/100pangci/fnOS-Container-Edition.git
cd fnOS-Container-Edition
```

**推荐：新建带可写目录卷的本机测试实例。** 将 ISO 路径替换为实际文件，卷目录必须不存在或为空，且不能与持久化目录、配置文件或其他容器共享。

```bash
./fnos-container build /path/to/fnos.iso --tag localhost/fnos-rootfs:1.2.1202
./fnos-container init --image localhost/fnos-rootfs:1.2.1202 \
  --local-volume "$HOME/.local/share/fnos-test-vol1"
./fnos-container start --wait 120
```

打开 **http://localhost:5666/**，首次进入初始化页面创建超级管理员，随后登录 Web 桌面。
新建目录卷配置会自动启用存储桥、卷语义兼容层及 `auto_volume_access`，登记 `/vol1`、
创建用户私有目录并同步应用授权。请为用户选择不限额；有限容量配额尚不支持。
配置默认保存于 `~/.config/fnos-container/config.json`。设置 `XDG_CONFIG_HOME` 后，默认路径为 `$XDG_CONFIG_HOME/fnos-container/config.json`。带 `--local-volume` 初始化时，持久化目录与配置文件同级，以文件主名加 `-data` 命名，例如 `lab.json` 对应 `lab-data/`。此模式仅绑定本机 Web 端口；如需局域网访问，可修改
`web_local_only` 并重建容器，注意访问控制及防火墙。SELinux 私有标签（`:Z`）会
递归修改专用目录标签。

**本机登录飞牛账号时请保留 `localhost`。** 官方账号页可能把回传地址中的 `127.0.0.1`
改为 `localhost`，导致浏览器丢弃发给原窗口的登录结果。已有实例换入口重新登录即可。
请先在系统设置中绑定飞牛账号，再按需配置 FN Connect。见[登录排查和测试范围](docs/testing.md#飞牛账号与-fn-connect)。

已有实例不要重复运行 `init --local-volume`。请先备份数据，按
[部署与验收说明](docs/acceptance.md) 配置和启用目录卷。
只想试用 Web 桌面而不创建可写卷时，可以省略 `--local-volume`；普通初始化默认
不启用自动卷访问，Web 端口默认不限制到回环地址。

已有文件可[作为只读 `/vol2` 挂载](docs/acceptance.md#直接读取已有文件)。登录后打开 **文件管理 → 管理员视角 → 设备全部文件 → 存储空间2**，无需上传或移动原文件。

可选的 ISO 检查和部署自检：

```bash
./fnos-container inspect /path/to/fnos.iso
./fnos-container inspect /path/to/fnos.iso --rootfs --hash --json
./fnos-container doctor
./fnos-container status
```

HTTPS `https://localhost:5667/` 使用自签名证书，且直连 nginx、不经过存储桥。
当前推荐通过 HTTP 端口进行本机功能验收。

### 重建或升级前

请先[停机备份并校验](docs/recovery.md)。同镜像重建用 `start --replace`，保留原容器直到新容器通过检查。
切换镜像用 `upgrade` 在独立目录中启动副本。不要提前删除原容器，部分账户和应用文件在容器可写层中。

### 存储元数据桥（默认启用）

系统状态与目录卷元数据由容器内的
`fnos-storage-simulation.service` 提供，默认随 `start` 自动部署：

- 容器的 HTTP 端口（5668）发布到宿主 `http_port`（默认 5666），桥再转发到
  容器内 nginx 的 5666；
- 默认启用元数据桥；未配置可写卷时只提供虚拟卷元数据，配置目录卷后按实际文件系统报告容量；
- 服务由容器内 systemd 管理，`status` 会显示服务与端口发布状态。

访问 `http://localhost:5666/` 即经过模拟：设置页“设备信息”不再白屏，存储页
不再把 `/vol1` 显示为“已移除”，系统设置不再报“网络异常”。HTTPS 5667 直连
nginx，不经过模拟。

修改 `storage_simulation`、`simulation_port` 或 `simulation_volume_mount`
后，需要 `start --replace` 重建容器；`restart` 检测到端口映射不一致时会
提示。独立调试桥（不安装服务）的使用方法见 [docs/bridge.md](docs/bridge.md)。

手动桥默认也启用虚拟卷；只想使用系统状态补齐时加 `--no-virtual-volume`，
然后访问 `http://localhost:5668/`。独立的桥不会创建可写卷或用户目录；实际文件操作需要配置目录卷及卷语义兼容层。边界与扩展方式见 [docs/bridge.md](docs/bridge.md)。

## CLI 命令

| 命令 | 说明 |
|---|---|
| `inspect <iso>` | 检查 ISO 结构，显示卷标、版本、载荷路径和大小 |
| `inspect <iso> --hash` | 额外计算 ISO 和 `trimfs.tgz` 两份 SHA-256，可与 `--rootfs`、`--json` 同用 |
| `inspect <iso> --rootfs` | 流式分析 `trimfs.tgz`，报告系统版本、架构、内核、归档条目和 fstab 中的 trimafs 标记 |
| `build <iso>` | 重打包 RootFS、注入兼容层、`podman import` 为 OCI 镜像 |
| `init` | 创建本地部署配置 |
| `start [--wait SECONDS]` | 普通新建默认不等待。重建和恢复启动默认留出 120 秒检查 Web 与关键服务 |
| `stop` / `restart` | 停止/重启容器 |
| `backup --output DIR` | 将正常停止的本机 Podman 实例和目录卷备份到新目录 |
| `restore BACKUP --to DIR` | 校验备份并恢复到独立目录，可用 `--verify-only` 单独校验 |
| `upgrade --image IMAGE --to DIR` | 从停机副本切换镜像，保留原容器和数据 |
| `rollback --config DIR/config.json` | 停止升级副本并启动原实例，不合并副本写入 |
| `status [--json]` | 查看容器、Web、镜像、挂载差异和桥接状态 |
| `logs [--tail N] [-f]` | 默认查看最近 200 行。`-f` 持续跟踪日志 |
| `sync-access` | 按配置启停用户目录与应用 ACL 自动同步 |
| `prepare-volume --mount /vol1 --user USER` | 登记指定卷并为已有用户创建私有目录 |
| `doctor [--json]` | 检查运行时、读写模式、SELinux 标签、原生卷记录、兼容层及上传服务 |
| `bridge` | 手动调试系统状态与卷元数据桥；支持 `--volumes-file` 指定目录卷，托管模式由 `start` 自动部署 |
| `compat` | 手动构建、安装、卸载和检查卷语义/权限兼容库 |

查看完整参数：

```bash
./fnos-container --help
./fnos-container build --help
```

### 标准化的真实登录测试

fnOS 登录使用 WebSocket + RSA/AES 信封 + HMAC 签名。仓库内置只依赖标准库的
`fnos-client`，避免每次重新手写登录流程：

| 命令 | 说明 |
|---|---|
| `fnos-client probe` | 只检查 WebSocket、RSA 公钥与 `si`，不需要密码 |
| `fnos-client login` | 真实登录，输出脱敏摘要（不打印 token/secret） |
| `fnos-client rpc <method>` | 登录后调用任意已签名的 JSON-RPC |

```bash
PYTHONPATH=src python3 -m fnos_client --url http://127.0.0.1:5666 probe
FNOS_PASSWORD='***' PYTHONPATH=src python3 -m fnos_client \
  --url http://127.0.0.1:5666 --user your-user login
PYTHONPATH=src python3 -m fnos_client \
  --url http://127.0.0.1:5666 --user your-user --password-file /run/secrets/fnos \
  rpc stor.listStor
```

协议细节、Python API、退出码与安全注意事项见
[docs/testing.md](docs/testing.md)。密码优先通过环境变量或 0600 文件传入，
不要写入仓库或命令行参数。

## 配置

以下为普通初始化的配置示例（不含可写卷）。完整模板见 [examples/config.json](examples/config.json)，默认位置为
`~/.config/fnos-container/config.json`：

```json
{
  "version": 1,
  "image": "localhost/fnos-rootfs:1.2.1202",
  "container_name": "fnos",
  "hostname": "fnos",
  "http_port": 5666,
  "https_port": 5667,
  "web_local_only": false,
  "data_dir": "/home/user/.local/share/fnos-container",
  "runtime": null,
  "extra_ports": [],
  "persist_postgres": true,
  "persist_trim_etc": true,
  "persist_trim_var": true,
  "persist_trim_logs": true,
  "persist_docker": false,
  "persist_apps": true,
  "storage_simulation": true,
  "simulation_port": 5668,
  "simulation_volume_mount": "/vol1",
  "persist_relabel": "private",
  "media_relabel": "private",
  "volumes": [],
  "ulimit_core_zero": true,
  "media_mounts": [],
  "auto_volume_access": false,
  "volume_semantics": false,
  "storage_mode": "none",
  "loop_device": "",
  "loop_allow_sys_admin": false,
  "fuse_remote_mount": false
}
```

- `data_dir` 下会持久化 PostgreSQL、`/usr/trim/etc`、`/usr/trim/var`、日志等目录。
- `persist_apps` 默认为 true，把 `/usr/local/apps` 映射到 `data_dir/apps`。应用中心
  的“系统分区”安装（`install_type=root`）会把应用与数据放在这里；不持久化时，
  应用只存在于容器可写层，重建后会丢失。应用账户和安装元数据还需要[重建时恢复](docs/recovery.md)。
  首次启动且宿主目录为空时，
  会先从镜像拷贝一份 `/usr/local/apps` 骨架。
- `storage_simulation` 默认为 true。`start` 会把宿主 `http_port` 发布到容器内
  桥的 `simulation_port`（默认 5668），并部署
  `fnos-storage-simulation.service`；桥只改写存储/系统 JSON-RPC 元数据。
  `simulation_volume_mount` 默认为 `/vol1`，必须是 `/volN`。修改这些字段后需
  `start --replace`。
- `volumes` 用于显式配置目录卷。新实例推荐 `init --local-volume DIR`；已有实例按
  [部署与验收说明](docs/acceptance.md) 配置。`auto_volume_access` 默认 false，新建目录卷模式
  自动开启；它要求可写卷、`volume_semantics`、`storage_simulation` 及 `persist_trim_etc`，
  定期登记卷、创建用户私有目录、同步应用 ACL。停用前请按指南撤销同步授权。
- `media_mounts` 是旧式 bind mount，仅挂载目录并不会完成原生卷登记。
- `volume_semantics` 默认为 false。设为 true 时，`start`/`restart` 会向容器内的
  `trim_main.service`、`trim_upload.service`、`finder_service.service`、
  `filestor_service.service` 注入 `volume_semantics.so` 与 `perm_access.so`
  （只重启原本运行中的服务），并把两个 shim 写入容器内
  `/etc/ld.so.preload`，覆盖 `sysinfo_service`、`trim_app_center`、共享/备份
  服务以及应用中心拉起、会清空环境变量的子应用。在普通 Linux 内核上恢复
  回收站 magic、POSIX ACL mask 修复与 trimfs magic `faccessat` 权限判定；
  不涉及宿主挂载、块设备或 SELinux。未运行的一次性单元只写 drop-in，不会被
  当作副作用启动。
  权限 shim 做真实 POSIX/ACL 判定（祖先目录搜索权限、严格 ACL、符号链接
  `NOFOLLOW`），不会无条件放行。细节、验证与限制见
  [docs/volume-semantics.md](docs/volume-semantics.md) 与
  [docs/perm-access.md](docs/perm-access.md)。
- `web_local_only: true` 将 HTTP 和 HTTPS 限制在宿主 `127.0.0.1`，适合本机验收。
  默认为 false，`extra_ports` 仍按各自的映射发布。变更绑定地址需重建容器。
- `persist_relabel`、`media_relabel` 分别控制持久化目录和旧式媒体挂载。
  新式 `volumes` 每项单独设置 `relabel`，默认 `none`。专用目录用 `private`（`:Z`），
  `shared`（`:z`）允许多个容器共享标签。两者均会递归改变宿主文件标签。
  可写卷验收与权限检查见 [测试说明](docs/testing.md#可写目录卷验收)。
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

### 实验性虚拟卷例外（块设备级模拟默认关闭）

项目已明确把“让 fnOS 看到虚拟本地卷”作为**刻意保留的实验能力**，用于研究
文件管理器与应用中心对本地卷的最小依赖。这里允许的是**容器内块设备级模拟**，
它与默认安全模型分离，默认关闭，只允许在一次性测试容器中显式启用：

- 允许在容器命名空间内模拟 `/sys/block`、dm/LVM 名称、PARTUUID、挂载状态
  和容量，使 fnOS 把这些虚拟条目当作本地卷；
- 模拟对象只能是容器内的虚拟设备，不得传入、接管或格式化宿主块设备；
- 不执行宿主分区、格式化、LVM 或 device-mapper 操作；
- 不关闭 SELinux、不加载策略模块、不修改宿主文件标签；
- 不伪造许可证、登录或授权状态；
- 不承诺真实块 I/O、`trimafs`/`/fs` 语义、卷安装型应用或相册/影视可用。

当前元数据桥由默认启用的 `fnos_bridge` 回环代理实现，由 `start`
部署为容器内 systemd 服务；它只改写 JSON-RPC 元数据，不进入 `/sys`、不创建
块设备、不增加容器 capability。上述块设备级模拟仍默认关闭且未实现。运行方式
与 Provider 扩展说明见 [docs/bridge.md](docs/bridge.md)，安全边界、失败条件和
回滚方式见 [docs/virtual-volume.md](docs/virtual-volume.md)。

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
  simulation.py                 # 容器内存储模拟服务的安装/状态/卸载
  volume_compat.py              # 卷语义 shim 构建、注入与状态
  perm_compat.py                # 权限 shim 构建、注入与状态
  access_service.py             # 自动卷登记和用户/应用权限同步服务管理
  recovery.py                   # 冷备份、校验、独立恢复和升级副本
  offline.py                    # Podman 用户命名空间中的离线归档和账户恢复
  cli.py                        # 命令行入口
src/fnos_bridge/
  protocol.py                   # HTTP/WebSocket 帧与 RPC 解析
  proxy.py                      # 回环反向代理与响应改写
  providers.py                  # 可扩展的系统/存储模拟 Provider
  service.py                    # 托管模式使用的独立桥进程
src/fnos_client/
  crypto.py                     # RSA/AES/HMAC 登录信封（仅标准库）
  ws.py                         # 最小 WebSocket 客户端
  client.py                     # 登录、reqid/backId、签名 RPC
  appcenter.py                  # 应用中心 REST 客户端（不输出凭据）
  cli.py                        # probe / login / rpc 命令
src/compat/
  storage_compat.c              # 实验性卷判定探针（默认不构建、不启用）
  volume_semantics.c            # 回收站/ACL shim
  perm_access.c                 # trimfs magic faccessat 权限 shim
docs/
  architecture.md               # 架构与静态分析
  dependency-analysis.md        # 依赖与兼容性分析
  bridge.md                     # 兼容桥、Provider 与阶段 A 验证结果
  remote-mount.md               # FUSE 远程挂载配置与风险
  virtual-volume.md             # 虚拟卷实验层的安全边界与设计
  volume-semantics.md           # 回收站/ACL shim 的启用、验证与限制
  perm-access.md                # magic faccessat 权限 shim 的启用、验证与限制
  testing.md                    # 标准化真实登录/RPC 测试工具
  app-center.md                 # 应用中心 REST 流程、字段与安全边界
tests/                          # 单元测试与可选的真实登录测试
```

## 开发与测试

```bash
python3 -m pytest        # 若已安装 pytest
python3 -m unittest discover -s tests -v
```

测试不依赖官方 ISO：ISO 解析测试使用合成的目录记录，配置/运行时测试使用纯数据，
登录协议测试使用仓库内模拟的 fnOS WebSocket 服务器（RSA/AES/HMAC 全流程）。
测试覆盖兼容桥协议、Provider、代理辅助函数、登录客户端、应用中心 REST 客户端、模拟服务及目录卷访问等功能；实际运行验收见 [docs/acceptance.md](docs/acceptance.md)。
离线回归还覆盖备份校验与回滚。另有[独立实例重建测试](docs/recovery.md#验证边界)。

真实运行测试默认跳过，设置环境变量后才会连接正在运行的容器：

```bash
FNOS_URL=http://127.0.0.1:5666 FNOS_USER=your-user FNOS_PASSWORD='***' \
  python3 -m unittest tests.test_live_login -v

# 应用中心只读检查（商店与已安装列表）
FNOS_LIVE_APPCENTER=1 FNOS_URL=http://127.0.0.1:5666 FNOS_USER=your-user FNOS_PASSWORD='***' \
  python3 -m unittest tests.test_live_appcenter -v
```

工具与协议说明见 [docs/testing.md](docs/testing.md)。

跨发行版 CLI 测试（2026-11-16 实测，当时共 23 个单元测试）：

- Debian 12 基座镜像（`python:3.11-slim-bookworm`）：23 个通过；
- Ubuntu 24.04：安装 Python 3 后 23 个通过；
- Fedora：宿主环境 23 个通过。

GitHub Actions 也会在 Debian 12、Ubuntu 24.04、Fedora 上运行同一组测试。
这些结果只验证 CLI/配置的跨发行版兼容性，**不等于** fnOS 容器的真实运行验证。
真实 fnOS 启动、登录与存储实验目前只在 Fedora Server + Podman 环境完成。

## 已知限制

- 共享宿主内核：不支持 fnOS 私有内核模块、系统内核/引导升级及原生硬件管理。`trimafs`
  的 `/fs` 聚合视图仍不可用；原生磁盘、RAID、LVM 管理和块设备级模拟未实现。
- **目录卷不是原生块设备卷。** 已验证的方案是将宿主专用目录绑定为 `/vol1`，
  通过元数据桥、卷登记及用户态兼容层实现文件管理、回收站和 ACL；仅 bind mount
  或只启用元数据桥不足以获得完整功能。不要在存储管理页面格式化或修复目录卷。
  有限容量配额未实现；本次 XFS 验收使用不限额。
- 目录与应用 ACL 同步不会递归改写文件权限；已有手工 ACL、目录身份变化或组权限可能
  影响授权结果。移动或删除授权目录前先撤权并确认同步完成，参见
  [docs/acceptance.md](docs/acceptance.md)。
- 已验证系统分区型 FPK 的 REST 安装流程及飞牛音乐、相册、影视的指定功能；
  卷安装型 FPK、Web UI 点击安装、应用升级、远程挂载作为安装卷及硬件转码尚未验证。
  完整重启、同镜像重建及冷恢复后，三款应用账户和目录授权均已验证。
- 备份含账户凭据和私有数据，未加密。仅恢复可信备份。跨版本迁移仍待验证。
- SMB、WebDAV 共享导出仅在容器内完成认证读写及删除测试；尚未验证共享端口发布、
  局域网客户端访问或 NFS。共享服务需要单独启用，权限兼容层不会自动启动它们。
- 远程挂载需要显式启用 `fuse_remote_mount`（`/dev/fuse` 和高风险 `CAP_SYS_ADMIN`）。
  已验证 WebDAV 客户端读写，其他远程协议尚未逐一验收；参见
  [docs/remote-mount.md](docs/remote-mount.md)。
- 嵌套 Docker 默认禁用，Docker Compose 未验证。实验性 rootful loop 只验证了只读设备访问，
  原生卷创建及 LVM 未验证，不属于推荐部署。
- 系统运行时间等信息可能反映宿主状态（共享 `/proc`）；HTTPS 5667 直连 nginx，
  不经过存储桥。自签名证书需手动信任，如需对外提供服务请配置适当的 TLS 和访问控制。
- 跨发行版测试仅覆盖 CLI/配置等单元测试，实际 fnOS 运行验收目前在 Fedora + rootless
  Podman 上完成，其他宿主、文件系统及 Docker 运行环境仍需社区验证。

早期只读卷、块设备诊断探针等实验历史与技术细节保留在
[架构](docs/architecture.md)、[依赖分析](docs/dependency-analysis.md)、
[虚拟卷](docs/virtual-volume.md) 和 [存储桥](docs/bridge.md) 文档中。
当前部署以 [最新验收记录](docs/acceptance.md) 为准。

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

---

<p align="center"><a href="https://github.com/100pangci">100pangci</a> &nbsp; · &nbsp; <a href="#project-top">↑ fnOS-Container-Edition</a></p>
