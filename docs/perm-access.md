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

### 主体组列表的解析

`uid == 0xffffffff` 表示“当前进程的 fsuid”。其他 uid 由 shim 用容器 NSS
的 `getpwuid_r()` + `getgrouplist()` 重新解析，而不是直接相信请求里的
`groups` 数组：`trim_get_perm` 反汇编显示 `ngroups = flags & 0x80`，groups
槽位在部分调用中存放的是内部缓存节点指针，把 `0x80` 当作数组长度读取会
越界并把随机内存解释成 gid，可能意外放宽权限。

只有在 NSS 中找不到该 uid 时，才使用调用方给出的列表，且数量必须
`1..1024`；否则退回到主组。该行为由 `test_trim_subject_groups()` 覆盖：
比对 `getgrouplist()` 的组集合、验证未知 uid 的显式列表被保留、验证
`ngroups=0x80` 的伪指针不会被当成组数组。

## 工作方式

shim 只接管 `dirfd == 0xffffabae` 的调用；其他 `faccessat`/`faccessat64`
调用原样透传给 libc。接管后按以下顺序判定：

1. `stat`/`lstat`（`AT_SYMLINK_NOFOLLOW` 时不跟随）；路径不存在则保留
   `ENOENT`、`ENOTDIR`、`ELOOP` 等真实错误；
2. 校验路径的每个祖先目录：主体必须对每一级目录拥有搜索（`X`）权限。
   canonical 链用 `O_PATH|O_NOFOLLOW` 逐级固定，避免检查后被替换；
3. `mode` 含未定义位时返回 `EINVAL`；
4. 请求 `W_OK` 且文件系统只读时返回 `EROFS`（与 `access(2)` 一致）；
5. 主体 `uid == 0`：读写放行；执行仅要求任一执行位（目录始终可搜索）；
6. 读取 `system.posix_acl_access`：
   - 所有权先按 `ACL_USER_OBJ` 判定；
   - 具名用户匹配 `ACL_USER`，结果与 `ACL_MASK` 相交；
   - 主体组与 `ACL_GROUP_OBJ`/`ACL_GROUP` 匹配时取并集，再与 mask 相交；
   - 都不匹配用 `ACL_OTHER`；
   - **ACL 存在但解析失败时返回 `EIO`，绝不回退到 mode 位**；只有完全没有
     ACL 时才使用 owner/group/other；
7. 权限不足返回 `EACCES`。

符号链接按 Linux 语义处理：`AT_SYMLINK_NOFOLLOW` 时符号链接本身 R/W/X 均
允许；悬空链接返回 `ENOENT`；父目录中的符号链接通过文本前缀与 canonical
链共同校验，防止 TOCTOU 替换。

每次 magic 调用都会向 `/run/fnos-perm-access.log` 追加一行（最多 4000 行），
包含路径、mode、uid、组列表、结果与 errno，便于升级 fnOS 后复核结构布局。
路径中的控制字符会被转义，避免日志注入；日志文件以 `0600` 创建，并在打开
后 `fchmod` 为 `0600`。

## 典型故障链：为什么“只给文件服务装 shim”不够

应用设置里的“路径无法访问”、音乐 `getSharedAccessibleFolders` 500、相册
“无存储空间权限”看起来是三个应用的问题，实际都落在同一条链上：

1. `trim_app_center` 的 `WithDataAccessiblePaths`（Go）为每个授权路径调用
   `trim access stat`；
2. 该调用经 trim-rpc 转发给 `sysinfo_service` 的
   `com.trim.sysinfo.trimAccessStat`，由 `libnperm` 发 magic `faccessat`；
3. `sysinfo_service` 若在 shim 安装前就已启动，`/etc/ld.so.preload` 对它
   无效（preload 只影响之后 `exec` 的进程），stock 内核返回 `EBADF`；
4. 应用中心把 `bad file number` 当作“路径不可访问”，于是已授权的
   “读写”文件夹仍标红。

因此判定一个部署是否完整，不能只看 `trim|upload|finder|filestor` 四个进程：
应扫描所有映射了 `libnperm.so`/`libnfile.so`/`libtrimacl.so` 却没有映射
`perm_access.so` 的进程。2026-12-10 在两个容器中这样扫描后，
`shim=22/noshim=0`、`shim=18/noshim=0`，即所有相关进程都已覆盖。

同类坑还包括：

- 应用中心启动的子应用（`trim.photos`、`trim.music`）会清空环境变量，
  drop-in 的 `LD_PRELOAD` 传不进去；必须依赖 `/etc/ld.so.preload`；
- 应用进程在 shim 安装前启动时不会自动重新映射，需要重启应用；
- 只重启 `trim_app_center` 不会重启它已经拉起的应用子进程。

## 安全边界

- **不伪造成功**：权限不足返回 `EACCES`；路径不存在返回 `ENOENT`。测试覆盖
  了允许与拒绝两条路径。
- **不提升权限**：shim 只回答“该主体是否有权限”；真正的 `open`/`rename`/
  `unlink` 仍由内核以调用进程的凭证和内核 DAC/ACL 执行。shim 不调用
  `chmod`/`chown`，不修改 ACL。
- **主体来自调用方**：`uid`/`groups` 由 root 运行的 fnOS 服务（`trim`、
  `uploadsrv`）传入，这是 trimfs 的语义。登录与会话身份仍由 fnOS 认证层
  决定；shim 不参与认证，也不绕过授权。
- **覆盖所有需要判定权限的服务**：除文件服务外，`sysinfo_service`、
  `trim_app_center`、`trim_open_gateway`、`share_service`、`dlcenter`、
  `multiple-downloads`、`backup_service`、`sysrestore`、`imagesrv`、
  `trim_sharelink`、`eventlogger` 也会调用 `libnperm`/`libtrimacl`。每个
  单元写一个 `60-fnos-perm-access.conf` drop-in，并把两个 shim 写入容器内
  `/etc/ld.so.preload`：应用中心启动的应用会清空子进程环境变量，只有全局
  preload 能覆盖到它们。两个 shim 都使用惰性初始化（`pthread_once`，没有
  ELF constructor），普通系统调用原样透传。
- **不启动未运行的服务**：`ensure` 只为已运行的服务重启；未运行的服务只写
  drop-in，避免把 `sysrestore` 这类一次性单元当作副作用启动。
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
安装完成后还会写入容器内 `/etc/ld.so.preload`（保留其他既有条目，去重并
把本项目的 shim 放在最前），这样应用中心清空环境变量后拉起的子进程也能
加载 shim。每个服务单独记录源码哈希
（`perm_access.<service>.source.sha256`），因此共享 `.so` 更新后会重启所有
仍在运行旧映射的服务。

`ensure_perm_shim()` 可以反复调用：已加载且版本一致的服务不会重启；不存在
的单元记为 `missing` 并跳过；未运行的单元记为 `configured-inactive`，只写
drop-in 而不启动。

回滚：执行上面的 `uninstall` 会移除 drop-in、从 `/etc/ld.so.preload` 中
删除 `perm_access.so`（保留其他 shim 和外部条目），并只重启原本处于
运行状态的服务。`--remove-shim` 还会删除 `.so` 与版本记录。卸载后，仍在
运行的进程会继续持有旧映射，直到它们下一次重启。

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

### 2026-12-10 内核差分与最终部署

- `-DFNOS_PERM_SELFTEST` 构建的差分测试在 `fnos-vsys` 内运行：
  `differential: 24/24 cases compared (acl=1, gacl=1)`，随后 `ok`。测试用
  `fork` + `setgroups`/`setresgid`/`setresuid` 切换到目标主体，把 shim 判定
  与内核 `access`/`faccessat2(AT_SYMLINK_NOFOLLOW)` 逐项比较；root 下若
  oracle 不可用会直接失败，不会静默跳过。
- 重新构建并部署两个 shim 到 `fnos-vsys`，重启
  `trim_main.service`、`trim_upload.service`、`finder_service.service`、
  `filestor_service.service` 后，四个进程的 `/proc/<pid>/maps` 均包含
  `perm_access.so` 与 `volume_semantics.so`。
- `/run/fnos-perm-access.log` 与 `/run/fnos-volume-semantics.log` 均为
  `-rw-------`（0600）。
- magic 实盘测试：trash 后文件进入
  `/vol1/1000/.@#local/trash/`，purge 成功删除；`/etc/passwd` 返回
  `EINVAL`；不存在的卷路径返回 `ENOENT`（仅 volume shim 时是 `ENODEV`），
  均属于拒绝而非放行。

### 2026-12-10 全服务覆盖与全局 preload 复验

- 在 `fnos-voltest`、`fnos-vsys` 执行 `ensure_perm_shim()`：15 个目标服务
  全部 `action: installed`，主进程均处于 `active` 且映射 `perm_access.so`；
  再次执行时全部 `already-loaded`，`global_preload.changed == false`，说明
  幂等。
- 扫描两个容器内所有映射 `libnperm.so`/`libnfile.so`/`libtrimacl.so` 的进程：
  `fnos-voltest` 为 `shim=22/noshim=0`，`fnos-vsys` 为 `shim=18/noshim=0`。
- 两个容器的 `/etc/ld.so.preload` 内容均为
  `/usr/local/lib/fnos-container/perm_access.so` 与
  `/usr/local/lib/fnos-container/volume_semantics.so`（顺序固定）。
- 直连 `libnperm` 的探针（在容器内执行，受全局 preload 影响）对
  `/vol1/1000/test` 的结果：`uid=993`（`trim.music`）与 `uid=1000` 的
  `trim_access(R_OK)`、`trim_access(W_OK)` 均为 `0`，
  `trim_get_perm` 均为 `0x7`。该目录 ACL 为
  `user::rwx,user:trim.music:rwx,group::r-x,mask::rwx,other::r-x`。
- 应用中心 `error.log` 中 `trim access stat error ... bad file number`
  的最后一条为 10:37:56；`sysinfo_service` 于 10:47:22 重启后未再出现。
  这验证了“应用中心自身已加载 shim、但被调用的 sysinfo 进程仍是旧映射”
  这一层故障。

## 已知限制

- 只识别 `dirfd == 0xffffabae`；其他 `faccessat` 调用透传。
- 结构体布局基于当前 fnOS 版本的实测与反汇编。升级 fnOS 后应先查看
  `/run/fnos-perm-access.log` 中的 uid/组数量是否合理。
- 不模拟 immutable/append-only 属性、SELinux 检查或挂载选项的完整集合；
  这些仍由内核在真实 I/O 时执行，shim 只负责 DAC/ACL 判定。
- 若未来版本改用 `faccessat2` 系统调用或直接 `syscall()`，需要扩展拦截面。
- 该 shim 是用户态兼容措施，不改变 fnOS 二进制，也不代表已经获得 trimfs
  的完整语义。
