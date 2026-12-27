# 容器重建、冷备份与升级回退

当前支持本机 Podman。恢复工具使用 `podman unshare`、`podman mount`、GNU tar 和 GNU cp，
无需访问宿主块设备。先用可丢弃的数据演练。不要把容器可写层当作唯一的账户备份。

## 选择操作

| 需求 | 操作 | 数据位置 |
|---|---|---|
| 修改端口、重新注入兼容层并重建同一镜像 | `start --replace` | 继续使用当前目录 |
| 保留可以单独恢复的时间点 | `stop` 后 `backup` | 新备份目录中有配置、清单和归档 |
| 从备份恢复 | `restore --to` | 新实例目录，默认只允许本机访问 |
| 切换镜像或演练升级 | `upgrade --image … --to …` | 新实例目录，原实例停止并保留 |
| 退回升级前的实例 | `rollback --config …` | 使用升级前的原目录，保留副本 |

### 1. 备份前先正常停机

备份及升级要求开启 `persist_postgres`、`persist_trim_etc`、`persist_trim_var`、
`persist_apps`，支持显式 `/volN` 目录卷，含只读卷。暂不处理 loop、FUSE、
嵌套 Docker 数据目录和普通的旧式媒体挂载。备份期间停止所有会写入这些目录的进程，
不要从其他终端或自动化服务重启实例。预留所有目录总量所需的空间。

```bash
cfg="$HOME/.config/fnos-container/config.json"
bak="$HOME/fnos-backups/before-upgrade"
./fnos-container stop --config "$cfg" --timeout 45
./fnos-container backup --config "$cfg" --output "$bak"
./fnos-container restore "$bak" --verify-only
```

`restore` 必须在 `--verify-only` 和 `--to DIR` 中选择一项。前者核对清单格式、配置、`system.tar` 和按配置推导出的各归档摘要，不创建实例，也不会检查目标主机上的镜像或实际启动能力。

只有容器正常退出且挂载与配置相符才会备份。输出目录必须尚不存在，并独立于各个源目录。
清单 `manifest.json` 最后生成。中断时保留未完成的目录，换一个新目录重试。
核对备份后可用 `./fnos-container restart --config "$cfg"` 恢复服务。

- 备份包含 PostgreSQL 物理文件、启用的持久化目录、所有配置卷和配置文件。镜像固定到
  原容器的镜像 ID。另行保留本地镜像及对应官方 ISO，备份不包含完整的 OCI 镜像。
- `system.tar` 只收集选定的容器内状态，包括 passwd、group、shadow、gshadow、
  账号计数器、设备标识、`/usr/data`、部分 Samba 状态、`/var/apps` 和 `/var/apps_ui`。
  容器内自行安装的软件及其他可写层修改不在范围内。完整清单见
  [offline.py](../src/fnos_container/offline.py)。
- **归档没有加密**，含凭据、应用私有文件和用户数据。备份根目录权限为 `0700`，
  请置于受保护的本地存储并另外保存离线副本。不要上传至仓库或公开分发。
  SHA-256 可以发现文件损坏，不能证明来源。只恢复自己信任的备份。

### 2. 恢复到独立目录

```bash
copy="$HOME/fnos-restored"
./fnos-container restore "$bak" --to "$copy" --name fnos-restored
./fnos-container start --config "$copy/config.json" --wait 120
./fnos-container doctor --config "$copy/config.json"
```

恢复先校验清单和每个文件，再创建独立的 `data`、`vol1` 等目录并改写副本配置。
副本保留原来的 Web 端口号，仅监听回环地址，清空额外端口。原实例占用这些端口时，先停机
或在启动前改副本的端口。确认 `image` 在本地存在，重新构建后应核对来源和版本再修改该字段。
`relabel=none` 的卷需要自行核对目标目录上的 SELinux 标签。

首次启动在 systemd 之前导入待恢复的账户和应用元数据，系统账号 UID/GID 冲突时中止。
卷复制会改变 inode，工具在核对目录所有者和 POSIX ACL 后更新副本的授权记录。
若有手工改动与同步记录冲突，先在原实例核对，避免直接编辑同步记录或放宽权限。
成功启动后清除副本的临时快照，原备份保留。用真实账号再检查登录、文件、应用、共享和授权撤销。

### 3. 同镜像重建

```bash
./fnos-container start --config "$cfg" --replace --wait 120
```

本机 Podman 会在停止原容器后采集账户和应用元数据，创建新容器并在启动前写回。
即使省略 `--wait`，重建也会等待最多 120 秒检查 Web 及关键服务。检查通过后才移除旧容器。
启动失败时尝试恢复原容器名称和先前的运行状态。两者共用挂载目录，已经写入的数据不会自动撤销。
**不要提前 `podman rm`**，直接删除会丢失尚未备份的可写层。原容器已删除时应使用冷备份恢复。

### 4. 升级和回退

```bash
next="$HOME/fnos-next"
./fnos-container upgrade --config "$cfg" --image localhost/fnos-rootfs:next \
  --to "$next" --name fnos-next --wait 120
./fnos-container doctor --config "$next/config.json"
```

将示例镜像换成用 `build` 构建的本地镜像。保持原配置指向原镜像。升级会停机并复制所有数据，
底层支持时 GNU cp 使用写时复制。副本沿用原端口和监听范围，整个复制和启动期间会中断服务。
升级和回退的 `--wait` 均须为正数，默认 120 秒。升级失败后，原先运行的旧实例只在副本已停止时才会尝试自动恢复。若副本仍在运行，原实例会保持停止，请先核对两边的状态和挂载。成功后使用新配置进行后续管理，
并保留原配置、容器、镜像及目录以便回退。升级副本中的数据库和卷与原实例独立。

```bash
./fnos-container rollback --config "$next/config.json" --wait 120
```

回退会核对副本配置旁 `previous.json` 中的两个容器 ID、原配置路径和原实例挂载，确认原实例已停止后才切换。若原实例恢复失败且副本之前正在运行，工具会尝试重新启动副本。
副本上新上传的文件、改密和权限变更均不会合并到原实例。切换前先停止客户端写入并保存需要的变更。
重建任一容器后 ID 会变化，自动回退将拒绝执行。此时应核对配置和挂载再手工切换。

## 验证边界

2026-12-22 在 Fedora 45、SELinux Enforcing、rootless Podman 6.2.1、fnOS 1.2.1202
上进行同镜像实机演练，使用独立目录、临时 Linux 用户和应用账户、测试数据库记录和文件。
同镜像重建、冷备份恢复、升级副本切换、回退及注入就绪失败后的自动恢复均做了检查。
独立副本中的目录 inode 已更新，删除测试授权后应用失去读取权限，另一目录的手工 ACL 保留。

另用独立实例创建本地管理员，从官方应用中心安装下列系统分区应用。先建立媒体库并授权，再分别执行
同镜像重建和冷备份恢复。每次使用新的 Chromium 会话登录，核对应用中心的运行状态、账号和原始文件 SHA-256。

| 项目 | 重建与冷恢复后的实测结果 |
|---|---|
| 账户与权限 | 原管理员能登录，3 个应用账户 UID 和主组保持一致。音乐目录可写，影视目录只读 |
| 音乐 1.1.19 | 保留歌曲和最近播放记录，28 秒 MP3 音频流返回 206，播放计时前进 |
| 相册 0.9.19 | 网页上传的 JPEG 保留，图库实际加载了 320×240 缩略图 |
| 影视 0.9.9 | 保留“其他视频”库，H.264 样片原画播放返回 206，浏览器解码 1280×720，播放计时前进 |
| 只读目录卷 | 管理员可从网页下载[挂载前已有的文件](acceptance.md#直接读取已有文件)，恢复副本的内容校验一致 |

从同一镜像创建升级副本并回退后，再次验证上述项目。原容器 ID 与升级前相同，
只在升级副本中创建的文件留在副本内。只读卷仍以 `ro` 挂载。

尚未验证跨 fnOS 版本数据库迁移、Docker 或跨宿主恢复。升级功能不提供 PostgreSQL 大版本迁移。
下列自动化演练创建并清理隔离容器，使用测试账号、模拟应用和预先写好文件的只读卷，无需登录或安装商店应用。

```bash
FNOS_LIVE_RECOVERY_IMAGE=localhost/fnos-rootfs:1.2.1202 \
  python3 -m unittest discover -s tests -p test_live_recovery.py -v
```
