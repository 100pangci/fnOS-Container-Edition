# 存储兼容层探针（实验性，默认不启用）

`storage_compat.c` 用于验证 fnOS 卷判定逻辑在容器中的实际调用形态。它不是默认
构建的一部分，也不会被 `fnos-container build` 自动编译或注入。

## 目的与非目标

目的：

- 记录 `is_trim_storage` / `is_dev_diskmapper` 的调用参数与返回值；
- 仅对构建配置中显式声明的 `/volNN` 容器卷路径返回“有效”；
- 为后续兼容层设计提供动态证据。

非目标：

- 不打开、创建、格式化、分区或重组任何块设备；
- 不伪造 PARTUUID、LVM 元数据或 `/sys/block`；
- 不修改 fnOS 的二进制文件；
- 不绕过登录、授权、许可证或账户校验。

## 静态依据

- `storage.hdl` 通过 `R_X86_64_JUMP_SLOT` 调用 `is_trim_storage`；
- `triminit` 的 `mount_storage(bool)` 也通过 PLT 调用它；
- `storage.hdl` 引用 `is_dev_diskmapper` 的 C++ 修饰符号
  `_Z17is_dev_diskmapperPKc`，因此探针用 `asm` 标签导出同名符号；
- 两个库均带 `BIND_NOW`，但符号重定位仍按全局作用域解析，`LD_PRELOAD` 可拦截
  外部 PLT 调用。

## 构建

在容器内或与容器 glibc 兼容的构建环境中：

```bash
cc -shared -fPIC -O2 -Wall -Wextra \
  -o storage_compat.so storage_compat.c -ldl
```

构建产物不得提交到仓库，也不得打进公开分发的 OCI 镜像。

## 一次性实例中的验证步骤（需明确授权）

1. 使用独立的测试容器和独立的 `data_dir`，不触碰生产实例。
2. 把构建出的 `.so` 复制到容器内，例如
   `/usr/local/lib/fnos-container/storage_compat.so`。
3. 为 `trim_init` 与承载 `storage.hdl` 的主服务创建 systemd drop-in，设置
   `Environment=LD_PRELOAD=...`。
4. 重启对应服务，触发存储页面/`stor.getUserStorage`。
5. 读取 `/run/fnos-storage-compat.log`，确认调用参数是 `/volNN`、`dm-N`、
   PARTUUID 路径还是其他形式。
6. 记录页面行为、`mount` 表变化与服务日志；完成后删除 drop-in、`.so` 和日志，
   或直接销毁测试容器。

## 回滚

删除 drop-in 与 `.so`，重启服务或容器即可。探针不持久化任何系统修改；测试中
写入的 `mount`/`user_storage` 元数据属于一次性实例，随实例销毁。

## 已验证结论

2026-11-16 在一次性容器中完成注入实验，结果如下：

- `is_trim_storage` 的实参是 `/sys/block` 中的设备名（`nvme0n1`、`zram0`），
  不是 `/volNN`；
- 创建 `/vol01`、`/dev/disk/by-partuuid/<uuid> -> /vol01` 并写入 `mount`
  记录后，`stor.getUserStorage` 仍返回 `state:"removed"`；
- `stor_fill_from_db` 只生成“数据库中但设备未挂载”的记录，正常卷由
  `stor_list` → `list_block_device` 从 `/sys/block` 枚举块设备生成；
- 因此单靠拦截 `is_trim_storage` 不能形成正常卷。要让卷出现，必须伪造
  `/sys/block` 块设备视图（违反“不伪造块设备”），或让真实宿主块设备通过校验
  （可能被 fnOS 格式化/接管），两者都不可接受。

本探针仅用于诊断，不应编译进发布镜像，也不应作为生产兼容层。后续若采用
“专用 loop 镜像 + rootful”，需要单独的安全评估和用户授权。
