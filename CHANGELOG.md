# 更新日志

本项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 的结构，
版本号使用 [Semantic Versioning](https://semver.org/lang/zh-CN/)。

## [Unreleased]

- 将 CLI 提示的本机浏览器入口改为 `localhost`，避免飞牛账号登录弹窗回传地址与桌面来源不一致。
  端口绑定保持不变。新增[登录弹窗回归测试](docs/testing.md#飞牛账号与-fn-connect)。
- 本机 Podman 的 `start --replace` 先保留原容器，并在首次启动新容器前恢复账户和应用元数据。
  就绪检查失败时恢复原容器名称及先前运行状态。`doctor` 新增用户和应用账号检查。
- 新增 `backup`、`restore`、`upgrade`、`rollback`，支持冷备份校验、独立目录恢复和升级副本切换。
  详见[使用方法、回退范围和实机验证边界](docs/recovery.md)。
- 实测音乐、相册、影视在重建及冷恢复后的运行状态。新增[已有文件只读挂载与网页下载回归](docs/acceptance.md#直接读取已有文件)。
- 修复 `umask 077` 下新建自动管理卷缺少穿越权限、`0711` 卷根下回收站操作失败的问题。保留已有目录权限。
- 新增 `auto_volume_access` 和 `sync-access`，支持自动登记卷、创建私有目录和同步应用 ACL。
  新建 `--local-volume` 配置默认开启。修复无配额卷创建不限额用户时的初始化失败。
- 修复 WebDAV 建目录与删除权限判定，安装兼容库前在容器内验证能否加载。

### 兼容性修复

- 修复默认启动与手动安装权限兼容层的未定义函数引用，允许新镜像缺少
  `/usr/local/apps`。补齐 fnOS 1.2.1202 设置页读取的容量字段。

### 新增

- `init --local-volume` 创建仅本机可访问的可写卷配置，`prepare-volume`
  按需登记卷并创建用户目录，详见[实际部署与验收](docs/acceptance.md)。
- `doctor` 核对挂载读写模式、SELinux 标签、目录可访问性、原生卷记录、
  四个服务的兼容层映射及上传套接字。新增文件操作和多账号隔离集成测试。

- 标准化真实登录测试工具 `fnos_client` / `fnos-client`：无第三方依赖的
  RSA PKCS#1 v1.5/OAEP、AES-256-CBC、HMAC-SHA256 登录信封，WebSocket
  `reqid`/`backId` 关联，`probe`/`login`/`rpc` 子命令；
- 离线登录协议测试（模拟 fnOS 服务端完成信封解密与签名校验）与默认跳过的
  `tests/test_live_login.py`；
- [docs/testing.md](docs/testing.md)：协议、CLI、Python API 与安全注意事项；
- [docs/bridge.md](docs/bridge.md)：托管默认模式、端口映射生效检查、
  `stor.general` 合成与 SELinux/MCS 标签冲突排查；
- 默认关闭的卷语义兼容层 `volume_semantics`：`src/compat/volume_semantics.c`
  在标准内核上恢复 fnOS 回收站 magic 与 POSIX ACL mask，`start`/`restart`
  自动注入 `trim_main`、`trim_upload`、`finder_service`、
  `filestor_service` 四个服务；
- 默认关闭的权限兼容层 `perm_access`：严格 POSIX ACL（解析失败返回 `EIO`，
  不回退 mode 位）、祖先目录搜索权限、符号链接/TOCTOU 固定、只读文件系统
  `EROFS`、日志控制字符转义与 `0600` 权限；内置
  `-DFNOS_PERM_SELFTEST` 内核差分测试；
- `fnos-container compat build/install/status/uninstall` 子命令与
  [docs/volume-semantics.md](docs/volume-semantics.md)；
- 应用中心 REST 客户端 `fnos_client.AppCenterClient`：列表、下载、安装、
  状态轮询、启动/停止、卸载，以及 [docs/app-center.md](docs/app-center.md)
  记录的字段与流程；
- `persist_apps`（默认 true）：把 `/usr/local/apps` 映射到 `data_dir/apps`，
  使应用中心的“系统分区”安装及其数据在 `--replace`/重建后保留；
- 存储元数据模拟默认启用（`storage_simulation`、`simulation_port`、
  `simulation_volume_mount`）：`start` 自动把宿主 HTTP 端口发布到容器内桥
  （默认 5668）并部署 `fnos-storage-simulation.service`，虚拟卷 Provider
  默认启用；`status` 显示服务与端口映射，HTTPS 5667 仍直连 nginx。

### 修复

- 兼容桥的合成响应改为**延迟释放**：请求先经上游认证判定，只有 fnOS 接受
  同一请求后才下发只读合成数据；错误 HMAC、过期会话（`4224`/`65534`）和
  上游未知失败原样返回，不再因“此前登录成功”而接受错误签名；
- 移除登录后的 600 秒信任窗口；每个连接独立维护认证/`uid`/`admin` 状态，
  登录 verdict 必须来自加密登录响应（未知 `reqid` 且带 `aes`/token/登录
  方法名），已知 `reqid` 的并发成功不会被误判为登录；`user.logout` 与上游
  认证失败立即清空状态；
- `stor.getUserStorage` 按主体授权：管理员返回全部配置卷，普通用户只返回
  `/volN/<uid>` 存在且目录属主匹配的卷，未知主体不合成；管理视图
  （`stor.listStor` 等）只对管理员合成，普通用户请求继续走上游；
- 上游 `result = fail` 的存储数组不再被合成结果覆盖；
- 桥的身份学习支持顶层 `userInfo`、`data.userInfo` 与 `user.isAdmin`
  响应，修复已登录用户因 `uid`/`admin` 未识别而无法获得授权卷的问题；
- `stor.calcSpace` 的系统分区容量不再固定为 0：容器根文件系统真实
  `statvfs` 会填充 `fssizeSys`/`frsizeSys`，应用中心安装位置不再显示 0 B；
- 卷语义 shim 的路径改为从 `/` 经 `O_NOFOLLOW` 逐级固定，校验配置卷
  （`volumes.json`）与 `/proc/self/mountinfo`；`syscall` 可变参数按真实
  arity 读取，修复未定义行为；purge 深度上限 128；
- 默认启用元数据模拟后，绑定挂载的 `/vol1` 不再被存储页标记为“已移除”，
  条目不再携带 `state` 字段；系统设置不再因 `appcgi.network.net.list`
  缺少 `data.net.ifs` 报“网络异常”；
- 补齐 `stor.general` 合成（此前只处理了别名 `stor.getStorGeneral`），桌面
  状态栏存储卡片不再显示“已移除”，而显示实际容量；
- `status` 在 HTTP 端口仍发布到 nginx 5666 而非模拟桥 5668 时输出明确警告，
  避免“服务 active 但模拟未生效”的误判；
- fnOS 原生 ACL 写入（“给自己赋权限”）不再因缺少 `ACL_MASK` 返回
  `EINVAL`；shim 只补齐标准内核要求的 mask，权限仍由内核强制执行；
- 修复应用设置“路径无法访问”的根因：权限 shim 覆盖范围从一个服务扩展到
  全部链接 `libnperm.so`/`libnfile.so`/`libtrimacl.so` 的原生服务（含
  `sysinfo_service`、`trim_app_center`、`trim_open_gateway`、
  `share_service`、`dlcenter`、`multiple-downloads`、`backup_service`、
  `sysrestore`、`imagesrv`、`trim_sharelink`、`eventlogger`），并把两个
  shim 写入容器内 `/etc/ld.so.preload`，覆盖会清空环境变量的应用子进程；
  安装器会跳过不存在的单元，且不会启动未运行的一次性单元；
- 主体组列表改为优先用容器 NSS 的 `getgrouplist()` 解析；不再把
  `trim_get_perm` 里 `ngroups = flags & 0x80` 和可能为缓存节点指针的
  groups 槽位当作真实组数组，避免越界读取导致的权限放宽；
- 回收站移动使用 `renameat2(RENAME_NOREPLACE)`，无法安全移入时保留源文件，
  不回退到可能覆盖旧条目的普通 `renameat`。

### 验证

- 2026-12-09 在 Fedora 45 + rootless Podman + SELinux Enforcing 下，使用
  真实 fnOS 1.2.1000 容器完成 `user.login` 与签名 `user.info` 调用；测试
  账户密码哈希已恢复，临时凭据已删除。
- 同一环境通过应用中心 REST 完成官方应用 `trim.seek 1.3.2` 的下载、安装、
  启动、停止与卸载；安装后 `app/installed` 报告 `running`，二进制位于
  `/usr/local/apps/@appcenter`，内置 PostgreSQL 正常运行。安装参数必须放在
  `systemParameters`（`installVolumeID=0`、`dataVolumeId=1`），顶层
  `volumeID` 会被忽略并导致 `10208`；字段详情见
  [docs/app-center.md](docs/app-center.md)。
- 用临时配置启动第二个容器，确认 `persist_apps` 生成
  `/usr/local/apps:Z` 绑定挂载并完成首次骨架 seed；容器与临时数据已删除。
- 2026-12-09 在容器内安装 `fnos-storage-simulation.service`，并以
  `-p 127.0.0.1:15666:5668` 启动临时容器：宿主访问返回 200，登录成功，
  `stor.getUserStorage` 无 `state`，`appcgi.network.net.list` 含
  `data.net.ifs`；临时容器与镜像已删除。
- 2026-12-09 用无头 Chromium 经 `http://127.0.0.1:5666`（映射到容器 5668）
  登录并打开系统设置：页面完整加载，无 “网络异常”，控制台无
  `TypeError ... reading 'net'`；桌面存储卡片显示 `0 B / 8 GB`，不再显示
  “已移除”。
- 同一环境实测回收站 `trash`/`list`/`restore`/`clear`、永久删除与同名冲突；
  `setAcl2` 从 `errno 22` 变为成功，并通过“拒绝 → 授予 ACL 后可读 → 撤销后
  再次拒绝”的内核级强制验证。测试见 `tests/test_compat_shim.py`。
- 2026-12-10 离线测试 **144 tests OK（skipped=5）**；跳过项为需要
  `FNOS_URL`/`FNOS_USER`/`FNOS_PASSWORD` 的真实登录/上传测试。
- 2026-12-10 在 `fnos-voltest`、`fnos-vsys` 部署扩展后的 shim 覆盖：
  15 个目标单元全部 `active` 且主进程加载 `perm_access.so`；扫描映射
  `libnperm`/`libnfile`/`libtrimacl` 的进程，结果分别为
  `shim=22/noshim=0` 与 `shim=18/noshim=0`。两个容器内
  `/etc/ld.so.preload` 均按顺序包含 `perm_access.so`、
  `volume_semantics.so`。
- 用 `libnperm` 直接探针在容器内验证 `/vol1/1000/test`：
  `uid=993`（`trim.music`）与 `uid=1000` 的 `trim_access(R_OK/W_OK)` 均为 0，
  `trim_get_perm` 均返回 `0x7`；该目录的 POSIX ACL 含
  `user:trim.music:rwx`。
- 应用中心 `error.log` 中“`trim access stat error ... bad file number`”最后
  一次出现在 10:37（`sysinfo_service` 重启于 10:47 之前）；重启后没有再出现
  新记录。`trim_open_gateway` 的 `trim.file.getSharedAccessibleFolders`
  自 10:23 起已经返回 200。
- 2026-12-10 在 `fnos-vsys` 重新部署两个 shim 与桥后，四个文件服务均
  `active` 且主进程同时加载 `perm_access.so`、`volume_semantics.so`；
  `/run/fnos-perm-access.log` 与 `/run/fnos-volume-semantics.log` 均为
  `0600`；宿主 `http://127.0.0.1:15668/` 返回 `200`。
- 权限 shim 内核差分测试在容器内通过：
  `differential: 24/24 cases compared (acl=1, gacl=1)`；magic 实盘测试的
  trash/purge 成功，非法路径被拒绝。
- **BLOCKED**：没有真实 fnOS 登录凭据，浏览器登录后的文件管理器、应用中心
  与共享协议端到端验证未完成。
- **BLOCKED（安全约束）**：`trim_file_monitor` 依赖 `fanotify_init`，在无
  `CAP_SYS_ADMIN` 的容器中返回 `EPERM` 并 abort；保持该单元 `disabled`，
  不通过提权绕过。相册的实时文件事件因此不可用，退化为周期性扫描。

## [0.1.0] - 2026-12-09

首个开源版本。

### 新增

- 官方 fnOS ISO 的 ISO9660/Rock Ridge 解析与 `trimfs.tgz` 流式读取；
- 从 ISO 重建 OCI 镜像、注入兼容层、生成构建清单；
- CLI：`inspect`、`build`、`init`、`start`、`stop`、`restart`、`status`、
  `logs`、`doctor`；
- 默认关闭的兼容桥 `bridge`：回环 HTTP/WebSocket 代理、JSON-RPC 元数据
  合成/改写、只读虚拟卷 Provider；
- 可选的 FUSE 远程挂载（`fuse_remote_mount`）与受限 rootful loop 存储模式
  （`storage_mode=loop`）；
- 39 个单元测试，覆盖 ISO 解析、配置、运行时参数和兼容桥协议。

### 文档

- 架构、依赖、远程挂载、rootful loop、兼容桥与虚拟卷实验层说明；
- 安全模型、威胁边界、验证状态与已知限制。

### 许可

- 采用 Mozilla Public License 2.0（MPL-2.0）。
