# 权限兼容层（trimfs magic `faccessat`，实验性、默认关闭）

fnOS 的 `libnperm.so` 不直接使用内核的普通权限接口，而是通过一个 trimfs 私有
的 `faccessat` 调用形态，把“以某个用户身份检查某路径权限”的工作交给内核。
标准 Linux 内核不认识这个调用，返回 `EBADF`；在 Web UI 里表现为文件管理器
无法上传（`file.checkUpload` 返回 `errno: 9`），删除、重命名等操作同样可能
在权限判定阶段失败。

`src/compat/perm_access.c` 是一个 `LD_PRELOAD` shim：它只识别这个 magic 调用，
在用户态按真实的 POSIX mode 与 POSIX ACL 做判定。它**不会**无条件放行，也
不修改任何文件、挂载、SELinux 状态或 fnOS 二进制。

## 调用形态

```
faccessat(0xffffabae, &req, mode, flags)
```

第二个参数不是路径，而是一个 0x20 字节的结构：

```c
struct fnos_access_req {
    const char *path;      /* 偏移 0：绝对路径，如 /vol1/1000 */
    uint32_t flags;        /* 偏移 8：fnOS 私有标志，实测为 0 */
    uint32_t uid;          /* 偏移 12：主体用户 */
    uint32_t ngroups;      /* 偏移 16：附加组数量 */
    uint32_t pad;          /* 偏移 20 */
    const uint32_t *groups;/* 偏移 24：组 id 数组 */
};
```

`mode` 是 `R_OK/W_OK/X_OK` 的组合，与普通 `faccessat` 相同；`flags` 支持
`AT_SYMLINK_NOFOLLOW`。`libnperm.so` 的 `trim_access()` 对同一路径分别以
`R_OK`、`W_OK`、`X_OK` 调用它，再组合成权限位掩码。运行时日志（2026-12-10）
显示主体为 `uid=1000, ngroups=2, groups=1000,1001`，与用户的实际组列表一致。

## 工作方式

shim 只接管 `dirfd == 0xffffabae` 的调用；其他 `faccessat`/`faccessat64`
调用原样透传给 libc。接管后按以下顺序判定：

1. `stat`/`lstat`（`AT_SYMLINK_NOFOLLOW` 时不跟随）；路径不存在则保留
   `ENOENT`、`ENOTDIR`、`ELOOP` 等真实错误；
2. `mode` 含未定义位时返回 `EINVAL`；
3. 请求 `W_OK` 且文件系统只读时返回 `EROFS`（与 `access(2)` 一致）；
4. 主体 `uid == 0`：读写放行；执行仅要求任一执行位（目录始终可搜索）；
5. 读取 `system.posix_acl_access`：
   - 所有者匹配 `ACL_USER_OBJ`；
   - 具名用户匹配 `ACL_USER`，结果与 `ACL_MASK` 相交；
   - 主体组与 `ACL_GROUP_OBJ`/`ACL_GROUP` 匹配时取并集，再与 mask 相交；
   - 都不匹配用 `ACL_OTHER`；
6. 无 ACL 或 ACL 不可用时退回 owner/group/other mode 位；
7. 权限不足返回 `EACCES`。

对 `AT_SYMLINK_NOFOLLOW` 的符号链接本身，Linux 语义是 R/W/X 均允许，shim
同样处理。每次 magic 调用都会向 `/run/fnos-perm-access.log` 追加一行
（最多 4000 行），包含路径、mode、uid、组列表、结果与 errno，便于升级 fnOS
后复核结构布局。

## 安全边界

- **不伪造成功**：权限不足返回 `EACCES`；路径不存在返回 `ENOENT`。测试覆盖
  了允许与拒绝两条路径。
- **不提升权限**：shim 只回答“该主体是否有权限”；真正的 `open`/`rename`/
  `unlink` 仍由内核以调用进程的凭证和内核 DAC/ACL 执行。shim 不调用
  `chmod`/`chown`，不修改 ACL。
- **主体来自调用方**：`uid`/`groups` 由 root 运行的 fnOS 服务（`trim`、
  `uploadsrv`）传入，这是 trimfs 的语义。登录与会话身份仍由 fnOS 认证层
  决定；shim 不参与认证，也不绕过授权。
- **注入范围最小**：只通过两个 systemd drop-in 注入
  `trim_main.service` 与 `trim_upload.service`，不设置全局 `LD_PRELOAD`。
- **不触碰宿主**：不改挂载、不创建块设备、不关闭 SELinux、不修改容器标签。

## 安装、状态与回滚

```bash
fnos-container compat build --kind perm --output perm_access.so
fnos-container compat install --kind perm --container fnos-vsys
fnos-container compat status --kind perm --container fnos-vsys
fnos-container compat uninstall --kind perm --container fnos-vsys --remove-shim
```

或在配置中启用：

```json
{"volume_semantics": true}
```

`start`/`restart` 会同时安装卷语义 shim 与权限 shim。权限 shim 的 drop-in
文件名是 `60-fnos-perm-access.conf`；它列出的 `LD_PRELOAD` 同时包含
`perm_access.so` 与已安装的 `volume_semantics.so`，避免两个 shim 互相覆盖。
每个服务单独记录源码哈希（`perm_access.<service>.source.sha256`），因此共享
`.so` 更新后会重启所有仍在运行旧映射的服务。

回滚：删除 drop-in（或执行上面的 `uninstall`），重启对应服务即可。`--remove-shim`
会同时删除 `.so` 与版本记录。

## 验证记录（2026-12-10，一次性测试容器）

- 修复前：`file.checkUpload` → `{"errno": 9, "result": "fail"}`；
  安装并加载 shim 后 → `{"uploadName": "...", "result": "succ"}`。
- 协议级上传 E2E（与 nginx `/upload` 使用同一 `unix:/run/trim_upload_srv.socket`，
  带真实的 `Trim-Path`/`Trim-Token`/`Trim-Sign`/`Trim-Overwrite`）：
  - 8 MiB 随机内容、Unicode 文件名、子目录路径全部上传成功；
  - 最终文件 SHA-256 与宿主侧一致（根目录由宿主直接读取校验；子目录因
    rootless uid 映射宿主不可读，改用容器内 `sha256sum` 校验同一个 bind mount
    inode）；
  - `Trim-Overwrite: 3` 的最终文件名不含 `.~#N`；`Trim-Overwrite: 0` 保留
    `.~#0` 暂存名，与 fnOS 原生语义一致。
- 拒绝路径（独立进程、`LD_PRELOAD=perm_access.so`）：
  - `uid=2000` 对 `/vol1/1000`（owner 1000:1001, mode 0755）请求 `W_OK`
    → `EACCES`；
  - 同一主体请求 `R_OK` → 允许；`uid=0` 请求目录 `X_OK` → 允许；
  - 不存在的路径 → `ENOENT`（日志 errno 2）。
- Web UI：headless Chrome 中 CDP 原生文件拖拽与文件选择器无法驱动
  Semi Upload 组件（未发出 `/upload`），因此 UI 端到端标记为 **BLOCKED**，
  需在带图形界面的真实浏览器中复测；这不影响上述协议级验证的结论。

## 已知限制

- 只识别 `dirfd == 0xffffabae`；其他 `faccessat` 调用透传。
- 结构体布局基于当前 fnOS 版本的实测与反汇编。升级 fnOS 后应先查看
  `/run/fnos-perm-access.log` 中的 uid/组数量是否合理。
- 不模拟 immutable/append-only 属性、SELinux 检查或挂载选项的完整集合；
  这些仍由内核在真实 I/O 时执行，shim 只负责 DAC/ACL 判定。
- 若未来版本改用 `faccessat2` 系统调用或直接 `syscall()`，需要扩展拦截面。
- 该 shim 是用户态兼容措施，不改变 fnOS 二进制，也不代表已经获得 trimfs
  的完整语义。
