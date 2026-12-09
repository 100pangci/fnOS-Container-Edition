# 安全策略

## 支持范围

本项目目前是 `0.1.x` 阶段的实验性工具，仅维护 `main` 分支。旧版本不会获得
单独的安全修复。

## 报告漏洞

**不要通过公开 Issue、Discussion 或 PR 报告安全漏洞。**

请使用 GitHub 的私密漏洞报告：

<https://github.com/100pangci/fnOS-Container-Edition/security/advisories/new>

报告时请尽量包含：

- 受影响的版本或 commit；
- 宿主发行版、内核、Podman/Docker 版本、SELinux 状态；
- 使用的配置（`storage_mode`、`fuse_remote_mount`、`media_mounts` 等）；
- 复现步骤、预期结果与实际结果；
- 相关日志、命令输出或最小复现仓库。请先删除账户名、内网地址、代理配置、
  证书和密钥。

## 范围

本项目自身的代码和默认配置包括：

- ISO/Rock Ridge 解析与 RootFS 重打包逻辑；
- Podman/Docker 参数构造、配置校验与数据卷处理；
- 默认关闭的兼容桥（HTTP/WebSocket 代理、JSON-RPC 改写、Provider）；
- 诊断探针 `src/compat/storage_compat.c`（不进入默认构建）。

以下**不属于**本项目处理范围：

- fnOS 本体、其专有二进制、服务或 Web 界面的漏洞——请报告给 fnOS 厂商；
- 宿主内核、Podman/Docker、SELinux 或第三方存储服务的漏洞；
- 用户自行启用的高风险能力（`CAP_SYS_ADMIN`、`/dev/fuse`、rootful loop、
  `--privileged` 等）所固有的风险；
- 用户自行修改配置、关闭 SELinux 或传入宿主块设备导致的后果。

## 高风险能力说明

- 默认部署不使用 `--privileged`，不暴露宿主容器 socket，不传入宿主块设备。
- `fuse_remote_mount=true` 会授予 `CAP_SYS_ADMIN` 并传入 `/dev/fuse`。
- `storage_mode=loop` 需要 rootful Podman 并授予 `CAP_SYS_ADMIN`；CLI 只接受
  `/dev/loopN`，不会创建、格式化或管理 LVM，但这不等于完整隔离。
- 兼容桥只监听回环地址，只改写 JSON-RPC 元数据，不打开块设备、不修改 SELinux。
- 虚拟卷元数据模拟是默认关闭的一次性实验能力，不是生产存储承诺。

## 处理流程

维护者会尽快确认报告、评估影响并在修复后协调披露。请在修复发布前避免公开
细节。本项目不提供漏洞赏金。