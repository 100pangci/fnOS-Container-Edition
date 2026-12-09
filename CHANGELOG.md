# 更新日志

本项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 的结构，
版本号使用 [Semantic Versioning](https://semver.org/lang/zh-CN/)。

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