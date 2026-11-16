# 可选方案：rootful + 专用 loop 镜像

> **状态：未验证、opt-in、高风险。**
>
> 本文描述的配置已实现参数生成与校验，但尚未在真实环境执行验证。它不解决
> device-mapper 全局隔离问题，不能作为默认部署，也不能声称生产可用。

## 目的

在共享宿主内核的容器中，为 fnOS 提供一个**仅用于该容器的**块设备，使 fnOS
可以在其中创建 LVM/文件系统，从而让文件管理器、应用中心等依赖 `/volNN` 的功能
获得块设备语义。

## 非目标

- 不自动创建、格式化、分区或挂载任何设备；
- 不传递宿主真实磁盘（`/dev/sd*`、`/dev/nvme*` 等）；
- 不使用 `--privileged`；
- 不影响宿主已有 LVM/存储。

## 前置条件

- rootful Podman 或 Docker；rootless 会被 `fnos-container start` 直接拒绝。
- 用户已在宿主创建一个**专用稀疏镜像文件**，并用 `losetup` 绑定到 loop 设备。
- 该 loop 设备只属于本容器，不承载宿主数据。
- 用户已理解 `CAP_SYS_ADMIN` 与 device-mapper 全局性风险。

## 操作步骤（由用户在宿主执行）

1. 创建专用镜像文件（大小按需，示例 20 GiB）：

   ```bash
   truncate -s 20G /srv/fnos-container/vol01.img
   ```

2. 绑定 loop 设备：

   ```bash
   losetup --find --show /srv/fnos-container/vol01.img
   # 输出例如 /dev/loop12
   ```

3. 在 fnOS-Container 配置中显式启用：

   ```json
   {
     "storage_mode": "loop",
     "loop_device": "/dev/loop12",
     "loop_allow_sys_admin": true
   }
   ```

4. 启动容器：

   ```bash
   ./fnos-container start --replace
   ```

5. 在 Web 界面中创建存储空间，选择该 loop 设备。fnOS 会格式化这个**专用镜像
   文件**；这是用户在第 5 步主动触发的操作，不是本工具的自动化行为。

## 容器参数

`fnos-container start` 只生成以下参数：

```text
--device /dev/loop12
--cap-add SYS_ADMIN
```

不会生成 `--privileged`，不会传递 `/dev/loop-control`，不会传递宿主磁盘。

## 风险

1. **device-mapper 是宿主全局资源**：fnOS 需要 LVM，容器内的
   `pvcreate`/`vgcreate`/`lvcreate` 会与宿主共享 dm。LVM 默认扫描 `/dev`，
   可能发现宿主 PV/VG；容器内创建的 `trim_*` 设备也会出现在宿主
   `/dev/mapper`。
2. `lvm.conf` 的 `devices/filter` 可以限制扫描范围，但需要确保 fnOS 使用
   隔离的 `LVM_SYSTEM_DIR`/配置，且不能消除 dm 全局性。
3. `CAP_SYS_ADMIN` 是高危能力，容器内 root 可以执行挂载等操作；只应在专用、
   一次性或明确接受风险的环境中启用。
4. fnOS 可能在创建存储空间时格式化该 loop 设备。必须确认 `loop_device` 指向
   专用镜像，而不是宿主磁盘。
5. SELinux Enforcing 下，容器内挂载 loop 设备可能仍被拒绝；需要额外的标签/
   策略评估，不能通过关闭 SELinux 解决。

## 回滚

```bash
./fnos-container stop
sudo losetup -d /dev/loop12
# 确认没有残留的 trim_* 设备后，再删除镜像文件
sudo dmsetup ls | grep '^trim_'
```

如果容器内创建了 LVM 设备，删除镜像文件前应先确认这些 dm 设备已不再被使用，
避免宿主出现悬空设备。

## 验证清单（尚未执行）

- [ ] rootful Podman 启动成功；
- [ ] fnOS 在 Web 中识别 loop 设备为可用磁盘；
- [ ] 创建存储空间后 `/vol01` 可读写；
- [ ] 文件管理器可浏览、上传、删除；
- [ ] 重启容器后卷仍可识别；
- [ ] 应用中心可安装一个 FPK；
- [ ] 宿主 `dmsetup ls`/`lvs` 未出现意外变更；
- [ ] SELinux 未产生新的 AVC。

在上述清单完成前，README 状态表中的相关能力保持“未验证/未完成”。
