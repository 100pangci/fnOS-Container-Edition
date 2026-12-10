# 卷语义兼容层（回收站 / POSIX ACL，实验性、默认关闭）

> 同一配置项 `volume_semantics: true` 还会安装权限兼容层（trimfs magic
> `faccessat`），见 [perm-access.md](perm-access.md)。两者共同构成标准内核上的
> 文件管理器兼容层；本文只描述回收站与 ACL mask 部分。

fnOS 的卷由专有内核模块 `trimfs` 提供。文件管理器的“删除到回收站”、回收站
清空和原生 ACL 编辑，依赖 `trimfs` 的两项内核行为；当 `/volN` 只是 bind mount
的普通目录时，这两项行为在标准 Linux 内核上都不存在：

1. **删除拦截**：文件管理器不调用普通 `unlink`，而是用负的 `dirfd`
   （magic）调用 `unlinkat`，由 `trimfs` 在核心里把目标移动到
   `/volN/<uid>/.@#local/trash`。标准内核直接返回 `EBADF`，删除失败。
2. **ACL blob**：fnOS 写入的 POSIX ACL 含具名 uid 条目但没有 `ACL_MASK`。
   标准内核要求“含具名条目必须带 mask”，`setxattr` 返回 `EINVAL`，
   于是 UI 里“给自己赋权限”报错。

`src/compat/volume_semantics.c` 是一个 `LD_PRELOAD` shim，在用户态补齐这两项
语义。它不创建块设备、不改挂载、不关闭 SELinux、不修改 fnOS 二进制，也不
直接放行任何权限检查；ACL 仍然由内核按写入的 xattr 强制执行。

## 工作方式

shim 注入承载删除/ACL 逻辑的 fnOS 服务：`trim_main.service`
（`filemanager.hdl`）、`finder_service.service` 与 `filestor_service.service`
（文件管理器后端同样会代用户执行删除）。三者都加载同一份
`volume_semantics.so`：

- 拦截 `unlinkat` 与 `syscall(SYS_unlinkat, ...)`；仅当 `dirfd < -100` 且等于
  `-7125/-7126/-7127/-7128` 时接管，其余全部透传到 libc；
- 是否按目录处理由 `AT_REMOVEDIR` 决定；
- **trash**（`-7126/-7128`）：校验路径形如 `/volN/<uid>/<相对路径>`
  （拒绝 `.`、`..`、空组件和控制字符），确保
  `/volN/<uid>/.@#local/trash` 存在，用 `renameat2(RENAME_NOREPLACE)`
  移入回收站；同名条目自动尝试 `name.1`、`name.2`…；追加一行
  `trash-index.jsonl` 记录原路径。**不使用普通 `renameat` 回退**，避免覆盖
  已有回收站条目造成数据丢失；无法安全移入时返回错误并保留源文件；
- **镜像目录层级**：回收站内按原目录结构放置条目
  （`/vol1/1000/sub/n.txt` → `.@#local/trash/sub/n.txt`）。原生
  `req_trash_restore` 用 `/.@#local/trash/` 之后的相对路径拼出
  `vol%u/%u/%s` 原路径再复制回去；扁平布局只能恢复到用户根；
- **目录删除合并**：原生递归删除会先逐个子项移入回收站、最后移动已空的
  目录本身。此时镜像目录已存在，shim 直接删除空源目录而不产生
  `sub.1` 这类重复条目；
- **purge**（`-7125/-7127`）：文件用 `unlink`；目录用
  `openat(O_NOFOLLOW|O_DIRECTORY)` + `fdopendir` 递归删除，子项
  `unlinkat(..., AT_REMOVEDIR)`，不跟随符号链接；删除成功后清理回收站内
  变空的镜像父目录（只删空目录，非空则保持原样，避免并发删除丢失条目）；
- **ACL**：包装 `setxattr`/`lsetxattr`/`fsetxattr`。若
  `system.posix_acl_access`/`default` 含有具名 user/group 却没有 `ACL_MASK`，
  在 `ACL_OTHER` 前插入 mask，权限取 group_obj、具名 user、具名 group 的并集；
  其余情况原样透传。写入后 ACL 由内核执行，不做任何权限放行。

日志写入容器内 `/run/fnos-volume-semantics.log`（复用各服务的进程），
只记录 trash/purge/镜像目录清理与 ACL mask 修正，不记录文件内容或凭据。

### 恢复请求的真实载荷

`file.trash.restore` 的 `files` 是**字符串数组**，元素为回收站内条目的
相对路径（前端用 `volN/<uid>/.@#local/trash/<name>` 形式）。若传入对象
（如 `{"path": ...}`），原生处理器会把它当作空字符串跳过，RPC 仍返回
`{"result":"succ"}` 但什么都不做——这是“恢复成功却仍在回收站”的常见原因。
`filemanager` 在该路径中查找 `/.@#local/trash/` 标记，取标记后的相对路径
与 `volN/<uid>/` 拼出原路径，再逐级 `mkdir` + 复制回去。

## 启用方式

配置（默认关闭）：

```json
{
  "volume_semantics": true
}
```

`fnos-container start`（含 `--replace`）在容器启动后会：

1. 等待 `trim_main.service` 变为 active；
2. 构建并复制 `volume_semantics.so` 到
   `/usr/local/lib/fnos-container/volume_semantics.so`；
3. 写入
   `/etc/systemd/system/trim_main.service.d/50-fnos-volume-semantics.conf`
   （`Environment=LD_PRELOAD=...`）；
4. 重启 `trim_main.service`，并确认 shim 已出现在主进程 `/proc/<pid>/maps`。

已安装且已在进程内加载时不会重复复制或重启（`action: already-loaded`）。
`fnos-container restart` 同样会校验并在缺失时安装。`fnos-container status`
显示是否启用以及运行中是否已加载。

手工管理：

```bash
PYTHONPATH=src python3 -m fnos_container compat build --output /tmp/volume_semantics.so
PYTHONPATH=src python3 -m fnos_container compat install --container fnos
PYTHONPATH=src python3 -m fnos_container compat status  --container fnos
PYTHONPATH=src python3 -m fnos_container compat uninstall --container fnos --remove-shim
```

安装/卸载会短暂重启 `trim_main`，进行中的 Web/WebSocket 会话会断开一次
（容器本身不重启，刷新页面即可恢复）。`volume_semantics` 只影响容器内进程；
宿主 SELinux 保持 Enforcing，无需 `--privileged` 或 `CAP_SYS_ADMIN`。

## 已验证（2026-12-09，Fedora 45 + rootless Podman）

- 回收站（顶层文件）：`file.rm {moveToTrashbin:true}` 成功后
  `file.trash.list {uid}` 列出条目；`file.trash.restore
  {"files":["vol1/1000/.@#local/trash/top.txt"]}` 返回 succ 且文件真实回到
  `/vol1/1000/top.txt`（日志见 `rename` + 条目消失）；
- 回收站（嵌套目录）：删除 `/vol1/1000/sub/n.txt` 后回收站镜像为
  `.@#local/trash/sub/n.txt`；恢复该文件或整体恢复 `trash/sub` 都回到
  `/vol1/1000/sub/n.txt`，`file.ls vol1/1000/sub` 可见；
- 目录整体删除：`file.rm` 一个非空目录只产生一个回收站条目（不会出现
  `sub.1` 之类的重复），说明空源目录与已存在的镜像目录正确合并；
- 永久删除：`moveToTrashbin:false` 后文件/目录被递归删除，符号链接不被跟随；
  从回收站彻底删除嵌套条目后，空的镜像父目录被清理，`trash.list` 不再有
  幽灵条目；
- 清空回收站：`file.trash.clear`（purge magic、相对路径）成功，trash 目录清空；
- 同名冲突：`renameat2(RENAME_NOREPLACE)` 加上后缀策略，旧条目不被覆盖；
- ACL：与 UI 等价的无 mask `setAcl2` 从 `errno 22` 变为成功，
  `file.getAcl` 返回 `owner 7 / uid 1000 perm 7 / group 5 / mask 7 / other 5`；
  内核级验证：6 位 `mode 600`、root 所有的文件，先拒绝其他用户读取；
  写入带 mask 的 ACL 后同一用户可读；撤销 ACL 后恢复拒绝；
- 容器内 `trim_main` 主进程 `/proc/<pid>/maps` 含 `volume_semantics.so`，
  Web 5666 返回 200；宿主与容器均未关闭 SELinux。

## 已知限制与边界

- 只覆盖走到 `trim_main` 文件管理器 RPC 的删除/ACL 流程；SMB/NFS 等直接
  内核删除路径尚未接入，不能声称 SMB 删除也会进入回收站。
- 恢复完全由原生 `filemanager` 完成（`copy_path` 逐级 `mkdir` + 复制），
  不是 shim 实现；shim 只负责“镜像布局 + 空目录合并 + 空目录清理”。
- `file.trash.restore` 的 `files` 必须是字符串数组；传 `{"path": ...}` 对象
  会被原生处理器跳过但仍返回 succ（见“恢复请求的真实载荷”）。
- 镜像父目录的清理只删除空目录；与并发删除竞争时保留目录（安全优先）。
- 路径校验保证前缀为 `/volN/<uid>/...`，但中间组件由内核按普通符号链接语义
  解析；这与标准 `unlinkat` 的行为一致，容器内攻击面仍受容器权限约束。
- `.@#local`/`trash` 为普通目录；并发创建时使用 `mkdir` + `EEXIST` 处理，
  崩溃后不会丢数据，但极端并发下的元数据记录可能缺少一行（条目仍可从目录
  枚举恢复）。
- 该 shim 是实验能力，默认关闭；只注入 `trim_main.service`，卸载即恢复原行为。