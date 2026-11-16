# 远程挂载（FUSE）配置

fnOS 的“文件管理 → 远程挂载”使用 rclone + FUSE 访问 SMB、WebDAV、FTP、
SFTP、NFS 等远程存储。容器默认没有 `/dev/fuse` 和挂载能力，因此该功能默认
不可用。`fuse_remote_mount` 是一个显式 opt-in 开关。

## 已验证范围

在 Fedora Server + rootless Podman + SELinux Enforcing 环境中，使用一次性实例
完成以下验证：

- 容器参数：`--device /dev/fuse --cap-add SYS_ADMIN`；
- 在 fnOS UI 中创建 WebDAV 远程挂载 `compat-remote`；
- 挂载点 `/vol02/1000-1-376d3ec4` 的文件系统类型为 `fuse.rclone`，选项包含
  `allow_other`；
- 从挂载点读取远程文件、写入新文件均成功，源 WebDAV 目录同步出现写入结果；
- 文件管理 UI 的“远程挂载”列表显示该挂载。

未逐一验证 SMB、FTP、SFTP、NFS 远程挂载，也未验证应用中心是否接受远程挂载
作为应用安装卷。远程挂载**不是**本地存储卷，不能替代 `/volNN` 本地卷。

## 前置条件

- 宿主内核启用 FUSE，且存在 `/dev/fuse`；
- 运行容器的用户能读写 `/dev/fuse`；
- Podman/Docker 可用；
- 远程存储服务可从容器网络访问。

本工具不会加载内核模块、创建 `/dev/fuse`、修改宿主权限或自动挂载任何远程存储。

## 配置

编辑 `~/.config/fnos-container/config.json`：

```json
{
  "fuse_remote_mount": true
}
```

如果容器已存在，需要重建才能应用新的设备/能力参数：

```bash
./fnos-container stop
./fnos-container start --replace
```

`start` 会在启动前检查 `/dev/fuse` 是否存在且当前用户可读写；不满足时直接失败，
不会尝试修改宿主。

`doctor` 在启用该选项时会增加一行 `fuse remote mount` 检查。

## 在 fnOS 中创建远程挂载

1. 登录 fnOS Web 桌面；
2. 打开“文件管理”；
3. 左侧选择“远程挂载”；
4. 点击“挂载远程文件夹”，选择协议（SMB/WebDAV/FTP/SFTP/NFS）；
5. 填写地址、端口、账号、密码和可选路径；
6. 确认后等待挂载完成。

CLI 只负责把 `/dev/fuse` 和 `CAP_SYS_ADMIN` 交给容器，不参与远程地址、凭据或
挂载策略的配置；这些信息由 fnOS 保存在容器数据目录中。

## 安全说明

- `CAP_SYS_ADMIN` 是高危能力，默认不授予；启用后容器内 root 可以进行挂载和
  命名空间操作。
- 远程挂载是用户态 FUSE，不直接操作宿主块设备；但容器仍与宿主共享内核，
  不能把该模式视为强隔离。
- 不要把宿主 `/dev`、块设备或容器管理 socket 一并传入容器。
- 不需要远程挂载时，保持 `fuse_remote_mount: false`。
- SELinux Enforcing 下本次实验未关闭 SELinux；如果宿主策略拒绝 `/dev/fuse`
  访问，应根据审计日志编写最小策略，而不是全局禁用 SELinux。

## 故障排查

- `Operation not permitted`：确认同时传入了 `/dev/fuse` 和 `CAP_SYS_ADMIN`；
- `No such file or directory: /dev/fuse`：宿主未启用 FUSE 或设备节点不存在；
- 挂载成功但 UI 不显示：检查 `cloud_storage_dav` 服务与 fnOS 日志；
- 远程写入失败：先确认容器网络能访问目标服务，再检查远程账号权限。

本次验证使用的临时实例和 WebDAV 测试源仅存在于本地测试环境，未写入仓库。
