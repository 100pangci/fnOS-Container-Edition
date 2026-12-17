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
| 可写目录卷 | fnOS 1.2.1202 已验证新建、复制、移动、重命名、下载、跨用户隔离与重启持久化，支持[自动初始化和应用授权](docs/acceptance.md) |
| 回收站 / 原生 ACL（bind 目录卷） | 已验证（opt-in `volume_semantics`；trash/restore/clear 与内核级 ACL 强制实测） |
| 文件管理器上传 | 已验证网页拖拽、下载比对及签名上传 SHA-256 校验 |
| 存储元数据 | 桥默认开启，按目录所在文件系统报告容量。可写目录卷需要单独配置，不支持原生磁盘管理 |
| 远程挂载（WebDAV 客户端） | 已验证（opt-in FUSE；挂载、读取、写入成功） |
| SMB / NFS / WebDAV 共享导出 | 容器内 SMB 认证读写、删除通过。WebDAV 列目录、建目录、读写和删除通过。NFS 未启用 |
| 应用中心安装 FPK | 已验证（官方商店应用经 REST 下载、安装、启动、停止；`install_type=root` 装入 `/usr/local/apps`，`persist_apps` 持久化。卷安装型应用与 Web UI 点击流程待验证） |
| 飞牛音乐、相册、影视 | 已验证音乐扫描和播放、相册上传和缩略图、影视扫描和原画播放，详见[验收记录](docs/acceptance.md) |
| 嵌套 Docker | 第一阶段禁用 |
| 内核/引导升级 | 不支持（共享宿主内核） |

详细分析见 [docs/architecture.md](docs/architecture.md) 与
[docs/dependency-analysis.md](docs/dependency-analysis.md)；远程挂载配置见
[docs/remote-mount.md](docs/remote-mount.md)；应用中心流程与字段见
[docs/app-center.md](docs/app-center.md)。

<a name="guide-2"></a>

## 系统要求

- Linux 宿主，推荐 Fedora Server（SELinux Enforcing）或 Debian/Ubuntu。
- Podman（优先）或 Docker；Podman 需要 cgroup v2。
- Rootless Podman 需要 `/etc/subuid`、`/etc/subgid` 中为当前用户配置从属 UID/GID。
- Python 3.9+（本项目 CLI 仅使用标准库，无第三方依赖）。
- 足够的磁盘空间：ISO 约 3 GiB，导入后的镜像与数据目录通常需要 15 GiB 以上。
- 官方 fnOS x86_64 ISO（用户自行获取）。

<a name="guide-3"></a>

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

### 可写目录卷

新部署使用 `init --local-volume <独立空目录>` 会开启 `auto_volume_access`，
自动登记卷、创建用户私有目录，并将应用目录授权同步到 POSIX ACL。旧配置默认关闭。请先阅读[部署和验收说明](docs/acceptance.md)。

### 存储元数据模拟（默认启用）

阶段 A 的系统状态与只读虚拟卷元数据由容器内的
`fnos-storage-simulation.service` 提供，默认随 `start` 自动部署：

- 容器的 HTTP 端口（5668）发布到宿主 `http_port`（默认 5666），桥再转发到
  容器内 nginx 的 5666；
- 虚拟卷元数据默认启用，无需任何额外参数；
- 服务由容器内 systemd 管理，`status` 会显示服务与端口发布状态。

访问 `http://127.0.0.1:5666/` 即经过模拟：设置页“设备信息”不再白屏，存储页
不再把 `/vol1` 显示为“已移除”，系统设置不再报“网络异常”。HTTPS 5667 直连
nginx，不经过模拟。

修改 `storage_simulation`、`simulation_port` 或 `simulation_volume_mount`
后，需要 `start --replace` 重建容器；`restart` 检测到端口映射不一致时会
提示。独立调试仍可手动启动桥（不安装服务）：

```bash
podman exec fnos sh -lc \
  'mkdir -p /vol1 && printf "bridge read-only volume\n" > /vol1/README.txt'

./fnos-container bridge --upstream-port 5666
```

手动桥默认也启用虚拟卷；只想使用系统状态补齐时加 `--no-virtual-volume`，
然后访问 `http://127.0.0.1:5668/`。该模式只修复元数据，文件管理器、应用安装
等仍未打通。边界与扩展方式见 [docs/bridge.md](docs/bridge.md)。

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
| `sync-access` | 按配置启停用户目录与应用 ACL 自动同步 |
| `prepare-volume` | 登记指定卷并为已有用户创建私有目录 |
| `doctor` | 检查运行时、读写模式、SELinux 标签、原生卷记录、兼容层及上传服务 |
| `bridge` | 手动调试兼容桥：模拟系统状态与只读虚拟卷元数据（虚拟卷默认启用，`--no-virtual-volume` 关闭；托管模式由 `start` 自动部署） |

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
  --url http://127.0.0.1:5666 --user ywpc login
PYTHONPATH=src python3 -m fnos_client \
  --url http://127.0.0.1:5666 --user ywpc --password-file /run/secrets/fnos \
  rpc stor.listStor
```

协议细节、Python API、退出码与安全注意事项见
[docs/testing.md](docs/testing.md)。密码优先通过环境变量或 0600 文件传入，
不要写入仓库或命令行参数。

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
  应用只存在于容器可写层，`--replace`/重建镜像后会丢失。首次启动且宿主目录为空时，
  会先从镜像拷贝一份 `/usr/local/apps` 骨架。
- `storage_simulation` 默认为 true。`start` 会把宿主 `http_port` 发布到容器内
  桥的 `simulation_port`（默认 5668），并部署
  `fnos-storage-simulation.service`；桥只改写存储/系统 JSON-RPC 元数据。
  `simulation_volume_mount` 默认为 `/vol1`，必须是 `/volN`。修改这些字段后需
  `start --replace`。
- `media_mounts` 用于把宿主目录 bind mount 到容器路径，例如
  `"/srv/media:/vol01"`。当前阶段这只是一个显式挂载点，fnOS 的卷注册流程尚未完成。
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

阶段 A 只读元数据 PoC 由默认启用的 `fnos_bridge` 回环代理实现，由 `start`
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
当前仓库共有 **78 个单元测试**（含兼容桥协议、Provider、代理辅助函数、登录客户端、应用中心 REST 客户端、模拟服务单元与回环探测）。

真实登录测试默认跳过，设置环境变量后才会连接正在运行的容器：

```bash
FNOS_URL=http://127.0.0.1:5666 FNOS_USER=ywpc FNOS_PASSWORD='***' \
  python3 -m unittest tests.test_live_login -v

# 应用中心只读检查（商店与已安装列表）
FNOS_LIVE_APPCENTER=1 FNOS_URL=http://127.0.0.1:5666 FNOS_USER=ywpc FNOS_PASSWORD='***' \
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

- 共享宿主内核意味着 fnOS 的内核模块、内核升级、硬件管理能力不可用。
- `trimafs` 缺失导致 `/fs` 聚合视图不可用；目录绑定和诊断性兼容探针都未形成替代方案，探针已停止作为功能实现。
- fnOS 1.2.1000 没有官方目录型存储接口：`stor.create` 只接受磁盘/RAID，远程
  驱动没有 `local`。仅把宿主目录 bind mount 到 `/vol01` 不会被识别为卷；
  不经过模拟桥时，`mount` 元数据写入后仍显示为“已移除”，因为本地卷校验依赖
  LVM/dm 块设备。默认元数据桥只改变前端展示，不改变这一真实后端判定。
- `src/compat/storage_compat.c` 仅在一次性实例中用于诊断，已验证单靠拦截
  `is_trim_storage` 不能形成正常卷：fnOS 的卷列表来自 `/sys/block` 块设备枚举，
  实际判定参数是 `nvme0n1`、`zram0` 等设备名。该探针不会进入默认构建，也不
  作为生产兼容层。
- 默认部署仍不伪造块设备，也未找到可用的 rootless 本地卷方案。宿主及受限 rootful
  容器的只读 loop 访问已通过，但 fnOS 原生识别、卷创建和 LVM 尚未验证；
  device-mapper 是宿主全局资源，rootful loop 不能保证所有操作都局限于专用镜像，
  因此不作为默认部署。
- 项目默认启用元数据模拟桥，通过容器内回环 HTTP/WebSocket 代理合成或改写
  JSON-RPC 元数据。阶段 A 已验证：系统设置完整加载，桌面与存储页不再显示
  “已移除”，只读 `/vol1` 可见。桥只模拟元数据，不模拟 `/sys/block`、不创建
  块设备、不执行挂载或 LVM，也不能作为生产存储或文件管理/卷安装的承诺；
  实现与限制见 [docs/bridge.md](docs/bridge.md)，安全边界见
  [docs/virtual-volume.md](docs/virtual-volume.md)。
- 当前本地卷只完成只读元数据 PoC。文件管理器进一步调用 `file.lsDir`、`file.ls`
  等后端接口，仍返回“无可用存储空间”；卷安装型应用与飞牛相册/影视因此未验证
  （系统分区型应用的 REST 安装流程已验证，见 [docs/app-center.md](docs/app-center.md)）。
  现有实验尚未找到同时满足共享宿主内核与存储隔离要求的完整方案，但不能据此
  认定所有容器化路径均不可行；`/fs` 聚合视图仍需单独解决。
- 远程挂载使用 rclone/FUSE。rootless 容器需要显式启用 `fuse_remote_mount`，
  由 CLI 传入 `/dev/fuse` 和 `CAP_SYS_ADMIN`；WebDAV 读写已验证，SMB/FTP/SFTP/NFS
  远程挂载尚未逐一验证。
- 文件管理器目前仍显示“未创建存储空间”，即使兼容桥已让设置页显示虚拟卷；
  远程挂载类别可以使用。
- 应用中心的 REST 安装流程已验证：官方 `install_type=root` 应用可下载、安装、
  启动、停止和卸载；Web UI 点击安装、卷安装型应用、远程挂载作为安装卷尚未验证。
  相册、影视等依赖存储与缩略图的功能同样未验证。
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

---

<p align="center"><a href="https://github.com/100pangci">100pangci</a> &nbsp; · &nbsp; <a href="#project-top">↑ fnOS-Container-Edition</a></p>
