# fnOS 容器化依赖分析

本文档分析官方 fnOS 1.2.1000 用户空间在共享宿主内核的 OCI 容器中运行时所依赖的
组件，并说明每一项依赖的容器化策略、已知限制与验证状态。分析对象来自用户本地提供的
官方 ISO，仓库不包含镜像、RootFS 或其中任何专有文件。

- 分析镜像：`fnos_Mainland-PE_x86_1.2.1000_3039.iso`
- RootFS 载荷：`trimfs.tgz`（3072 MiB 量级，GNU tar + gzip）
- 基础系统：Debian 12 bookworm、systemd 252、内核包 `6.18.18.c1186-trim`
- 运行目标：Podman（优先）/ Docker，Fedora Server + SELinux Enforcing 为首要验证环境

## 1. 依赖分层

fnOS 的运行依赖可以分成五层，容器化难度依次上升：

| 层 | 内容 | 共享内核容器可行性 |
|---|---|---|
| L1 用户空间运行时 | Debian 用户态、systemd、glibc、Python、PostgreSQL、nginx | 可行 |
| L2 fnOS 自有服务 | `trim_init`、`trim_main`、`usersrv`、`accountsrv`、`filestor_service` 等 | 基本可行，需逐项处理宿主交互 |
| L3 内核接口 | `/dev/trim`、`trimafs`、netlink、nfsd、OVS datapath、KVM | 大多不可行或需宿主配合 |
| L4 存储模型 | `/volNN`、`/fs`、`mount` 表、块设备/分区/RAID | 需兼容层，不能直接复用原生路径 |
| L5 硬件 | GPIO、风扇、LED、GPU/NPU、网卡 MAC、传感器 | 不可行，需禁用或降级 |

结论：L1 与大部分 L2 可以在容器内原生运行；L3/L4/L5 必须显式隔离、替代或禁用，
并要让 fnOS 的服务在缺失这些能力时仍能保持 Web、账户、文件管理的基本可用性。

## 2. 内核与硬件依赖

### 2.1 `trimafs` 聚合文件系统

- fstab 原始条目：`trimafs /fs trimafs defaults 0 0`
- 内核模块：`trimafs2`（alias `fs-trimafs`），随 fnOS 内核提供，宿主内核没有。
- 影响：`/fs` 是所有用户卷的聚合视图；`/fs/1000/{ftp,nfs,smb,webdav}` 是用户共享
  目录；文件管理器、缩略图、回收站、应用数据目录都可能通过 `/fs` 访问。
- 当前策略：构建时重写 `/etc/fstab`，移除 `trimafs` 行；不使用 `--privileged`；
  不尝试在宿主加载来源不明的内核模块。
- 状态：已确认缺失；`/fs` 聚合视图的替代方案尚未完成，目录绑定和本地卷实验都不能替代 `trimafs` 语义。

### 2.2 `/dev/trim` 与 `sysdiag`

多个服务在启动时打印：

```
can not change I/O privilege level. errno: 1
can not probe trim dev
```

它们尝试打开 fnOS 私有设备节点或提升 I/O 优先级。容器内不可用，但服务继续运行。
策略：不映射 `/dev/trim`，不授予 `CAP_SYS_RAWIO`/`CAP_SYS_ADMIN` 来“修复”该报错；
这是宿主硬件管理能力，不属于容器职责。

### 2.3 块设备、分区与 RAID

`trim_init`、`dsmgr`、`storage_service` 等包含分区、格式化、RAID 重建路径。容器
**不得**自动触发这些操作。构建阶段移除/禁用直接引用块设备的启动单元；运行时通过
宿主目录 bind mount 提供存储，不把 `/dev/sdX`、`/dev/nvmeXnY` 传入容器。

### 2.4 虚拟化与网络数据面

| 组件 | 依赖 | 容器策略 |
|---|---|---|
| libvirtd / KVM | `/dev/kvm`、宿主内核模块 | 禁用；本项目不提供虚拟机能力 |
| DPDK | hugepages、物理网卡、VFIO | 禁用 |
| Open vSwitch | 内核 datapath 或 userspace vSwitch | 禁用；不使用 OVS |
| nfs-server | 内核 `nfsd`/`lockd` | 禁用内核 NFS 服务；后续以用户态导出或宿主挂载替代 |
| SMB | `smbd` 用户态 + 内核文件系统接口 | 部分验证：`smbd` 可运行并手动导出目录，`smbclient` 可列共享/目录；匿名读写被 `trim_perms` 拒绝，需 fnOS 用户/ACL 配置 |
| WebDAV | rclone/FUSE 远程挂载客户端；用户态 `webdav` 共享导出服务（5005/5006） | 远程挂载客户端已验证（rootless + `/dev/fuse` + `CAP_SYS_ADMIN`，WebDAV 读写成功）；共享导出服务未监听，需先配置共享 |
| NFS | 内核 `nfsd`/`lockd` | 单元 `nfs-server` 已 disabled，容器内无 `nfsd` 进程 |

### 2.5 硬件管理

GPIO、PWM 风扇、机箱 LED、MAC 地址修改、Mali GPU 固件、NVIDIA/Intel GPU 工具、
`lshw`/`dmidecode` 等硬件枚举工具在容器中要么无设备，要么触发宿主 SELinux 拒绝。
构建阶段禁用相关 systemd wants 链接，并将 `lshw`、`dmidecode` 设为不可执行；
`upower` 通过 mask 阻止 D-Bus 激活。每一项都在
`/etc/fnos-container/compat.json` 中记录原因。

## 3. 系统服务依赖矩阵

下表按“容器内是否保留”分类。服务名来自镜像内 systemd unit。

### 3.1 保留并已验证启动

| 服务 | 作用 | 容器内依赖 |
|---|---|---|
| `trim_init` | fnOS 初始化、目录与运行时准备 | 需 PostgreSQL；不得触碰块设备 |
| `trim_main` | 主控服务、Unix socket 协调 | 依赖 `trim_init`、`rpc_broker` |
| `trim_nginx` | Web 入口（80/443，运行时改为 5666/5667） | 配置由 `trim` 重写，监听端口需匹配 |
| `usersrv` | 用户/组、登录认证、shadow 解析 | 读取 `/etc/shadow`；本容器内为 root |
| `accountsrv` | 账户事件与 D-Bus 信号 | 依赖 PostgreSQL、`trim_main` |
| `sysinfo_service` | 主机信息、资源状态 | 部分字段来自宿主 `/proc`，共享内核下显示宿主运行时间 |
| `filestor_service` | 文件索引与存储服务 | 存储路径 `/vol*`、`/fs` 未就绪时功能受限 |
| `rpc_broker` | 服务间 RPC 总线 | Unix socket |
| `postgresql@15-main` | `trim`、`appcenter` 等数据库 | 数据目录必须持久化 |
| `trim_app_center` | 应用中心后端 | 需要 PostgreSQL、下载源、FPK 安装路径 |
| `trim_license` | 许可证状态 | 不伪造/不绕过；仅使用官方镜像内状态 |
| `trim_tfa` | 两步验证 | 依赖邮件/安全邮箱配置 |
| `trim_connect` | FN Connect 远程访问 | 出站网络；容器网络需 NAT |
| `trim_sharelink` | 分享链接 | 文件存储路径 |
| `trim_sac` | 系统管理/告警 | 部分内核接口缺失时降级 |

### 3.2 禁用或隔离

| 单元/服务 | 原因 | 处理 |
|---|---|---|
| `resize-rootfs` | 修改宿主分区表与文件系统 | 移除 wants 链接 |
| `set_gpio-init`、`pwm-fancontrol`、`led-set` | GPIO/风扇/LED | 移除 wants 链接 |
| `system_setmac` | 修改宿主网卡 MAC | 移除 wants 链接 |
| `maligpu-fw-symlink` | GPU 固件 | 移除 wants 链接 |
| `dpdk`、`openvswitch-switch` | 内核数据面 | 移除 wants 链接 |
| `containerd`、`docker`、`dockermgr`、`dsmgr` | 嵌套容器/存储管理 | 第一阶段禁用 |
| `libvirtd`、`libvirt-guests` | KVM | 禁用 |
| `nfs-server` | 内核 nfsd | 禁用 |
| `upower` | 宿主电源管理，触发 remount 拒绝 | mask 到 `/dev/null` |
| `console-setup` | 无虚拟控制台 | 移除 wants 链接 |
| `account-service` | 上游空 unit | 移除空链接 |
| `trim_file_monitor` | 缺少 trimafs 时 SIGABRT 循环 | 移除 wants 链接 |
| `auto_thumbnailer` | 依赖存储池 watch | 移除 wants 链接 |
| `trim_trashbind` | 依赖 `/fs` 与卷视图 | 移除 wants 链接 |

注意：禁用服务的目的不是“消除报错”，而是这些服务在共享内核容器中确实缺少所需的
内核/硬件前提，继续运行会造成崩溃循环或宿主级副作用。每项均记录原因。

## 4. 存储依赖

### 4.1 原生存储模型

- 卷挂载点：`/vol00`、`/vol01`、`/vol02`、`/vol%u`
- 用户共享根：`/fs/1000/{ftp,nfs,smb,webdav}`
- 应用路径：`/usr/local/apps/@appcenter/<app>`、`/var/apps/<app>`、
  `@appconf`、`@appdata`、`@apphome`
- 元数据：PostgreSQL `trim` 库的 `mount`、`storage`、`user_storage` 等表

fnOS 的存储服务假定卷由内核块设备、分区、文件系统和 `mount` 表共同描述。容器内
没有这些块设备，因此不能直接复用原生“创建存储空间”流程。

### 4.2 当前存储策略与实验结果

当前策略：

1. 构建时移除 `trimafs` fstab 行，避免 `fs.mount` 失败导致 maintenance。
2. `media_mounts` 可将宿主目录 bind mount 到用户指定的容器路径；这只提供目录访问，
   不会把目录注册为 fnOS 本地卷，也不会实现 `/fs` 聚合。
3. 不自动创建、格式化、修复或重建任何存储。
4. 文件管理器可在“未创建存储空间”状态下启动。已有实验确认，bind mount、写入
   `mount` 元数据及单独拦截卷判定函数都不足以形成正常卷；没有已验证的卷注册方案。

实验结果：

1. 把宿主目录直接 bind mount 到 `/vol01` 后，文件管理器仍提示“请先创建存储
   空间”；“外接存储”与“管理员视角”均为空。
2. 向 `mount` 表插入 `id=1`、随机 UUID、`state=0`、`pool_type=0` 后，
   `stor.getUserStorage` 能返回该记录，但状态为 `removed`，存储空间管理页面
   显示“已移除”。
3. `is_trim_storage`（`libndev.so`）检查 device-mapper 设备与 LVM 名称，本地
   卷必须来自 LVM/dm 块设备，bind mount 或伪造 UUID 无法成为正常卷。
4. 远程挂载由 rclone + FUSE 实现。容器内默认无 `/dev/fuse`；仅传入
   `--device /dev/fuse` 时，rootless 容器中的 FUSE 挂载仍返回
   `Operation not permitted`。同时增加 `--cap-add SYS_ADMIN` 后 FUSE 挂载成功；
   在一次性实例中通过“文件管理 → 远程挂载 → WebDAV”创建 `compat-remote`，
   挂载点为 `/vol02/1000-1-376d3ec4`（`fuse.rclone`），读取和写入均成功。
5. 协议服务实测（2026-11-16）：`nfs-server` 为 disabled，容器内无 `nfsd`；
   WebDAV 共享导出服务未监听 5005/5006（未配置共享），`OPTIONS /` 返回连接拒绝。

表结构参考：

- `mount(id, uuid, comment, sync_speed_min, sync_speed_max, stripe_cache_size,
  warn_frsize, grow, state, pool_type)`
- `user_storage(uid, stor_uuid, disable)`
- `storage(...)` 用于远程/云存储，含 `mount_path`、`driver`、`addition` 等字段

方向 1 调研结论（官方目录型接口）：

1. `stor.create` 只接受 `{disks, level, start, size, name}`，没有目录/路径参数；
2. 远程挂载驱动只有 FTP/SFTP/SMB/WebDAV/NFS，没有 `local` 目录驱动；
3. `is_trim_storage` 依赖 `dm-` 前缀与 `/sys/block/<dev>/dm/name` 中的 `trim_`
   名称，`/dev/disk/by-partuuid/%s` 说明卷记录与块设备 PARTUUID 绑定；
4. 因此 fnOS 1.2.1000 不存在“把任意目录注册为存储空间”的官方接口。

动态验证结论（2026-11-16）：

- 一次性容器中通过运行时 `LD_PRELOAD` 注入 `trim_main`/`trim_init` 后，
  `is_trim_storage` 的实际参数是 `nvme0n1`、`zram0` 等 `/sys/block` 设备名；
- 创建 `/vol01` 与 `/dev/disk/by-partuuid/<uuid> -> /vol01` 并写入 `mount`
  记录后，`stor.getUserStorage` 仍返回 `state:"removed"`；
- `stor_fill_from_db` 只生成“数据库中但设备未挂载”的记录，正常卷由
  `stor_list` → `list_block_device` 从 `/sys/block` 枚举块设备生成；
- 因此只拦截卷判定函数不足以形成正常卷。要形成正常卷必须呈现块设备条目。
  默认部署不允许伪造 `/sys/block`，也不允许让真实宿主块设备通过校验。项目把
  **块设备级**虚拟卷模拟明确列为默认关闭的实验例外：只允许在一次性容器命名
  空间内模拟虚拟块设备、dm/LVM 名称、PARTUUID 与挂载状态，不得传入或接管宿主
  块设备。阶段 A 的 JSON-RPC 元数据桥不属于该例外，它默认启用但只改写元数据；
  边界与失败条件见 [virtual-volume.md](virtual-volume.md)。

即使采用“专用 loop 镜像 + rootful”，仍有一个无法用命名空间隔离的风险：

- 已分析的卷识别路径涉及 `trim_` LVM 名称；形成这种设备布局需要 LVM 或
  等价的 device-mapper 操作，但尚未证明这些操作必须在容器内执行。
  宿主预建卷能否满足 fnOS 的枚举、挂载和状态恢复仍待验证；
- device-mapper 是宿主内核的全局资源，LVM 默认扫描宿主 `/dev` 下的 PV/VG；
  容器内创建的 `trim_*` 设备也会出现在宿主 `/dev/mapper`；
- 可以通过 `lvm.conf` 的 `devices/filter` 限制扫描范围，但无法把 dm 变成
  按容器隔离的命名空间；误操作仍可能影响宿主 LVM/存储；
- 因此 rootful loop 不能作为“只影响专用镜像”的安全保证，也不能作为默认部署。

可选路径（均需用户明确接受风险并单独评估）：

- rootful + 专用 loop + 严格 LVM filter：需要宿主没有冲突的 LVM、容器内只允许
  指定 loop 设备、不传递宿主磁盘；仍无法消除 dm 全局性风险。
- rootful + `/dev/fuse` 或挂载能力：只用于远程挂载，必须单独做威胁建模。
- 宿主侧 SMB/NFS/WebDAV 导出：容器内仍按远程存储接入，不改变本地卷模型。
- 接受限制：文件管理器完整卷、卷安装型应用与相册/影视功能保持不支持；
  系统分区型应用的 REST 安装流程已单独验证。

应用中心安装的静态证据：

- 前端安装流程包含 `selectVolume` 和 `volumeID` 参数，手动安装上传 FPK 时也会
  携带 `volumeID`；
- 后端包含 `VOLUME_UNAVAILABLE`、`ensureFreeSpace`、`/var/apps/<app>`、
  `/usr/local/apps/@appcenter/<app>` 等路径与错误码；
- 安装请求结构体要求 `VolumeID int`，后端调用 `ensureFreeSpace`；远程挂载的
  storage id 以 `cloud_%d` 形式出现，不是本地 VolumeID。静态证据表明远程挂载
  不能替代本地卷作为应用安装目标；
- 因此 FPK 安装需要可用的本地 fnOS 存储卷；飞牛相册/影视作为应用中心应用，
  同样受该限制。

结论：已有静态与动态实验尚未找到同时满足“共享宿主内核”与“存储隔离”要求的
完整本地卷方案。只读 loop 已在宿主及受限 rootful 容器中验证可访问，但 fnOS 是否
识别该设备、宿主预建卷能否满足枚举与恢复、以及 LVM 操作的影响范围仍未验证。
因此目前不能承诺文件管理器完整卷、卷安装型应用或相册/影视可用（系统分区型
应用的 REST 安装流程已在 [app-center.md](app-center.md) 单独验证），也不能据此
断言所有容器化路径都不可行。`trimafs` 的 `/fs` 聚合视图仍是独立问题。

项目刻意保留一个**块设备级**虚拟卷实验层（默认关闭、尚未实现），用于验证
“模拟 `/sys/block` 与块设备元数据”能否让 fnOS 把容器目录当作本地卷。阶段 A
另外采用默认启用的回环 JSON-RPC 兼容桥实现只读元数据 PoC：系统设置正常加载，
桌面与存储页不再显示“已移除”；但文件管理器的 `file.ls*` 仍由后端返回无存储
错误，块设备枚举与 `/fs` 语义也未模拟。阶段 A 不改变上述默认结论，也不是生产
方案；允许范围与禁止项见 [virtual-volume.md](virtual-volume.md)，实现见
[bridge.md](bridge.md)。

后续阶段需要解决：

- 按 [rootful-loop-storage.md](rootful-loop-storage.md) 先核查启动存储行为，再以
  只读专用 loop 观察 fnOS 原生枚举；任何存储初始化和写入实验另行评估。
- 本地卷路线成立后，再验证卷状态、`/volNN` 读写、重启恢复及应用中心安装。
- 独立评估 `/fs` 聚合、权限、文件事件、缩略图和回收站是否有可行替代方案。
- 共享协议继续验证服务导出路径与认证；SMB 当前仅验证列举，匿名读写受 `trim_perms` 限制。

### 4.3 数据库持久化

`/var/lib/postgresql` 必须使用命名卷或宿主目录持久化，否则首次初始化后账户与配置
会在容器重建时丢失。已验证：账户创建后重启容器，登录仍然成功。

## 5. 网络依赖

| 依赖 | 说明 | 容器策略 |
|---|---|---|
| netlink/rtnetlink | NetworkManager、MAC 修改、接口管理 | 容器内只管理自身网络命名空间；不授予宿主网络管理能力 |
| Avahi/mDNS | 局域网发现 | 可运行，但广播受容器网络模式限制 |
| unbound | 本地 DNS | 可运行；上游解析走容器网络 |
| WireGuard/隧道 | 远程访问 | 需 `CAP_NET_ADMIN` 或宿主侧配置；不在第一阶段 |
| Docker bridge/OVS | 嵌套容器网络 | 第一阶段禁用 |
| FN Connect | 出站 HTTPS | 依赖容器出站 NAT；不得暴露宿主管理接口 |

宿主设置了 `http_proxy`/`https_proxy` 时，若通过 `podman run -e` 注入容器，容器内
的 `127.0.0.1:<宿主代理端口>` 指向容器自身，通常不可用。CLI 不注入代理变量；排障时应使用
`curl --noproxy '*'` 或显式清除代理环境。

## 6. 账户、认证与会话

### 6.1 组成

- `/etc/passwd`、`/etc/group`、`/etc/shadow`：Linux 账户与口令哈希。
- `usersrv`：解析 shadow、用户/组管理、`user.login` WebSocket 处理器。
- `accountsrv`：账户事件、D-Bus 信号（`trim.user.signal`）。
- PostgreSQL `trim` 库：`users`（uid、permset、disablechangepasswd）、`userdata`、
  `groups`、`longtoken` 等。
- 登录协议：WebSocket `wss://host/websocket?type=main`，前端将
  `{user, password, deviceName, deviceType, did, stay, ...}` 放入加密信封
  （RSA + AES），服务端返回 `user.login` 结果。

### 6.2 已验证事实

- 初始化页面路径为 `/system`，字段为 `#hostname`、`#user`、`#password`、
  `#passwordAgain`，提交请求为 `user.add1000`（含 `setAdmin: true`）。
- 初始化成功后 `/etc/shadow`、`/etc/passwd` 与 `users` 表均产生记录。
- 登录成功后可进入完整 Web 桌面（文件管理、系统设置、应用中心、Docker、备份、
  资源管理、日志、回收站）。
- 容器重启后账户与口令仍然有效，登录可重复成功。

### 6.3 已观察到的异常

在一次测试中，账户已存在且 `/etc/shadow` 哈希与用户提供的口令一致，但登录返回
`errno 131072`（前端映射为 `shared.passwordError`）。使用标准密码管理工具以同一
口令重写 shadow 后登录立即恢复。该现象说明 `usersrv` 可能缓存了初始化前的 shadow
视图，或初始化期间 shadow 更新与认证服务之间存在竞态；不是口令错误。构建/部署
工具不应伪造认证，也不应绕过登录；遇到同类问题时，应通过标准密码/账户管理流程
修复并记录。

## 7. 运行时与安全依赖

### 7.1 systemd 与 cgroup

- fnOS 使用 systemd 252，容器需 `--systemd=always`，宿主必须为 cgroup v2。
- Rootless Podman 需要 `/etc/subuid`、`/etc/subgid` 为当前用户分配范围。
- 容器的 PID 1 必须是 `/sbin/init`；`STOPSIGNAL SIGRTMIN+3` 用于干净关机。

### 7.2 权限最小化

| 权限/挂载 | 用途 | 是否采用 |
|---|---|---|
| `--privileged` | 无差别开放宿主设备 | **禁止** |
| 宿主 `/run/podman/podman.sock` | 控制宿主容器 | **禁止** |
| `/dev/kvm`、`/dev/mem` | 虚拟化/物理内存 | **禁止** |
| 宿主块设备 `/dev/sd*`、`/dev/nvme*` | 存储管理 | **禁止** |
| JSON-RPC 元数据合成/改写 | 兼容桥（阶段 A） | **默认启用（仅元数据）**；`start` 将其部署为容器内 systemd 服务，并把 HTTP 端口发布到桥；只读 PoC 已验证；不进入 `/sys`、不创建块设备、不增加 capability，详见 [bridge.md](bridge.md) |
| 虚拟 `/sys/block`、dm/LVM 名称、PARTUUID 元数据 | 虚拟卷实验层（阶段 A 未使用） | **默认禁止**；仅在默认关闭、一次性容器的实验模式下允许，尚未实现；不得接管宿主块设备，详见 [virtual-volume.md](virtual-volume.md) |
| `CAP_SYS_ADMIN` | 挂载/命名空间管理 | **默认禁止**；仅 `fuse_remote_mount=true` 时授予，用于 FUSE 远程挂载（已验证 WebDAV） |
| `/dev/fuse` | rclone/FUSE 远程挂载 | 仅 `fuse_remote_mount=true` 时传入；rootless + `CAP_SYS_ADMIN` 下已验证 WebDAV 读写 |
| `--ulimit core=0:0` | 阻止崩溃服务生成 core 并触发宿主 coredump 处理 | 采用 |
| 数据卷 `:Z` | SELinux 重标签 | 采用（可配置） |
| 自定义 SELinux 策略 | 精确允许少量宿主访问 | 后续阶段评估 |

### 7.3 SELinux

在 Fedora Enforcing 下，容器内服务崩溃生成 core 时，宿主 `systemd-coredump` 处理
core 会被拒绝（`signull`）；`upowerd` 的 remount、`lshw` 的目录读取也会产生 AVC。
第一阶段通过消除触发源（禁用崩溃循环服务、mask `upower`、收紧硬件工具权限、
`core=0`）保持 Enforcing，不关闭 SELinux、不修改宿主全局策略。90 秒观察窗口内未再
出现新的 setroubleshoot 弹窗。

## 8. 验证状态总表

| 项目 | 状态 | 证据 |
|---|---|---|
| 跨发行版 CLI 单元测试 | 已验证（CLI 层） | Debian 12 基座、Ubuntu 24.04、Fedora 宿主各 23 个测试通过；不代表 fnOS 完整运行 |
| ISO/Rock Ridge 解析 | 已验证 | `inspect --rootfs` 正确输出载荷、版本、内核、fstab |
| 从 ISO 重建镜像 | 已验证 | build2 镜像启动成功，初始化/登录/桌面通过 |
| systemd PID 1 启动 | 已验证 | 核心服务 active |
| Web 5666/5667 | 已验证 | HTTP 200，页面标题「飞牛 fnOS」 |
| 初始化页面 | 已验证 | `/system` 表单与 `user.add1000` 请求 |
| 登录与桌面 | 已验证 | test-user / tester 均可进入桌面 |
| 重启持久化 | 已验证 | 重启后登录成功 |
| SELinux 弹窗 | 已止血 | 禁用触发源 + core=0；未关闭 Enforcing |
| 文件管理器/本地卷 | 未完成 | 显示「未创建存储空间」；受限 rootful 容器只读 loop 访问已验证，fnOS 原生识别与卷创建未验证 |
| 远程挂载（WebDAV 客户端） | 已验证 | rootless + `/dev/fuse` + `CAP_SYS_ADMIN`；`compat-remote` 挂载、读取、写入成功 |
| SMB/NFS/WebDAV 共享导出 | 部分验证 | SMB 可列共享/目录，匿名读写被 `trim_perms` 拒绝；NFS 已禁用；WebDAV 共享服务未监听 5005/5006（未配置共享） |
| 应用中心安装 | 部分验证 | 系统分区型 `install_type=root` 应用 REST 下载/安装/启停/卸载已验证；Web UI 点击与卷安装型未验证；远程挂载（`cloud_%d`）不能替代本地卷 |
| 飞牛相册 | 未验证 | 依赖存储与缩略图 |
| 嵌套 Docker | 未实现 | 第一阶段禁用 |
| 升级/内核包 | 未实现 | 内核升级在共享内核下不可行，需禁用 |

## 9. 后续工作

1. 本地卷：已确认 bind mount、`mount` 元数据和单独的判定函数拦截不足以形成正常卷；
   目录型官方接口不存在。受限容器只读 loop 访问已验证，下一步按
   [rootful-loop-storage.md](rootful-loop-storage.md) 观察 fnOS 原生枚举；LVM 初始化和
   存储写入仍未验证。远程挂载的 WebDAV 客户端已在 opt-in FUSE 模式下验证，SMB/FTP/
   SFTP/NFS 远程挂载尚待逐一验证。
2. 本地卷路径成立后，再验证应用中心 FPK 安装所需的路径、权限与网络；远程挂载是否
   可作为安装卷仍未验证。
3. 为 SELinux 编写最小策略或文档化容器标签方案，避免依赖禁用服务。
4. 嵌套 Docker 仅在有明确隔离方案时启用，不暴露宿主 socket。
5. 升级路径：禁止容器内内核/引导更新，应用与用户空间更新需独立评估。
