# 标准化真实登录与 RPC 测试

fnOS 的 Web 登录不是普通 HTTP 表单：它通过 `/websocket?type=main` 完成
RSA + AES 信封登录，之后的每个业务请求还要用服务器下发的 `secret` 做
HMAC-SHA256 签名。手写一次性脚本容易在密钥编码、`si`、`reqid`、响应解密
等细节上出错，因此仓库把整条流程收敛为可复用的 `fnos_client` 包和
`fnos-client` 命令。

本工具只用于测试与自动化验证：

- 不修改 fnOS 二进制、数据库或授权状态；
- 不保存密码、`secret`、`longToken`；
- 只连接调用方显式指定的 URL（默认 `http://127.0.0.1:5666`）。

## 已确认的协议（fnOS 1.2.1000）

1. 建立 WebSocket：`/websocket?type=main`。
2. 无签名请求 `util.crypto.getRSAPub`，响应包含 PEM 公钥 `pub` 和连接级
   `si`；必要时再调用 `util.getSI`。
3. 客户端生成 32 字符随机 key（`0-9a-zA-Z`）、16 字节随机 IV：
   - `rsa` = base64(RSA PKCS#1 v1.5(公钥, key))；当前前端 `v` 字段为空；
   - `aes` = base64(AES-256-CBC(JSON 登录载荷, key=key 的 UTF-8 字节, iv))。
4. 登录载荷：`user`、`password`、`deviceName`、`deviceType`、`stay`、`did`、
   `si`、`reqid`、`req: "user.login"`。
5. 外层请求：`{"req":"encrypted","iv":...,"rsa":...,"aes":...}`。
6. 成功响应含 `token`、`longToken`、`uid`、`admin`、`machineId`，以及
   **AES 加密的 `secret`**。`secret` 的明文是原始 HMAC 密钥字节，不是文本；
   客户端以其 base64 形式保存。
7. 后续请求：`base64(HMAC-SHA256(JSON, base64_decode(secret))) + JSON`。
8. `reqid` 为 8 位十六进制秒 + 16 位 `backId` + 4 位计数器。服务器会在通知
   中下发自己的 `backId`，客户端自动采用。

`util.crypto.getRSAPub`、`util.getSI` 是不签名请求；`user.login`、
`user.tokenLogin`、`user.authToken`、两步验证相关请求按前端逻辑签名并带
`si`；存储/文件类普通请求只签名。

## 命令行

密码只从环境变量或文件读取，避免出现在进程参数和 shell 历史中。

```bash
# 只验证 RSA 公钥接口，不需要密码
PYTHONPATH=src python3 -m fnos_client --url http://127.0.0.1:5666 probe

# 真实登录，输出脱敏摘要
FNOS_PASSWORD='***' PYTHONPATH=src python3 -m fnos_client \
  --url http://127.0.0.1:5666 --user ywpc login

# 登录后调用任意已签名的 JSON-RPC
PYTHONPATH=src python3 -m fnos_client \
  --url http://127.0.0.1:5666 --user ywpc --password-file /run/secrets/fnos \
  rpc stor.listStor

# 带参数
PYTHONPATH=src python3 -m fnos_client ... rpc file.lsDir \
  --params '{"path":"/vol1"}'
```

安装为包后可直接使用 `fnos-client`：

```bash
pip install -e .
fnos-client --url http://127.0.0.1:5666 probe
```

全局参数（`--url`、`--user`、`--password-env`、`--password-file`、`--insecure`、
`--json` 等）必须写在子命令之前。默认密码环境变量为 `FNOS_PASSWORD`，
`--password-file -` 从标准输入读取首行。

退出码：

| 码 | 含义 |
|---|---|
| 0 | 成功 |
| 2 | 登录失败或连接/协议错误 |
| 3 | 账户需要两步验证（响应含 ticket） |

## Python API

```python
import asyncio
from fnos_client import FnOSClient, login_and_call

async def main():
    async with FnOSClient("http://127.0.0.1:5666") as client:
        login = await client.login("ywpc", "***")
        print(login.summary())          # 不包含 token/secret 原文
        reply = await client.request("stor.listStor")
        print(reply)

    result = await login_and_call(
        "http://127.0.0.1:5666", "ywpc", "***",
        ["stor.listStor", ("file.lsDir", {"path": "/vol1"})],
    )

asyncio.run(main())
```

模块位置：

- `src/fnos_client/crypto.py`：DER/SPKI 解析、RSA PKCS#1 v1.5 与
  OAEP-SHA-256、AES-256-CBC、HMAC 签名；
- `src/fnos_client/ws.py`：最小 WebSocket 客户端，帧实现复用
  `fnos_bridge.protocol`；
- `src/fnos_client/client.py`：登录、`reqid`/`backId`、签名请求、
  响应 `aes` 字段解密；
- `src/fnos_client/appcenter.py`：应用中心 REST 客户端
  （`AppCenterClient`）；
- `src/fnos_client/cli.py`：`probe` / `login` / `rpc`。

全部只依赖 Python 标准库，可在最小 CI 镜像和容器内运行。

## 自动化测试

离线测试（默认运行，不需要 fnOS）：

```bash
python3 -m unittest discover -s tests -v
```

包含 AES 标准向量、RSA 往返、DER 解析、HMAC 构造，以及一个实现服务端
半边的模拟 WebSocket 服务器（公钥下发、信封解密、`secret` 加密、
签名校验），覆盖登录成功、错误密码和 `probe`。

真实环境测试（默认跳过）：

```bash
FNOS_URL=http://127.0.0.1:5666 FNOS_USER=ywpc FNOS_PASSWORD='***' \
  python3 -m unittest tests.test_live_login -v
```

如果使用 pytest，可把同样的环境变量传给 `pytest tests/test_live_login.py`。

## 飞牛账号与 FN Connect

本地管理员用于进入桌面，飞牛云端账号用于绑定设备和使用 FN Connect。两者的[用途不同](https://help.fnnas.com/articles/v1/contact/account-diff)。

1. 在运行容器的电脑上打开 `http://localhost:5666/`，端口以 `status` 显示的为准。HTTP 入口默认经过兼容桥，HTTPS 直连 nginx。
   若从另一台机器访问，`localhost` 指向浏览器所在的机器，请使用已配置的可信访问地址。
2. 登录本地管理员，打开 **系统设置 → 登录**，允许弹窗。只在官方 HTTPS 账号页面输入云端凭据，保留原桌面窗口。
3. 绑定成功后再进入 **系统设置 → 远程访问 → FN Connect**。开启远程访问会改变设备的可访问范围，测试实例用完后请关闭远程访问并解除绑定。

在 fnOS 1.2.1202 和 Chromium 上，从 `127.0.0.1` 打开桌面时，官方登录页的 301 跳转把 `nasURL` 的主机名改成了
`localhost`。弹窗使用 `postMessage` 回传，浏览器要求协议、主机名和端口全部匹配。在这两个地址上做对照，
只有从 `localhost` 打开的桌面收到了测试消息。2026-12-22 使用该入口手动复测，飞牛账号登录成功。
切换入口需要重新登录本地账号，无需改端口、重建容器或清除数据。

下面的可选测试使用独立的 Chromium 会话和未绑定的本地管理员。安装 Python `playwright` 和 Chromium，
按上文设置本地 `FNOS_USER`、`FNOS_PASSWORD`。测试会打开官方登录页并用无凭据的测试消息验证回传，
不提交云端账号、不绑定设备、不启用 FN Connect。FN ID 注册和外网访问需要单独验证。

```bash
FNOS_URL=http://localhost:5666 FNOS_LIVE_CLOUD_LOGIN=1 \
  python3 -m unittest discover -s tests -p test_live_cloud_login.py -v
```

## 验证记录

2026-12-09，Fedora 45 + rootless Podman + SELinux Enforcing，
容器 `fnos-test`（fnOS 1.2.1000）：

- `probe`：真实服务器返回 RSA 公钥与 `si`；
- 错误密码：服务器成功解密信封后返回业务错误，说明 RSA/AES/`si` 封装正确；
- 正确密码：`user.login` 成功，返回 `token`、`longToken`、AES 加密
  `secret`；
- `user.info`：HMAC 签名被接受，返回 uid 1000、管理员组等信息；
- 账户密码哈希在测试后已恢复原值，临时密码文件已删除。

## 应用中心

登录取得 token 后，`fnos_client.AppCenterClient` 可调用应用中心 REST：
列表、下载、安装、状态轮询、启动/停止与卸载。请求字段、状态码与验证结果
见 [app-center.md](app-center.md)。

只读的真实环境检查（不下载、不安装）：

```bash
FNOS_LIVE_APPCENTER=1 FNOS_URL=http://127.0.0.1:5666 \
  FNOS_USER=ywpc FNOS_PASSWORD='***' \
  python3 -m unittest tests.test_live_appcenter -v
```

## 安全注意事项

- 不要把密码写入仓库、命令行参数、CI 日志或 Issue；使用环境变量或
  临时文件（权限 0600），测试后删除。
- 默认只连接 `127.0.0.1`；如需连接远端，请自行确认网络与证书风险，
  自签名证书使用 `--insecure` 会关闭校验。
- 本工具不保存会话材料；每次调用都会重新登录。
- 该项目永远不会为了“让测试通过”而伪造登录、授权或文件操作结果。

## 可写目录卷验收

在独立的测试配置中使用不同的 `container_name`、端口、`data_dir` 和空卷目录。
以下字段合并到 `init` 生成的 JSON，替换宿主路径后再启动。

```json
{
  "web_local_only": true,
  "volume_semantics": true,
  "volumes": [
    {"mount": "/vol1", "host_path": "/srv/fnos-test/vol1", "read_only": false, "relabel": "private"}
  ]
}
```

1. 创建账号后按[部署说明](acceptance.md)确认自动同步，未启用时运行 `prepare-volume`。使用 `./fnos-container doctor --config <配置路径>` 核对实际挂载模式、容器目录访问、
   四个文件服务的进程映射和上传套接字。SELinux 开启时，检查私有卷根目录的类型和
   MCS 类别，以及共享卷根目录的类型和 s0。手动管理的标签不参与比较。
   根目录通过后仍需检查子目录 ACL 和实际应用身份。
2. 在应用中心安装音乐后，运行以下测试。它在卷根创建独立临时目录，
   检查 UID 1000 的文件对应用 UID 授权前、授权后、撤销后的读写打开结果，
   并检查另一个 UID 不能访问。测试退出时清理该目录。
   这是内核 ACL 测试，应用界面授权和播放另行验收。

```bash
FNOS_CONTAINER=fnos-test FNOS_LIVE_ACL_ACCOUNT=trim.music \
  python3 -m unittest discover -s tests -p test_live_volume_acl.py -v
```

3. 如上传服务失败，先查 `uploadsrv.log` 与对应时段的 AVC。区分
   `container_file_t` 目录类别冲突、`io_uring_t:anon_inode` 拒绝和 seccomp 错误。
   [标签排查](bridge.md#43-selinuxmcs-标签冲突常见问题)列出了私有卷的检查步骤。
   不要将测试容器以 `:Z` 挂到正在使用的目录上。
