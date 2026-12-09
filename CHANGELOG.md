# 更新日志

本项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 的结构，
版本号使用 [Semantic Versioning](https://semver.org/lang/zh-CN/)。

## [Unreleased]

### 新增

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
  可自动注入 `trim_main.service`；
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

- 默认启用元数据模拟后，绑定挂载的 `/vol1` 不再被存储页标记为“已移除”，
  条目不再携带 `state` 字段；系统设置不再因 `appcgi.network.net.list`
  缺少 `data.net.ifs` 报“网络异常”；
- 补齐 `stor.general` 合成（此前只处理了别名 `stor.getStorGeneral`），桌面
  状态栏存储卡片不再显示“已移除”，而显示实际容量；
- `status` 在 HTTP 端口仍发布到 nginx 5666 而非模拟桥 5668 时输出明确警告，
  避免“服务 active 但模拟未生效”的误判；
- fnOS 原生 ACL 写入（“给自己赋权限”）不再因缺少 `ACL_MASK` 返回
  `EINVAL`；shim 只补齐标准内核要求的 mask，权限仍由内核强制执行；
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