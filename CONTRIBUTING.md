# 贡献指南

感谢你愿意改进 fnOS-Container。本项目是一个独立的社区实验，涉及容器运行时、
共享宿主内核和高风险 opt-in 能力；提交前请先阅读以下约束。

## 先读这些

- [README.md](README.md)：项目能力、限制与安全模型。
- [SECURITY.md](SECURITY.md)：漏洞报告方式。
- [docs/architecture.md](docs/architecture.md) 与
  [docs/dependency-analysis.md](docs/dependency-analysis.md)：当前兼容性边界。
- [docs/virtual-volume.md](docs/virtual-volume.md)：虚拟卷实验层的允许/禁止项。

## 绝对不要提交

- fnOS 的专有二进制、RootFS、系统镜像、OCI 镜像或从中提取的文件；
- 任何许可证、账户、密钥、token 或伪造的授权状态；
- 个人姓名、家庭/公司主机名、内网地址、代理端口、SSH 配置或其他环境信息；
- 通过 `--privileged`、宿主容器 socket、宿主块设备或关闭 SELinux 来“修复”问题
  的默认配置。

## 可以贡献什么

- 缺陷修复、文档修正、跨发行版兼容性报告；
- 不引入高风险默认值的新功能；
- 在一次性测试实例中完成、且有明确回滚步骤的存储/FUSE 实验记录；
- 单元测试与可复现的失败用例。

## 开发环境

项目 CLI 与兼容桥只使用 Python 标准库，支持 Python 3.9+。

```bash
git clone https://github.com/100pangci/fnOS-Container-Edition.git
cd fnOS-Container-Edition
python3 -m unittest discover -s tests -v
```

如已安装 pytest，也可以运行：

```bash
python3 -m pytest
```

测试不需要官方 ISO。不要在测试中读取、提交或缓存 fnOS 镜像。

## 代码风格

- 保持现有结构：CLI 与运行时封装在 `src/fnos_container/`，兼容桥在
  `src/fnos_bridge/`。
- 新增的公开函数/类请补充类型注解；Python 文件保持 UTF-8、LF 换行。
- 面向用户的 CLI 输出与文档使用中文；代码注释可以使用英文。
- 不做与当前改动无关的重构或格式化，便于审查。
- 新的兼容桥 Provider 必须遵守 `docs/bridge.md` 的安全约束：只读方法才能
  `immediate`，失败响应不得伪装成成功。

## 提交前检查清单

- [ ] `python3 -m unittest discover -s tests -v` 全部通过；
- [ ] 新增行为有对应测试，或说明为何无法单元测试；
- [ ] 没有提交 `__pycache__/`、`.work/`、`*.so`、镜像、日志或本地配置；
- [ ] 没有写入个人路径、邮箱、内网地址或代理端口；
- [ ] 涉及 `CAP_SYS_ADMIN`、`/dev/fuse`、块设备、分区、LVM 或 SELinux 的改动，
      在 PR 中写明威胁模型、验证范围与回滚方式；
- [ ] 提交信息说明“做了什么”和“为什么”，例如：
      `fix: 修复兼容桥在缺少 Origin 时的握手处理`。

## 许可证

提交即表示你同意以 [MPL-2.0](LICENSE) 许可你的贡献，并确认你有权提交这些内容。
请勿提交来自其他项目且许可证不兼容的代码。