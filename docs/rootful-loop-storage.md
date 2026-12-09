# 实验路线：rootful + 专用 loop 镜像

> **状态：宿主及受限 rootful 容器的只读 loop 访问通过；fnOS 原生存储未验证，默认关闭。**
>
> CLI 已实现 loop 参数校验与传入；这不代表 fnOS 能识别或使用该设备。
> 本路线不解决 device-mapper 全局隔离，也不会恢复 `trimafs` 聚合语义，
> 不能作为默认部署或生产可用承诺。

## 目标与边界

验证真实 Linux 块设备能否让 fnOS 原生存储链路工作，减少对私有函数拦截的依赖。
loop 将普通文件呈现为块设备，不使用硬件虚拟化。候选数据目标是专用镜像文件，
但仅传入该设备不能保证所有存储管理操作都局限于文件内。

CLI 不运行 `losetup`、分区、格式化或 LVM 命令，不使用 `--privileged`，
不自动传入宿主磁盘或 `/dev/mapper/control`。容器内 fnOS 的启动服务仍可能
执行存储管理，因此运行真实 fnOS 前必须核查其启动路径；“没有点击创建存储”
不等于“没有存储写入”。

## 已有证据

- 目录绑定到 `/vol01`、插入数据库记录不足以形成可用本地卷。
- 现有分析发现 fnOS 枚举 `/sys/block`，本地卷识别涉及 device-mapper 和
  `trim_` LVM 名称；没有证据证明它接受裸 loop 作为可创建存储的磁盘。
- `trimafs` 是 `/fs` 聚合视图的独立依赖。loop/LVM 成功也不能证明文件监控、
  缩略图、回收站和原生应用全部正常。
- 应用中心要求本地卷 ID 及可用容量，远程挂载不能直接替代。

### 2026-11-16 宿主只读核查

测试宿主内核为 Fedora 45 系列 `7.x`：

- 测试用户 UID 1000，不属于 `disk` 组；Podman 为 rootless。
- `/dev/loop-control` 属于 `root:disk`，权限 `0660`；未发现 `/dev/loopN` 节点。
- `losetup -f` 返回“权限不够”；不能据此断言内核不支持 loop。
- `/dev/mapper/control` 存在，测试用户无读写权限；rootful Podman socket 不存在。
- 初次 `sudo -n true` 返回“需要密码”。随后通过管理员授权弹窗在同一次
  sudo 调用中完成了下列管理员只读检查；独立 `sudo -v` 的缓存未跨工具进程生效。
- `/proc/filesystems` 包含 ext4、Btrfs、XFS 和 FUSE，不包含 trimafs；
  `/sys/module/dm_mod` 存在，`/sys/module/trimafs2` 不存在。
  单凭 `/sys/module` 中没有条目，不能判定某功能不可用。
- `losetup`、LVM、`dmsetup`、`mkfs.ext4` 工具存在；未执行写入命令。
- 现有 `fnos-test` 的设备列表和额外 capability 列表均为空，未启用 privileged。
  该实例不能用来证明本轮 FUSE 或 loop 配置有效。

管理员只读检查成功（退出码 0）：

- `lsblk` 显示宿主有一块 NVMe 磁盘及其分区，根文件系统为 XFS，另有 zram swap。
- `losetup --list` 未报告已绑定 loop；`dmsetup ls --tree` 返回 `No devices found`。
- `pvs/vgs/lvs --readonly` 均未报告对象。此结果仅代表当前工具配置下的发现结果，
  不能证明宿主磁盘上绝不存在未发现的 LVM 元数据。
- 当前内核配置为 `CONFIG_BLK_DEV_LOOP=m`、`CONFIG_BLK_DEV_DM=y`、
  `CONFIG_EXT4_FS=y`、`CONFIG_XFS_FS=m`、`CONFIG_BTRFS_FS=y`。
  配置证明构建支持，后续只读实验已验证 loop 设备能成功绑定。
- 本地数据目录所在文件系统当时可用约 337 GiB，候选 `loop-probe` 子目录不存在。

以上基线检查没有创建、绑定或格式化设备，也没有运行 rootful fnOS。

### 2026-11-16 只读 loop 实验

用户明确授权后，在本地数据目录 `loop-probe/readonly-9s_d38ej/` 下新建
64 MiB 稀疏文件 `blank.img`，执行只读绑定并核对设备身份：

- `losetup --find --show --read-only --nooverlap` 返回 `/dev/loop0`。
- 查询到的 backing file 与新文件一致，`ro=true`、`offset=0`。
- `blockdev --getsize64` 返回 `67108864`，`blockdev --getro` 返回 `1`。
- 解绑前再次核对归属；执行 `losetup --detach` 后查询得到空的 loop 列表。
- 实验退出码为 0，输出包含 `READONLY_LOOP_CHECK_PASSED` 和 `LOOP_DETACHED`。
- 文件及 `probe.log` 保留在本机；未格式化、未创建 LVM、未启动 fnOS。

该实验只证明当前宿主能提供真实的只读 loop 设备并完成解绑，不证明容器设备
访问、fnOS 原生枚举、本地卷、应用安装或 `trimafs` 替代方案可用。
后续容器访问实验结果见下一节。

### 2026-11-16 受限容器只读访问

用户授权后，将已有 fnOS OCI 镜像仅在本机从 rootless 存储转入 rootful
Podman，重新只读绑定上述空白文件。实验通过 `/bin/sh` 覆盖 `/sbin/init`，
没有启动 systemd、`trim_init` 或其他 fnOS 服务。关键参数：

```text
--pull=never --network=none --read-only --read-only-tmpfs=false
--systemd=false --cap-drop=all --security-opt=no-new-privileges
--device=/dev/loop0:/dev/loop0:r --entrypoint=/bin/sh
```

设备号是本次动态绑定结果，不是可复用的固定配置。两次测试均退出 0，补充复测确认：

- 容器内设备是 `block special file 7:0`，与宿主目标设备类型和设备号一致。
- 容器内 `blockdev` 查询只读属性为 `1`、容量为 `67108864`，断言均通过。
- 读取一个 512 字节扇区到 `/dev/null` 成功，不输出文件内容。
- `CapInh/CapPrm/CapEff/CapBnd/CapAmb` 均为零，`NoNewPrivs=1`。
- `/dev/mapper/control` 与 `/dev/loop-control` 在容器中不存在。
- inspect 报告根文件系统只读、网络模式 `none`；测试前后 SELinux 均为 Enforcing。
- 实验容器已删除，解绑后 loop 列表为空；镜像、空白文件和本地日志保留。

Podman 6.1.3 的 `HostConfig.Devices` 报告 `PathOnHost=/dev/vcs`、
`PathInContainer=/dev/loop0`、空 `CgroupPermissions`。宿主 `/dev/vcs` 是字符设备
7:0，而 loop0 是块设备 7:0；容器内的直接检查确认实际访问的是块设备。
报告异常的原因仍未确认，不能仅凭 inspect 的兼容字段证明实际设备访问控制。
本次未核查运行时 cgroup BPF，也未通过写入尝试测试设备拒写，不能扩大为完整
隔离审计通过。SELinux 保持 Enforcing 不等于已核查全部 AVC 日志。

该结果证明当前宿主上的受限 rootful 容器可以读取专用只读 loop，不能证明 fnOS
会将裸 loop 识别为可用磁盘，也未验证 LVM、可写文件系统、`/fs` 聚合或应用安装。
后续需先核查原生枚举和启动存储行为，再单独准备初始化实验。

### 启动配置核查与下一阶段边界

现有 `fnos-test` 的 `trim_init.service` 执行 `/usr/trim/bin/triminit`；
`trim_main.service` 执行 `/usr/trim/bin/trim`，在前者之后启动，配置为
`Restart=always`、`RestartSec=5`。服务文件未直接列出 LVM 命令，不能据此
排除程序内部扫描、写入或激活存储。

`/etc/lvm/lvm.conf` 的 filter、global_filter、use_devicesfile 和
event_activation 相关设置均为注释；`lvmlocal.conf` 无对应生效赋值。
构建代码没有注入 LVM 扫描限制。实际默认行为还受 LVM 版本影响，不能把这些
配置当作设备隔离边界。

下一阶段候选为一次性真实 fnOS 服务启动观察，须单独授权，因为此前实验明确
不启动 fnOS 服务。仍只传入内核只读的空白 loop，并使用设备读取权限；不传入
mapper/control、loop-control 或宿主磁盘，不授予 SYS_ADMIN、SYS_RAWIO、
SYS_MODULE，移除 MKNOD，保留 SELinux Enforcing。不以 LVM filter 替代这些
限制。容器系统层允许写入以支持数据库及 systemd，所有状态独立于现有实例；
网络不接外网，不映射公开端口。先检查有效设备访问规则和服务状态，再观察枚举。

该阶段仅观察，不创建存储、不修改卷数据库、不加载判定拦截层。需要额外能力或
出现未知设备访问时停止，不自动放宽。当前 64 MiB 且只读的 loop 可能因容量、
只读属性或设备类型被 fnOS 排除；阴性结果不能推导出所有 loop 路线均不可行。
初始化向导若阻塞原生枚举，也应单独记录，不将其归因于块设备。
结束后删除一次性容器并核对解绑；比较实验文件校验值与宿主 dm/LVM 基线。
不采用虚拟机来执行上述实验。

## 分阶段实验

各阶段记录命令、退出状态、设备身份和必要日志；未通过前不进入下一阶段。

### A. 管理员只读检查

管理员权限就绪后，检查内核配置、loop 支持、SELinux 状态及现有设备关系。
记录宿主 PV/VG/LV 的 UUID、dm 设备和挂载状态作为基线；LVM 报告命令须采用
适合当前版本的只读选项。不要为了获取基线激活卷、加载模块或修改配置。

确认本地 OCI 镜像在 rootful 存储中的可用性：rootless 与 rootful Podman
通常使用不同的镜像库。需要转移时只在本机操作，不上传包含 fnOS 文件的镜像。

若发现现有宿主 LVM 或无法明确限定管理范围，先停止并评估冲突，不能直接让
fnOS 使用全局 device-mapper 控制接口。

### B. 专用镜像与设备可见性

先准备具体操作清单：新目录、新文件路径、大小、可用宿主空间、loop 绑定方式、
唯一实验标识及清理顺序。创建与绑定必须单独明确授权；不得截断已有文件，
不得使用固定的 `/dev/loop12` 假定设备归属。稀疏文件逻辑容量不代表宿主有足够空间。

绑定后记录实际返回的设备、major/minor、backing file、偏移及大小。
先用不会启动 fnOS 服务的受控进程验证容器设备访问；只传入目标设备，
不传入 loop-control、mapper/control 或宿主 `/dev`。检查 `/sys/block` 的
可见性与 `/dev` 的实际可访问性，二者不是同一隔离边界。

随后核查 fnOS 启动服务，明确它们是否会自动扫描、激活或修改存储。
只有这部分行为可控后，才启动一次性 fnOS 实例观察原生枚举结果。
不伪造设备枚举，不在此阶段点击创建存储。

**停止条件：** 无法确认 backing file、存在非目标设备访问、启动行为不明确，
或 fnOS 不识别 loop。设备未被识别时保存证据，不直接扩大权限。

### C. LVM 与文件系统初始化

这一阶段尚无可执行的批准方案。必须先确定 fnOS 需要的实际设备布局、
LVM 配置、device-mapper 控制权限，以及宿主预建卷是否能满足需求。
不得仅凭 `trim_` 名称猜测布局并初始化存储。

若必须让容器拥有全局 dm 控制能力，需要重新评估部署边界；LVM filter 或
`LVM_SYSTEM_DIR` 只能约束遵守配置的程序，不能隔离内核 dm 控制接口。
明确写入目标和影响后，才提交格式化/初始化操作供用户授权。

### D. 功能验证

- [ ] 原生枚举识别专用设备，设备链能追溯到专用镜像；
- [ ] 本地卷状态正常且 `/volNN` 可读写；
- [ ] 文件管理器上传、下载、删除，下载内容校验一致；
- [ ] 重启后卷与数据恢复；
- [ ] 应用中心安装并启动一个原生应用，验证应用数据持久化；
- [ ] 单独验证 `/fs`、权限、文件事件、缩略图和回收站；
- [ ] 宿主存储基线无非预期变更，SELinux 保持 Enforcing；
- [ ] Fedora 链路成立后，再安排 Debian/Ubuntu 真实运行验证。

当前均未完成。单元测试不替代以上验证，用户已选择暂缓跨发行版实测。

## 已实现的配置接口

以下只是参数示例，设备号必须取自已核实的实际绑定结果：

```json
{
  "storage_mode": "loop",
  "loop_device": "/dev/loop12",
  "loop_allow_sys_admin": true
}
```

loop 选项增加 `--device /dev/loop12 --cap-add SYS_ADMIN`，不配置 LVM，
不建立 dm 映射，也不处理 `/fs`。当前 CLI 的设备路径校验不能证明设备属于
专用镜像；运行前仍须核实 backing file。不得把这份配置当作完整安装步骤。

## 清理原则

先停止实验实例并确认进程退出，再查清目标设备上的挂载和 holders。
按依赖顺序卸载目标文件系统、停用本实验的 LV/VG 或 dm 映射，然后解除 loop。
最后确认无残留引用，才删除专用镜像文件。

设备身份必须由本次记录的 UUID、backing file 和依赖关系确定；不能按
`trim_*` 名称批量删除，也不能在存在活动 dm 依赖时先解除 loop。
出现不明确的依赖时停止清理并报告，不猜测归属。
