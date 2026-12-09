# 实验路线：虚拟卷元数据模拟

> **状态：阶段 A 只读元数据模拟默认启用并由 `start` 托管；块设备级
> `/sys/block` 模拟仍默认关闭且未实现。不得作为生产存储方案。**
>
> 本文件记录项目对“让 fnOS 看到虚拟本地卷”的明确安全边界。块设备级模拟是
> 刻意的实验设计，不是默认部署行为；默认构建、默认配置和发布镜像仍不伪造
> 块设备。阶段 A 默认启用的桥只改写 JSON-RPC 元数据，不创建、挂载或接管
> 任何块设备。实现与运行方式见 [bridge.md](bridge.md)。

## 1. 决策与目标

目标：在一个一次性、隔离的测试容器中，让 fnOS 相信一个容器目录是本地存储卷，
从而研究：

- 文件管理器显示“存储空间已就绪”所需的最小元数据；
- `/volNN` 目录读写与容量显示是否可用；
- 应用中心安装、相册/影视等依赖本地卷的功能还缺哪些真实能力。

这是兼容性研究实验，不承诺真实块设备语义，也不承诺应用安装成功。

## 2. 允许的模拟范围

块设备级模拟仅允许在**一次性测试容器**、默认关闭、显式启用的情况下。阶段 A
的 JSON-RPC 元数据桥不执行下列操作，也不需要相应能力：

- 在容器挂载命名空间或进程内模拟 `/sys/block`、`/sys/class/block`、
  `/sys/dev/block` 的虚拟条目；
- 模拟 dm/LVM 名称（例如 `dm-0`、`/sys/block/dm-0/dm/name` 返回 `trim_*`）；
- 模拟 `/dev/disk/by-partuuid/*`、`/dev/mapper/*` 等符号链接；
- 模拟挂载状态、`mount()`/`umount2()` 返回值、`statfs`/`statvfs` 容量；
- 模拟虚拟块设备 fd 上的容量与扇区大小 ioctl；
- 预置或让 fnOS 生成与虚拟 PARTUUID 对应的 `mount`/`user_storage` 记录；
- 把 `/volNN` 映射到容器内真实目录或 FUSE 目录，文件读写走该目录。

模拟对象只能是容器内的虚拟条目，不得对应或覆盖任何宿主块设备。

## 3. 明确禁止

- 传入、挂载、格式化或接管宿主块设备（`/dev/sd*`、`/dev/nvme*`、`/dev/loop*`、
  `/dev/mapper/*` 等）；
- 在宿主执行 `losetup`、LVM、device-mapper、分区、`mkfs`、RAID 或 `resize`；
- 使用 `--privileged`；
- 修改宿主 SELinux 策略、加载策略模块、执行 `setenforce 0` 或使用
  `--security-opt label=disable`；
- 在没有明确授权时对宿主目录使用 `:Z` 递归重标记；
- 伪造许可证、登录、授权或账户状态；
- 把模拟结果描述成“真实块设备”“生产可用存储”或“应用中心必然可用”。

## 4. 需要覆盖的识别链路

已有实验表明，只拦截 `is_trim_storage` 不够。fnOS 的本地卷列表主要由
`stor_list` → `list_block_device` 从 `/sys/block` 枚举生成，随后才结合
`is_trim_storage`、`dm/name`、PARTUUID、挂载状态和数据库记录。

虚拟卷层至少需要覆盖：

1. `/sys/block` 枚举与条目属性；
2. `dm/name` 与 `trim_` 名称校验；
3. `is_trim_storage` / `is_dev_diskmapper`；
4. `/dev/disk/by-partuuid` 与块设备节点解析；
5. 挂载/卸载、`/proc/self/mountinfo` 或等价状态；
6. `statfs`/`statvfs` 容量；
7. 块设备 fd 上的必要 ioctl；
8. `mount`/`user_storage` 元数据的一致性。

## 5. 实现候选

### 5.1 LD_PRELOAD 路径虚拟化（优先，无额外能力）

适用于 `triminit`、`trim`、`storage.hdl` 等 C/C++ 服务：

- 拦截 `open/openat`、`stat/lstat/fstatat`、`access`、`readlink`、`opendir` 等，
  把虚拟路径重定向到 `/run/fnos-vdriver/...`；
- 拦截 `mount`/`umount2`，对虚拟卷返回成功，并确保 `/volNN` 已指向真实目录；
- 拦截 `statfs`/`statvfs` 和虚拟块设备 `ioctl`；
- 导出 `is_trim_storage` / `_Z17is_dev_diskmapperPKc` 的兼容实现；
- 日志记录所有被模拟的调用，便于验证边界。

该方案不增加容器 capability，缺点是 Go 静态程序不会经过 libc。

### 5.2 容器命名空间内的假 `/sys/block`

如果卷枚举发生在 Go 服务中，LD_PRELOAD 可能无效，可考虑：

- 在测试容器内使用 `CAP_SYS_ADMIN` 把 `/sys/block` bind 到 `/run` 下的虚拟目录树；
- 只在该容器的挂载命名空间生效，不修改宿主 `/sys`；
- 仍需处理 Go 程序直接发起的 `mount`/`ioctl`，必要时配合预挂载和数据库预置。

该方案需要 `CAP_SYS_ADMIN`，属于高风险能力，只能用于一次性测试容器。

### 5.3 JSON-RPC 兼容桥（阶段 A 已采用）

默认启用的回环代理位于浏览器与 fnOS HTTP 端口之间，只按 RPC 方法名合成或改写
元数据响应。它不需要 `CAP_SYS_ADMIN`，不进入 `/sys`，也不伪造块设备；对 Go 服务同样
有效，因为模拟发生在浏览器与后端之间而不是进程内。代价是只能覆盖前端依赖的
接口，无法让独立的后端服务（例如文件服务 `file.ls*`）真正看到卷。

桥只接受来自自身监听端点的 WebSocket Origin，跨站页面会被 `403` 拒绝；上游返回
的会话过期、权限等失败也不会被改写成成功。实现见 [bridge.md](bridge.md)。

### 5.4 元数据预置

无论采用哪种路径虚拟化，都需要保证：

- `mount` 表记录中的 UUID/PARTUUID 与虚拟设备树一致；
- `user_storage` 与用户/卷映射一致；
- 虚拟卷状态不会因设备未挂载被标记为 `removed`。

## 6. SELinux 要求

- 宿主 SELinux 必须保持 `Enforcing`。
- 不加载自定义策略模块来允许模拟。
- 虚拟目录树放在容器内 `/run` 或 `container_file_t` 路径下，不写宿主。
- 若必须 bind 宿主目录，优先使用已经带 `container_file_t` 标签的专用目录；
  递归 `:Z` 重标记必须单独获得用户授权。
- 因 `CAP_SYS_ADMIN` 出现的 `d-logind`/`imedated` mount `/proc` 拒绝、
  `perf_event`/`bpf` 拒绝应记录为预期内的被拦截行为，不得通过修改策略消除。

## 7. 分阶段验证与停止条件

### 阶段 A：只读元数据（已实现 PoC）

实现方式：`fnos_bridge` 兼容桥。它是不带额外 capability 的回环
HTTP/WebSocket 反向代理，只合成或改写 JSON-RPC 元数据，不模拟 `/sys/block`，
也不创建块设备。虚拟卷元数据模拟默认启用，`start` 会自动把 HTTP 端口发布到
容器内桥（5668）并部署 `fnos-storage-simulation.service`；也可用
`bridge` 手动启动。运行方式见 [bridge.md](bridge.md)。

- 用 `start` 启动容器（默认已部署桥和虚拟卷）；如需关闭模拟，将
  `storage_simulation` 设为 `false` 后 `start --replace`；
- 目标：fnOS 存储页面出现一个虚拟本地卷，`/vol1` 可读；
- 已验证：设置页“设备信息”正常加载；存储页显示“存储空间 1 / 只读 / Basic /
  8 GB”；`/vol1/README.txt` 在容器内可读；
- 已验证的响应来自 `stor.listStor`、`stor.state`、`stor.getUserStorage`、
  `stor.calcSpace` 的桥接结果；桥日志记录 provider 命中；
- 未写 fnOS 数据库，未执行格式化；
- 未打通：文件管理器的 `file.lsDir`/`file.ls` 仍由后端返回无存储错误，
  应用中心、相册/影视和 `/fs` 仍未验证。

### 阶段 B：目录读写

- 把 `/volNN` 映射到真实容器目录；
- 验证创建、读取、删除文件，容量显示合理；
- 停止条件：出现宿主设备访问、宿主 LVM/dm 操作、SELinux 策略修改需求，
  或 fnOS 触发分区/格式化路径。

### 阶段 C：功能边界

- 单独评估应用中心安装、重启恢复、`/fs`、缩略图和回收站；
- 任何需要真实块设备或 `trimafs` 的路径失败都应记录为限制，而不是绕过。

## 8. 清理与回滚

- 删除测试容器和测试镜像；
- 删除容器内虚拟树、`LD_PRELOAD` drop-in 和数据库测试记录；
- 确认宿主机无新增 `fuse.rclone`、dm、loop 或挂载残留；
- 确认 SELinux 仍为 `Enforcing`；
- 若使用过宿主目录，只删除本次创建的文件，并核对目录标签。

## 9. 非承诺

即使虚拟卷在页面上显示正常，也不代表：

- 它是一个真实块设备；
- 应用中心 FPK 安装一定成功；
- 相册、影视、文件监控、缩略图或回收站可用；
- 数据在重启、升级或镜像替换后可靠恢复。

该项目保留的是**可验证的实验能力**，不是生产存储承诺。
