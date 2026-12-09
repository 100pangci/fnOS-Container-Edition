# fnOS-Container 架构分析（第一阶段）

> 状态：基于官方镜像 `fnos_Mainland-PE_x86_1.2.1000_3039.iso` 的实际解包与静态取证。
> 本文档只记录可从镜像内文件、配置、符号与脚本中验证的事实；推断内容会明确标注。
> 运行验证结果在文末单独列出，未通过运行验证的结论不会被标注为“已验证”。

## 1. 调查对象与校验和

| 项目 | 值 |
|---|---|
| 官方镜像 | `fnos_Mainland-PE_x86_1.2.1000_3039.iso` |
| 镜像大小 | 3,771,187,200 字节（3.51 GiB） |
| 镜像 SHA-256 | `3e49c161f6f8debc5935b01526dde537bfc19f8f632adcc438c9f570ced5ec8b` |
| 卷标 | `TRIM install` |
| 文件系统 | ISO 9660（Joliet）+ El Torito + isohybrid MBR |
| 系统载荷 | `/trimfs.tgz`，3,035,691,722 字节 |
| 载荷 SHA-256 | `176085b724bfa5f09ace8702b0ece920753773ca76c25267af953be42a4431fe` |
| 载荷版本 | `trimfs.conf`: `trimfs_version=V1.2.1000` |
| 解包后大小 | `trimfs_size=7983933440` 字节（约 7.4 GiB） |

ISO 结构：

```text
/trimfs.tgz              真正的 fnOS 文件系统载荷（gzip tar）
/config/trimfs.conf      载荷版本与大小
/install.amd/vmlinuz     Debian 安装器内核
/install.amd/initrd.gz   安装器 initrd
/install.amd/gtk/        图形安装器
/dists/trixie/           安装器使用的 Debian trixie 软件包索引
/firmware/               安装器固件包
/boot/grub/              BIOS 启动配置
/EFI/                    UEFI 启动文件
```

关键区分：**ISO 中的 Debian 安装器（trixie）不是 fnOS 运行环境**。fnOS 的实际用户空间在
`trimfs.tgz` 中，其基础发行版是 **Debian 12 bookworm**（`/etc/os-release`）。

`trimfs.tgz` 是一个完整 RootFS 归档，顶层包含
`./usr ./var ./etc ./opt ./root ./share ./fs ./boot ./home ./media ./mnt ./srv`，
但归档中**不包含** `/proc`、`/sys`、`/dev`、`/run`、`/tmp` 这些运行时目录，也没有
`initrd.img-6.18.18.c1186-trim` 之外的旧内核文件。构建 OCI 镜像时必须补齐运行时目录。

## 2. 系统基础

| 项目 | 实际值 | 证据 |
|---|---|---|
| 发行版 | Debian GNU/Linux 12 (bookworm) | `etc/os-release` |
| systemd | 252（`252.39-1~deb12u1`），unified cgroup | `usr/bin/systemctl --version` |
| 实际内核 | 6.18.18.c1186-trim | `boot/vmlinuz-6.18.18.c1186-trim`（`/boot` 中唯一内核） |
| 其他内核包 | 6.12.18-trim 已安装但 `/boot` 无对应文件 | `var/lib/dpkg/status`、`boot/` |
| 内核模块 | 7,677 个 `.ko`（含 trimafs2） | `lib/modules/*` |
| dpkg 包数 | 1,371 | `var/lib/dpkg/status` |
| fnOS 包 | `trim` 1.2.1000、`trim-repo-release`、`firmware-linux-trim`、linux-*-trim | `var/lib/dpkg/status` |
| 主机名 | `trim` | `etc/hostname` |
| machine-id | 空文件（首次启动生成） | `etc/machine-id` |
| fnOS 软件源 | `https://repo.fnnas.com/repo 1.2.3 main` | `etc/apt/sources.list.d/trim_repo.list` |
| 时区 | Asia/Shanghai | `etc/postgresql/15/main/postgresql.conf`、`etc/timezone` |
| 架构 | x86-64 | `file usr/trim/bin/*` |

## 3. 启动链

### 3.1 systemd 层级

fnOS 在标准 systemd 之上增加了一层 `trim_*` 服务。关键顺序（来自 unit 的
`After=`/`Before=`）：

```text
sysinit.target
├── resize-rootfs.service        (basic.target.wants，可能修改宿主分区)
├── set_gpio-init.service        (sysinit.target.wants，GPIO)
├── pwm-fancontrol.service       (sysinit.target.wants，风扇 PWM)
├── trim_nic_name_consistency    (Before=sysinit.target，网卡重命名)
└── system_setmac.service        (Before=network-pre.target，设置 MAC)

rc-local.service
└── trim_init.service            (/usr/trim/bin/triminit，oneshot)
    └── trim_main.service        (/usr/trim/bin/trim，常驻主进程)
        ├── rpc_broker.service
        ├── sysinfo_service.service
        ├── usersrv.service
        ├── filestor_service.service
        ├── finder_service.service
        ├── extdev_service.service
        ├── dsmgr / dockermgr / docker
        ├── accountsrv.service   (另需 postgresql@15-main)
        ├── trim_app_center.service (另需 postgresql、trim_sac)
        ├── trim_nginx.service   (另需 system_startup)
        └── 其他 trim_* 服务
```

`/usr/trim/bin/triminit` 是 not stripped 的 C++ 二进制，可读符号包括：
`mount_storage(bool)`、`mount_trimafs()`、`mount_filesystem()`、`init_rsa_key()`、
`init_sshd_key()`、`init_nginx_key()`、`init_downloadkey()`、`init_trim_machine_id()`、
`init_trim_key_enc_file()`、`do_zpool_import_mount()`、`fix_volume_mountpoint_perm()`、
`del_volume_mountpoint()`。字符串中可见：

- `mount -o trimacl -t trimafs trimafs /fs`
- `host=/var/run/postgresql user=postgres dbname=trim`
- `SELECT id,sync_speed_min,sync_speed_max,stripe_cache_size from mount WHERE uuid=$1`
- `/usr/trim/bin/mdadm --run /dev/%s`
- `btrfs`、`zpool`

即 `triminit` 负责：挂载 trimafs 聚合视图、挂载卷（含 mdadm/ZFS 导入）、初始化
RSA/SSH/nginx/下载密钥、读写 machine-id、修正卷挂载点权限。

### 3.2 fstab 与 trimafs

`etc/fstab` 包含：

```text
UUID=64d78d60-45d2-4680-901b-14bda0c7b281 / ext4 errors=remount-ro 0 1
UUID=643B-5904 /boot/efi vfat umask=0077 0 1
/dev/sr0 /media/cdrom0 udf,iso9660 user,noauto 0 0
trimafs /fs trimafs defaults 0 0
```

`trimafs` 不是宿主通用文件系统：`lib/modules/6.18.18.c1186-trim/kernel/fs/trimafs2/trimafs2.ko.xz`
的模块元数据为：

```text
description=TRIM aggregate stacking filesystem
alias=fs-trimafs
license=GPL
```

因此 fnOS 的 `/fs` 视图依赖其自带内核模块。**容器共享宿主内核，宿主没有
`trimafs2` 时无法挂载 `/fs`**，这是本项目最关键的兼容性障碍之一。

### 3.3 首次启动脚本

- `usr/trim/bin/resize-rootfs.sh`（basic.target）：会根据启动介质与磁盘大小，
  直接对根分区执行 `fdisk` 重分区 + `resize2fs`/`btrfs resize`。**在容器中运行会
  修改宿主磁盘分区表，必须禁用。**
- `usr/trim/bin/system_startup.sh`：修复 dpkg status 备份、删除升级临时目录、
  生成 nginx 自签名证书、必要时 `depmod -a`。
- `etc/rc.local`：当前为空。
- `usr/trim/bin/run_trim.sh`：`pkill -x trim` 后后台启动 `/usr/trim/bin/trim`。

## 4. 服务拓扑

`etc/systemd/system/multi-user.target.wants` 中启用的 fnOS 服务（共 90+ 个链接）包括：

- 核心：`trim_init`、`trim_main`、`rpc_broker`、`sysinfo_service`、`usersrv`、
  `accountsrv`、`account-service`（空 unit）、`trim_app_center`、`trim_nginx`、
  `trim_sac`、`trim_license`、`trim_tfa`、`trim_connect`、`trim_sharelink`、
  `trim_open_gateway`、`trim_http_cgi`、`trim_upload`、`trim_file_monitor`、
  `trim_trashbind`、`trim_diskpowerd`、`trim_raid_check`。
- 文件/存储：`filestor_service`、`finder_service`、`dsmgr`、`extdev_service`、
  `share_service`、`smbd`、`nmbd`、`winbind`、`ctdb`、`smbftpd`、`webdav`、
  `cloud_storage_dav`、`minidlna`、`upnp`、`wsdd2`、`nfs-server`、`rpcbind`。
- 账户/系统：`accountsrv`、`usersrv`、`security_service`、`postgresql`、
  `resmon`/`resmon_service`、`eventlogger_service`、`ipblocker`、`sysdiag`、
  `sysrestore`、`system_info`、`system_shutdown`、`system_startup`、`updatemgr`。
- 容器：`containerd`、`docker`、`dockermgr`、`openvswitch-switch`、`dpdk`。
- 硬件/网络：`avahi-daemon`、`avahi`、`NetworkManager`、`networking`、
  `wpa_supplicant`、`ModemManager`、`lm-sensors`、`smartmontools`、`nut`、
  `mdmonitor`、`led-set`、`pwm-fancontrol`、`set_gpio-init`、`maligpu-fw-symlink`。
- 虚拟化：`libvirtd`、`libvirt-guests`、`machines.target`。

服务单元的重要特征：

| 服务 | 行为 | 容器影响 |
|---|---|---|
| `trim_main.service` | `/usr/trim/bin/trim`，Restart=always | 核心主进程，必须运行 |
| `trim_init.service` | `/usr/trim/bin/triminit`，oneshot | 挂载 trimafs/卷；容器内需替代 |
| `trim_nginx.service` | `/usr/trim/nginx/sbin/nginx`，forking | Web 入口，必须运行 |
| `accountsrv.service` | 依赖 PostgreSQL，Unix socket | 账户/登录，必须运行 |
| `trim_app_center.service` | 依赖 PostgreSQL、usersrv、trim_sac | 应用中心，必须运行 |
| `docker.service` | `dockerd` + OVS + containerd | 嵌套容器，需专门方案 |
| `dockermgr.service` | 管理 Docker 网络/daemon.json | 依赖 Docker |
| `dsmgr.service` | Docker 流服务，socket `/run/trim_docker_sm.sock` | 依赖 Docker |
| `resize-rootfs.service` | 修改分区表/文件系统 | **必须禁用** |
| `trim_clean_up.service` | 关机时 `umount /vol02/*` | 容器内卷路径不同，需审查 |
| `trim_nic_name_consistency.service` | 在 sysinit 前重命名网卡 | 容器网络命名空间内可能失败 |
| `system_setmac.service` | 修改网卡 MAC | 需 NET_ADMIN，建议禁用 |
| `led-set`/`pwm-fancontrol`/`set_gpio-init`/`maligpu-fw-symlink` | 硬件专属 | 容器内无意义，需禁用 |

`etc/systemd/system/samba.service`、`smartd.service`、`zed.service` 为空文件；
`account-service.service` 也是空文件但被 `multi-user.target.wants` 链接，启动时会失败
（不影响其他服务）。这是上游打包遗留，构建时应清理悬空链接。

## 5. Web 栈

nginx 配置位于 `usr/trim/nginx/conf/nginx.conf`，监听：

```text
0.0.0.0:80    -> 302 http://$host:8000$request_uri
0.0.0.0:443   -> 302 https://$host:8001$request_uri
0.0.0.0:8000  default_server（HTTP 主入口）
0.0.0.0:8001  ssl default_server（HTTPS 主入口）
```

- `root /usr/trim/www`，`index index.html`，`error_page 404 /index.html`（SPA）。
- 前端为预构建资源：`index.html`、`assets/`、`static/`、`locales/`、`modules/`。
- 后端几乎全部通过 Unix socket 代理：

| 路径 | 上游 |
|---|---|
| `/v1/accountapi`, `/oauthapi` | `unix:/var/run/trim.accountsrv.sock` |
| `/websocket` | `unix:/run/trim_cgi.socket` |
| `/upload` | `unix:/run/trim_upload_srv.socket` |
| `/cgi`, `/app/` | `unix:/var/run/trim_http_cgi.socket` |
| `/app-center`, `/app-center-static` | `unix:/var/run/com.trim.app.center.web.sock` |
| `/thumb` | `unix:/var/run/auto_thumbnailer.socket` |
| `/p` | `unix:/var/run/trim_photos.sock` |
| `/v` | `unix:/var/run/trim_media.sock` |
| `/music` | `unix:/var/run/trim_music.socket` |
| `/docker/*` | `unix:/run/trim_docker_sm.sock` |
| `/s/` | `unix:/var/run/trim_share.sock` |
| `/appui` | 别名 `/vol0/@appui` |
| `/download` | `alias /` + 自定义 `download_auth` 模块 |

- 自定义 nginx 模块：`ngx_http_trim_cert_module.so`（`trim_cert_cfg_path
  /usr/trim/etc/network_gateway_cert.conf`）、`download_auth`。
- nginx 以 `www-data` 运行；`server_tokens off`。
- 证书：`usr/trim/nginx/conf/server.crt|key`，`system_startup.sh` 在缺失时生成
  自签名证书（O=fnOS，CN=fnOS，SAN DNS:fnOS）。
- 额外端口：WebDAV 5005/5006（`usr/trim/etc/webdav.conf`）、miniDLNA 8200
  （`usr/trim/etc/minidlna.conf`）、onlyoffice 10500/10501、chromium 3000（代理配置）。

## 6. 存储模型

这是容器化最需要适配的部分。

### 6.1 路径约定

从二进制字符串可验证：

- `/vol00`（系统卷/根卷视图）、`/vol%u`、`/vol01`、`/vol02` 等。
- `finder_service`：`/vol%d/%d/.@#local/trash/`、`/vol%d/%d/`。
- `share_service`：`/vol01/%u/%s`、`/vol00/`、`/vol02/`。
- 用户目录模板在归档中为 `./fs/1000/{ftp,nfs,smb,webdav}`（uid 1000 的用户视图）。
- `/fs` 由 `trimafs` 聚合挂载；`/fs/1000/*` 是协议访问视图。
- 应用路径：`/usr/local/apps/@appcenter/<app>`（如 `trim.iscsi`）、
  `/var/apps/<app>`（如 `trim.text-editor`）、`@appcenter|@appconf|@appdata|@apphome`
  （`trim_app_center` 字符串）。
- nginx `/appui` 别名 `/vol0/@appui`。
- 缩略图：`/vol1/thumb` ... `/vol16/thumb`（`trim_app_center` 字符串）。

### 6.2 卷元数据

`triminit` 通过 PostgreSQL `trim` 数据库的 `mount` 表读取卷 UUID、挂载状态、
RAID 同步参数：

```text
SELECT id,sync_speed_min,sync_speed_max,stripe_cache_size from mount WHERE uuid=$1
SELECT id,uuid,pool_type from mount WHERE id<>0 and id is not NULL
UPDATE mount SET uuid=$1 WHERE uuid=$2
```

数据库位于 `/var/lib/postgresql/15/main`，数据库列表（从 `global/1262` 提取）：
`trim`、`appcenter`、`ai_manager`、`open_gateway`、`trim_license`、
`trim_connect`、`trim_sac`、`trim_sharelink`。

### 6.3 宿主机目录映射策略（设计）

由于 `trimafs` 无法在宿主内核加载，第一阶段采用：

1. 容器内不挂载 `trimafs`；将 fstab 中的 `trimafs /fs` 行移除。
2. 宿主目录通过 bind mount 映射为 fnOS 卷路径（如 `/vol01`、`/vol02`）或
   `/fs/<uid>/...` 视图。具体映射需在运行验证中根据 `triminit` 的失败点调整。
3. `triminit` 的卷挂载逻辑需要兼容层：在容器启动前预创建卷目录，或在
   `triminit` 之后由其上层服务使用已存在的目录。
4. 所有块设备操作（mdadm、zpool、fdisk、mkfs、resize2fs）在容器内禁止执行。

## 7. 账户、数据库与初始化

- `accountsrv` 是 Go 二进制（Gin + GORM + PostgreSQL + DBus），提供
  `/v1/accountapi` 和 `/oauthapi`，通过 `unix:/var/run/trim.accountsrv.sock` 暴露。
- 认证使用 JWT/token（二进制中包含 token 控制器、`requireLogin`、refresh token 模型）。
- `pg_hba.conf` 中的角色：`trim_sac_admin`、`tc`（trim_connect）、`share`
  （trim_sharelink）、`ai_manager`、`trim_license_admin`、`trim_open_gateway`。
- PostgreSQL 15 数据目录已预置（约 106 MiB），说明 RootFS 自带初始化数据库。
- `triminit` 初始化 RSA 密钥、SSH 主机密钥、nginx 证书、download key、machine-id，
  但不直接创建管理员账户；首次管理员创建应由 Web/account 服务完成（运行验证中确认）。
- 账户与配置的持久化目录至少包括：`/var/lib/postgresql`、`/usr/trim/etc`、
  `/usr/trim/var`、`/usr/trim/logs`、`/etc`（部分运行期配置）、`/var/lib/trim*`。

## 8. 应用中心与 FPK

- 应用中心后端：`/usr/trim/bin/trim_app_center`，Unix socket
  `/var/run/com.trim.app.center.web.sock`，前端路由 `/app-center`。
- 下载中心：`dlcenter`、`multiple-downloads`、内置 `trim-aria2c`、
  `trim-qbittorrent-nox`。
- 应用安装路径证据：
  - `/usr/local/apps/@appcenter/trim.iscsi/...`（nginx 配置）
  - `/var/apps/trim.text-editor/target/static`（nginx 配置）
  - `@appcenter`、`@appconf`、`@appdata`、`@apphome`（二进制字符串）
- 数据库 `appcenter` 存应用元数据。
- FPK 包的具体 manifest/安装脚本约定尚未在静态文件中找到明确定义，
  需要在应用安装运行测试中确认（列入待验证）。
- 飞牛相册前端路径 `/p` -> `unix:/var/run/trim_photos.sock`，缩略图由
  `auto_thumbnailer` 与 `imagesrv` 提供。

## 9. 容器运行时栈

- Docker CE 二进制：`/usr/bin/dockerd`（87M）、`containerd`、`runc`、`ctr`。
- `docker.service`：`dockerd --log-level=error --tls=false -H unix:///var/run/docker.sock`，
  `ExecStartPre=/usr/trim/bin/dockermgr --prepare-docker-config`，
  `Wants=ovsdb-server ovs-vswitchd`，`Requires=containerd`。
- `dockermgr` 管理 `/etc/docker/daemon.json`、`/etc/dockermgr/setting.json`、
  数据根目录、Docker 网络（bridge/OVS）、`/run/trim_docker_sm.sock`。
- `dsmgr` 提供 Docker 流/终端/日志 Web 接口（`/docker/*`）。
- 项目中“依赖 Docker 的应用”通过此栈运行；容器内嵌套 Docker 需要
  **额外特权与网络能力**，不能直接暴露宿主 socket。
- `libvirtd`/KVM 也被启用，但容器共享宿主内核且通常无 `/dev/kvm`，
  虚拟机应用在容器内不可用（除非宿主直通设备，风险高）。

## 10. 硬件与网络依赖

- 内核模块：`trimafs2`、`trim` 系列无线驱动、`maligpu`、ZFS、RAID456 等。
- 硬件服务：`led-set`、`pwm-fancontrol`、`set_gpio-init`、`maligpu-fw-symlink`、
  `trim_diskpowerd`、`smartmontools`、`lm-sensors`、`nut`、`mdmonitor`、`dpdk`。
- 设备：`/dev/dri`（GPU/硬件转码）、`/dev/kvm`（虚拟机）、`/dev/net/tun`、
  `/dev/fuse`、`/dev/loop*`、`/sys/class/leds`、`hwmon`、块设备。
- 网络：NetworkManager、wpa_supplicant、ModemManager、avahi、wsdd2、
  `network_service`、`trim_nic_name_consistency`、`system_setmac`。
- 容器内应保留网络命名空间内的基础网络，但禁用 MAC/网卡重命名/无线管理。

## 11. 安全边界

- 识别到的 setuid/setgid 文件均为 Debian 标准工具（sudo、mount、passwd、
  mount.cifs、mount.nfs、ntfs-3g、fusermount3、pppd 等），未发现 fnOS 专用 setuid。
- 未发现文件 capabilities（`getcap` 无结果）。
- 存在 AppArmor 配置目录（`etc/apparmor.d`），但容器共享宿主内核，
  AppArmor 策略由宿主决定；SELinux 仅 `semanage.conf`，未启用。
- 破坏性操作证据：
  - `resize-rootfs.sh` 使用 `parted`/`fdisk` 修改分区并 `resize2fs`/`btrfs resize`。
  - `triminit` 调用 `mdadm --run`、`zpool import`、`mount`。
  - `trim_clean_up.service` 关机时 `umount -f -l --all-targets --recursive /vol02/*`。
- 因此正式部署绝不能使用 `--privileged`，必须按最小能力集运行，并在构建/启动层
  阻断块设备访问与分区修改。

## 12. 容器化架构（初步）

```text
┌─────────────────────────────────────────────────────────────┐
│ 宿主 Linux（Fedora/Debian/Ubuntu，cgroup v2，Podman/Docker） │
│  - 负责真实磁盘、分区、文件系统、RAID、SELinux              │
│  - 提供 bind mount 的数据目录                               │
│                                                             │
│ ┌─────────────────────────────────────────────────────────┐ │
│ │ fnOS OCI 容器（systemd 作为 PID 1）                      │ │
│ │  - Debian 12 用户空间 + fnOS 1.2.1000                    │ │
│ │  - nginx :8000/:8001                                     │ │
│ │  - PostgreSQL 15 + accountsrv + trim_main/...            │ │
│ │  - 应用中心 / 飞牛相册 / 文件管理                        │ │
│ │  - 可选 bind mount 到 /volNN（不注册为 fnOS 本地卷）      │ │
│ │  - /fs 聚合视图不可用；trimafs 替代方案尚未完成          │ │
│ └─────────────────────────────────────────────────────────┘ │
└─────────────────────────────────────────────────────────────┘
```

第一阶段的实现取舍：

1. **systemd 作为 PID 1**：使用 Podman `--systemd=always` 与 cgroup v2。
2. **不加载 fnOS 内核模块**；在镜像中移除 `trimafs` fstab 行，禁用会触碰
   宿主块设备的服务（`resize-rootfs` 等）。
3. **存储路径先以 bind mount 验证**；动态验证确认它不能注册为 fnOS 本地卷，
   `/fs` 聚合视图也没有替代实现。后续本地卷路线见专用 loop 实验记录。
4. **嵌套 Docker 暂不启用**，先验证核心 Web/账户；后续以受控方案实现
   （DinD 或受限 socket 代理），绝不直接把宿主 socket 暴露给 fnOS。
5. **容器所需权限按证据分级**，不使用 `--privileged`。

## 13. 已知风险与待验证项

| 风险 | 说明 | 状态 |
|---|---|---|
| trimafs 无法加载 | 宿主无 `trimafs2` 模块；`/fs` 聚合视图不可用 | 已确认；替代方案未完成 |
| `/vol` 卷挂载 | bind mount + `mount` 表记录仍显示 `removed`；需 LVM/dm 块设备 | 已验证限制，方案待设计 |
| 容器内 PostgreSQL | 需正确启动并持久化数据目录 | 已验证（seed + 重启持久化） |
| 嵌套 Docker | OVS、iptables、overlay、cgroup 权限 | 第一阶段禁用，未验证 |
| 网络管理 | NetworkManager/网卡重命名/MAC 设置在容器内可能失败 | 待专项验证 |
| 硬件服务报错 | LED/风扇/GPU/传感器 | 已知，已禁用触发源 |
| 首次初始化 | 管理员账户创建流程 | 已验证（`user.add1000`） |
| 应用安装 | FPK 机制与下载源未完全确认 | 待应用中心验证 |
| 升级 | `updatemgr`/`liveupdate` 与内核包升级在容器内需禁用或替换 | 待设计 |

## 14. 运行验证记录

验证环境：Fedora Server、Podman rootless、cgroup v2、SELinux Enforcing、Firefox/Chromium
（Playwright 驱动）。

### 14.1 镜像与静态分析

| 项目 | 结果 |
|---|---|
| ISO SHA-256 | `3e49c161f6f8debc5935b01526dde537bfc19f8f632adcc438c9f570ced5ec8b` |
| 卷标 | `TRIM install` |
| 载荷 | `trimfs.tgz`，extent 357285，3,035,691,722 字节 |
| 载荷 SHA-256 | `176085b724bfa5f09ace8702b0ece920753773ca76c25267af953be42a4431fe` |
| RootFS | Debian GNU/Linux 12 (bookworm) x86_64，fnOS 1.2.1000 |
| 归档条目 | 108,473 |
| 解包大小 | 7,905,571,027 字节 |
| 内核标识 | `6.18.18.c1186-trim` |
| `/etc/fstab` | 包含 `trimafs /fs trimafs defaults 0 0` |

Rock Ridge 解析有一个来自该 ISO 的特殊点：SUSP 条目采用
`signature, length, version` 顺序，而非常见的 `length, version, signature`。
解析器同时兼容两种布局；否则文件名会退化为 `DEBIAN.;1`、`trimfs.tgz\0` 等
ISO 8.3 名称，导致找不到载荷。

### 14.2 容器启动与 Web

- systemd 以 PID 1 启动，核心 fnOS 服务进入 active。
- HTTP 5666 与 HTTPS 5667 返回 200；页面标题为「飞牛 fnOS」。
- 首次启动时曾进入 maintenance，原因与处理：
  - `fs.mount` 因 `trimafs` 权限失败：构建阶段清空/重写 `/etc/fstab`。
  - `systemd-remount-fs` 引用不存在的 root UUID：同上。
  - 空的 `account-service.service` wants 链接：移除。
  - 无虚拟控制台导致 `console-setup` 失败：移除 wants 链接。
- 容器继承宿主代理变量时，容器内 `127.0.0.1:<宿主代理端口>` 不可用；验证命令使用
  `curl --noproxy '*'`。正式 CLI 不注入代理变量。

### 14.3 账户初始化与登录

- 初始化入口：`/system`，字段 `#hostname`、`#user`、`#password`、
  `#passwordAgain`，请求为 `user.add1000`（含 `setAdmin: true`）。
- 初始化成功后 `/etc/passwd`、`/etc/shadow` 与 `trim` 库 `users` 表均出现记录。
- 实测账户 `test-user` 可登录并进入完整桌面：文件管理、系统设置、应用中心、下载、
  Docker、备份、资源管理、日志、回收站。
- 在一次性对照实例上使用 `tester` 账户重复了初始化与登录，结果一致，证明流程
  可复现。
- 曾观察到一次登录返回 `errno 131072`（前端映射为密码错误），但 `/etc/shadow`
  哈希与所给口令一致。用标准密码管理工具以同一口令重写 shadow 后登录立即恢复。判断为
  `usersrv` 对初始化期间 shadow 更新的缓存/竞态，而非口令错误；未修改任何认证逻辑。
- 重启容器后再次登录成功，账户与配置持久化通过。

### 14.4 SELinux

- 弹窗触发源：
  - `trim_file_monitor` 每 5 秒 SIGABRT，宿主 `systemd-coredump` 处理 core 时被
    SELinux 拒绝（`signull`）。
  - `upowerd` 尝试 remount 文件系统。
  - `lshw` 读取目录被拒绝。
- 处理：禁用上述崩溃循环/宿主相关服务，mask `upower.service`，收紧
  `lshw`/`dmidecode` 权限，设置 `--ulimit core=0:0`。SELinux 保持 Enforcing，
  未关闭、未修改宿主全局策略。
- 90 秒观察窗口内无新 setroubleshoot 弹窗；后续约 45 分钟的 journal 检查也未发现
  新的 AVC/setroubleshoot 记录。

### 14.5 从 ISO 重建镜像

`fnos-container build` 已从原始 ISO 完整跑通两次：

- 第一次：`localhost/fnos-rootfs:1.2.1000-build1`，
  镜像 ID `838827a65318`，大小 7.98 GB。用该镜像启动独立容器
  （16666/16667），完成初始化、登录并进入桌面，证明构建产物可复现且不依赖
  先前运行中的容器提交。
- 第二次（manifest 记录补全后）：`localhost/fnos-rootfs:1.2.1000-build2`，
  镜像 ID `f10ac952ffe0`，digest
  `sha256:572f2003f974fbbb485cde5d025ba5b369edd4b8cb1b85a02da582a7ba55259c`，
  大小 7,983,935,186 字节。启动后 HTTPS 页面标题为「飞牛 fnOS」。
- 配置：`ENTRYPOINT ["/sbin/init"]`、`STOPSIGNAL 37`、
  `EXPOSE 80/443/5666/5667`、`ENV container=podman`。
- 镜像内检查：`/etc/fstab` 已移除 `trimafs`；`compat.json` 存在；
  `lshw`/`dmidecode` 模式为 `000`；`upower.service` 已 mask。
- manifest 现在记录镜像 ID、digest、大小，以及逐项服务链接移除、文件权限调整、
  目录创建和 mask 原因。
- CLI 端到端：使用独立配置执行 `start --wait 120`，自动创建并 seed
  PostgreSQL、`trim-etc`、`trim-var`、`trim-logs` 四个数据卷；Web 就绪后完成
  初始化与登录；再执行 `restart`，登录仍然成功。说明 CLI 的挂载、等待与持久化
  路径可用。
- `doctor` 在容器不存在时曾因读取缺失的 `running` 字段抛出 `KeyError`，已修复为
  安全访问并返回 WARN。

### 14.6 存储兼容层实验

- 在一次性容器中把宿主目录 bind mount 到 `/vol01`，并以新账户登录、打开文件
  管理器。
- 结果：文件管理器仍提示「使用文件管理应用前，请先创建存储空间」；
  「外接存储」显示「暂无外接存储」，「管理员视角」显示「空空如也」。
- 进一步实验（经用户授权写入一次性实例的存储元数据）：
  - 向 `trim` 库 `mount` 表插入 `id=1, uuid=<随机>, state=0, pool_type=0`；
  - `stor.getUserStorage` 返回该记录，但 `state` 为 `removed`；
  - 存储空间管理页面显示「存储空间 1 / 已移除！/ compat-volume」。
- 表结构：`mount(id, uuid, comment, sync_speed_min, sync_speed_max,
  stripe_cache_size, warn_frsize, grow, state, pool_type)`；
  `user_storage(uid, stor_uuid, disable)`；`storage` 表用于远程/云存储
  （`mount_path`、`driver`、`addition` 等）。
- 卷识别函数 `is_trim_storage`（`libndev.so`）会检查设备是否为 device-mapper
  并使用 `lvm_get_name` 校验卷名，说明本地卷必须来自 LVM/dm 块设备；bind mount
  或伪造 UUID 不能成为正常卷。
- 远程挂载由 Go 的 mount manager + rclone 实现；容器默认没有 `/dev/fuse`。
  在一次性容器中传入 `--device /dev/fuse` 后，rclone FUSE 挂载仍返回
  `Operation not permitted`（rootless 缺少挂载能力）。因此远程挂载在 rootless
  默认配置下同样不可用。
- 结论：第一阶段不实现“假卷”。后续可选方向：
  1. rootful Podman + 显式 `/dev/fuse`/挂载能力（需单独安全评估，不作为默认）；
  2. 通过宿主侧 SMB/NFS/WebDAV 服务导出目录，并解决容器内协议客户端所需能力；
  3. 等待/寻找 fnOS 官方支持的“目录型存储”接口；
  4. 默认部署不伪造块设备，不触发分区或格式化路径。块设备级虚拟卷模拟另列为
     默认关闭的实验例外；阶段 A 的 JSON-RPC 元数据桥默认启用，但只改写元数据，
     不创建 `/sys/block` 条目。边界见 [virtual-volume.md](virtual-volume.md)。

### 14.7 未完成验证

- 文件管理器完整卷：bind mount 与数据库记录不足以形成正常卷；受限容器只读 loop
  访问已验证，fnOS 原生识别、卷创建与 LVM 尚未验证，详见
  [rootful-loop-storage.md](rootful-loop-storage.md)。
- `/fs` 聚合视图：`trimafs` 不可用，替代方案尚未完成。
- SMB/NFS/WebDAV：共享导出与客户端挂载分别验证；当前状态见 14.10、14.12 和依赖分析表。
- 卷安装型应用、飞牛相册、飞牛影视：未验证，依赖可用的本地存储卷；
  系统分区型（`install_type=root`）应用的 REST 安装流程已另行验证，见
  [app-center.md](app-center.md)。
- 嵌套 Docker：第一阶段禁用。

### 14.8 方向 1 调研：官方目录型存储接口

目标：确认 fnOS 是否提供“把任意宿主目录注册为存储空间”的官方入口，从而避免
伪造块设备或修改卷校验逻辑。

静态证据（均来自本地官方镜像，仓库不包含这些文件）：

1. 前端“创建存储空间”流程中，`stor.create` 的请求字段为
   `{disks, level, start, size, name}`，没有路径、目录或 bind mount 参数；
   页面只能选择磁盘并创建文件系统/RAID。
2. 远程挂载的驱动集合为 `mountFTP`、`mountSFTP`、`mountSMB`、`mountWebDAV`、
   `mountNFS`，由 Go mount manager + rclone 实现，没有 `local` 目录驱动。
3. `libndev.so` 导出 `is_trim_storage`（动态符号表中为无修饰的 `T`），其内部：
   - `is_dev_diskmapper(dev)` 仅检查字符串是否以 `dm-` 开头；
   - `lvm_get_name(dev)` 通过 `read_sysfs_block(dev, "dm/name", out)` 读取
     `/sys/block/<dev>/dm/name`，要求名称以 `trim_` 开头且不含 `_cpool`/
     `_corig`。
4. `storage.hdl` 的 `req_get_user_stor` 只负责组装 JSON，卷状态来自 storage 缓存/
   枚举函数；`removed` 字符串出现在多条状态路径中。`/dev/disk/by-partuuid/%s`
   表明卷记录会按 PARTUUID 解析到块设备。
5. 结合 14.6 的实验：仅插入 `mount` 表记录、bind mount 到 `/vol01` 均不能形成
   正常卷。

结论：**fnOS 1.2.1000 没有官方支持的目录型存储接口**。在默认不伪造块设备、不修改
用户原始镜像、不触发分区/格式化的前提下，可选路径只有：

- 兼容层：在 fnOS 进程内拦截 `is_trim_storage` 等判定，只对构建配置中显式声明的
  容器卷路径返回有效结果；
- rootful/FUSE：为远程挂载提供宿主挂载能力（需单独威胁建模，不作为默认）；
- 宿主侧协议导出：由宿主的 SMB/NFS/WebDAV 服务提供目录，容器内仍按远程存储接入；
- 虚拟卷实验层：块设备级模拟（虚拟 `/sys/block`、dm/LVM 名称、PARTUUID）仍为
  默认关闭且未实现的实验例外。阶段 A 另使用默认启用的回环 JSON-RPC 兼容桥
  合成只读卷元数据，不创建虚拟 `/sys/block` 条目，也不接管宿主设备；设置页、
  桌面存储卡片与存储页已验证，文件服务仍未打通。设计见
  [virtual-volume.md](virtual-volume.md)，实现见 [bridge.md](bridge.md)。

### 14.9 兼容层设计草案（未启用）

已提交的 `src/compat/storage_compat.c` 是一个**实验性探针**，不是默认构建的一部分：

- 通过 `LD_PRELOAD` 拦截 `is_trim_storage`/`is_dev_diskmapper`；
- 仅当参数是 `/vol` 开头的显式容器卷路径时返回真，其余参数调用原实现；
- 把调用参数写入 `/run/fnos-storage-compat.log`，用于确认真实调用形态；
- 不打开、不创建、不格式化任何块设备，不修改 `mount` 表以外的系统状态。

动态验证结果（2026-11-16，一次性容器，实验后已删除）：

- 通过运行时 `systemctl set-environment LD_PRELOAD=...` 注入 `trim_main` 与
  `trim_init`，未写入任何持久化 systemd 单元；
- 探针日志显示 `is_trim_storage` 的实参是 `/sys/block` 中的设备名
  （`nvme0n1`、`zram0`），不是 `/volNN`；
- 创建 `/vol01`、测试文件以及 `/dev/disk/by-partuuid/<uuid> -> /vol01` 符号
  链接，并向 `mount` 表写入一条记录后，`stor.getUserStorage` 仍返回
  `{"stor":[{"id":1,"comment":"compat-volume","state":"removed"}], ...}`；
- 反汇编确认 `stor_fill_from_db` 的 SQL 为
  `SELECT id,comment,uuid,grow,pool_type from mount`，它只生成“数据库中但设备
  未挂载”的 `removed` 记录；正常卷由 `stor_list` → `list_block_device` 从
  `/sys/block` 枚举块设备生成；
- 因此，只拦截 `is_trim_storage` 无法让 bind mount 成为正常卷。要让正常卷出现，
  必须向 fnOS 呈现一个块设备条目。默认部署不允许伪造 `/sys/block`，也不允许让
  真实宿主块设备通过校验，因为后者存在被 fnOS 格式化/接管的风险。
- 项目把**块设备级**虚拟卷模拟列为默认关闭、仅限一次性容器的实验例外：允许在
  容器命名空间内模拟 `/sys/block`、dm/LVM 名称、PARTUUID、挂载状态和容量，
  但不传入宿主块设备、不执行宿主 LVM/格式化、不修改宿主 SELinux。阶段 A 的
  JSON-RPC 元数据桥不属于该例外，它默认启用但只改写前端元数据。边界见
  [virtual-volume.md](virtual-volume.md)。

结论：该探针方案停止，不作为默认或生产兼容层。`src/compat/storage_compat.c`
仅保留为诊断工具，用于记录 fnOS 的块设备判定行为，不应编译进发布镜像。虚拟卷
实验层与探针分离，默认不构建、不启用。

需要进一步验证、涉及存储写入时需单独授权的后续方向：

1. 专用 loop 镜像 + rootful：宿主创建一个仅用于容器的稀疏镜像文件，绑定为
   `/dev/loopN` 并只把该设备传入容器，让 fnOS 在这个**专用镜像**内创建
   LVM/文件系统（尚未验证 fnOS 是否接受该设备）。数据目标设计为专用镜像，
   但不能保证所有存储管理操作都局限于镜像内；需要 rootful、宿主预绑定 loop
   并做完整威胁建模，不能作为默认部署。注意：fnOS 需要
   LVM，而 device-mapper 是宿主全局资源，容器内 LVM 仍可能扫描宿主 PV/VG；
   `lvm.conf` filter 只能降低风险，不能提供命名空间级隔离。
2. 宿主侧 SMB/NFS/WebDAV 导出：容器内按远程存储接入，但仍受 rootless FUSE
   挂载能力限制。
3. 接受限制：保留 Web/账户/基础系统，文件管理器完整卷、卷安装型应用与相册/
   影视标记为不支持，直到有满足安全约束的方案；系统分区型应用的 REST 安装
   可用。

当前结论：已有实验尚未找到同时满足共享宿主内核与存储隔离要求的完整本地卷
方案，不能据此证明所有容器化路径均不可行。下一步优先核查专用 loop、宿主侧
存储准备和受限设备传入；`trimafs` 聚合视图仍需独立解决。分阶段实验与停止条件
见 [rootful-loop-storage.md](rootful-loop-storage.md)。

### 14.10 SMB 服务部分验证

在一次性实例中手动添加一个测试共享（`/etc/samba/smb.custom.conf`，
`path=/vol01`，`map to guest = Bad User`），并执行 `smbcontrol smbd reload-config`：

- `smbclient -L localhost -N` 能列出 `compat-test` 共享；
- `smbclient //localhost/compat-test -N -c "ls"` 能列出 `/vol01` 中的文件；
- 匿名 `put`/`get` 返回 `NT_STATUS_ACCESS_DENIED`，即使把 `/vol01` 和文件
  权限改为 777/666；fnOS 的 `trim_perms` VFS 模块仍会拒绝；
- 测试共享配置已清理，`smbd` 继续运行。

结论：SMB 服务本身可以在容器内启动并导出目录，但实际读写受 fnOS 的用户/ACL
映射控制，不能仅靠 Unix 权限绕过。这不是 fnOS UI 的“共享文件夹”管理，也未
验证认证用户读写；状态只能标记为“部分验证”。NFS/WebDAV 仍未验证。

### 14.11 跨发行版 CLI 测试

在一次性容器中运行仓库单元测试（不读取官方 ISO，不需要 fnOS 镜像）：

- Debian 12 基座 `python:3.11-slim-bookworm`：23 个测试通过（含新增 FUSE 配置测试）；
- Ubuntu 24.04 + `python3`：23 个测试通过（含新增 FUSE 配置测试）；
- Fedora 宿主：23 个测试通过（含新增 FUSE 配置测试）。

这只验证 CLI、配置、ISO 解析和参数生成的 Python 兼容性，不验证 fnOS 在
Debian/Ubuntu 宿主上的实际启动、systemd、SELinux 或存储行为。真实 fnOS 运行
验证仍只在 Fedora Server + Podman 环境完成；其他发行版的完整运行验证需要
独立宿主。

### 14.12 FUSE 远程挂载验证（rootless）

此前只传入 `--device /dev/fuse` 时，rootless 容器中的 FUSE 挂载仍返回
`Operation not permitted`。本次在一次性实例中增加 `--cap-add SYS_ADMIN` 后，
FUSE 挂载成功：

- 探针：在一次性容器内用 `rclone mount` 挂载本地目录，读取到 `hello`；
  未启动 systemd，也未修改任何数据卷；
- fnOS 一次性实例（宿主端口 5726/5727）使用同样的设备/能力参数启动，
  完成初始化并登录；
- 在“文件管理 → 远程挂载 → 挂载远程文件夹 → WebDAV”中配置容器内
  `rclone serve webdav 127.0.0.1:5800`，挂载名 `compat-remote`；
- `/proc/self/mountinfo` 显示挂载点为 `/vol02/1000-1-376d3ec4`，
  文件系统类型 `fuse.rclone`，挂载选项包含 `allow_other`；
- 读取挂载点中的 `hello.txt` 得到 `hello-from-remote`；写入 `written.txt`
  后，容器内 WebDAV 源目录立即出现该文件；
- 文件管理 UI 的远程挂载列表显示 `compat-remote` / `test@127.0.0.1`。

结论：fnOS 的远程挂载客户端（至少 WebDAV）可以在 rootless Podman 容器中工作，
条件是显式传入 `/dev/fuse` 和 `CAP_SYS_ADMIN`。该能力不伪造块设备、不触碰宿主
存储，但 `CAP_SYS_ADMIN` 属于高风险能力；CLI 将其实现为默认关闭的
`fuse_remote_mount` 选项，且不会自动挂载任何远程存储。

未逐一验证 SMB/FTP/SFTP/NFS 远程挂载。应用中心安装接口要求本地
`volumeID int` 并调用 `ensureFreeSpace`；远程挂载的 storage id 为
`cloud_%d`，静态证据表明远程挂载不能替代本地卷作为应用安装目标。系统分区型
`install_type=root` 应用的完整 REST 流程已在 [app-center.md](app-center.md)
验证，卷安装型应用仍受上述限制。一次性实例、
临时 WebDAV 源和测试账户仅在本地测试期间存在，未写入仓库。
