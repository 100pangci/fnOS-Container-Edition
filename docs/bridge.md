# fnOS 兼容桥（实验性，默认关闭）

> **状态：阶段 A PoC 已验证；仍是一次性测试能力，不是生产存储方案。**
>
> 桥接层是“系统和存储元数据模拟”的统一入口，不是存储核心，也不是块设备驱动。
> 它只改写 fnOS 的 JSON-RPC 响应，不修改 fnOS 二进制，不接管宿主块设备。

## 1. 它解决什么问题

在共享宿主内核、无 `trimafs`、无本地块设备的容器中，fnOS 的若干 JSON-RPC
会失败或返回不完整数据：

- `appcgi.network.net.list` 返回成功但缺少 `data.net`，设置页读取
  `e.data.net.ifs` 时抛出 `TypeError`，导致“本机信息/设备信息”白屏；
- `appcgi.sysinfo.getNetInfo`、`getTrimDisk`、`getReservedPartition` 返回错误，
  `getTrimMachineFeature` 超时；
- `stor.listStor`、`stor.getUserStorage` 等存储接口没有可用的本地卷元数据。

兼容桥位于浏览器与 fnOS HTTP 端口之间，按方法名选择“立即合成”或“改写上游
响应”。它把 fnOS 前端需要的字段补齐，使页面能按正常路径渲染。

## 2. 架构

```
浏览器 ── HTTP/WebSocket ──> fnOS Bridge (127.0.0.1:5668)
                                   │
                                   ├─ HTTP 静态资源/上传：原样转发
                                   └─ WebSocket JSON-RPC：
                                        ├─ 解析 reqid / req（不参与签名）
                                        ├─ Provider 立即合成只读响应
                                        └─ 或改写 fnOS 的真实响应
                                   │
                                   └──> fnOS HTTP (127.0.0.1:5666)
```

实现位置：

- `src/fnos_bridge/protocol.py`：HTTP 头、WebSocket 帧、消息重组、RPC 解析；
- `src/fnos_bridge/proxy.py`：回环反向代理、WebSocket 双向泵；
- `src/fnos_bridge/providers.py`：可插拔 Provider 与内置 provider；
- `src/fnos_container/cli.py`：`bridge` 子命令。

设计约束：

- 只监听回环地址；upstream 也只允许回环；
- 不新增容器 capability，不使用 `--privileged`；
- 不打开 `/dev/*` 块设备，不执行 `mount`、LVM、device-mapper、`mkfs`；
- 不修改 SELinux 策略、不执行 `setenforce`、不使用 `label=disable`；
- 不伪造登录、许可证或授权状态；登录仍由 fnOS 完成；
- WebSocket 握手只接受来自桥自身 origin 的浏览器请求；其他 Origin 直接返回
  `403`，避免桥把跨站页面的 Origin 改写后形成 WebSocket 劫持；
- WebSocket 握手会移除 `Sec-WebSocket-Extensions`，避免压缩帧影响改写。

## 3. 内置 Provider

### network

立即回答：

- `appcgi.network.net.list` → `data.net.ifs`，至少包含一个有线接口；
- `appcgi.network.net.detect` → `data.ifs`。

这是修复设置页白屏的最小响应。接口默认名为 `eth0`，地址默认 `192.0.2.10`，
可用 CLI 参数覆盖。

### sysinfo

立即回答：

- `appcgi.sysinfo.getNetInfo`；
- `appcgi.sysinfo.getTrimDisk`；
- `appcgi.sysinfo.getTrimMachineFeature`；
- `appcgi.sysinfo.getReservedPartition`。

改写上游响应：

- `appcgi.sysinfo.getHardwareInfo`：补齐内存条数/频率/类型与系统盘字段，
  避免页面显示空值或 `Unknown`。

### storage（仅在 `--virtual-volume` 时启用）

立即回答：

- `stor.listStor`：按 fnOS 的 observable 习惯发送两条消息，第一条含初始列表，
  第二条含更新列表；
- `stor.state`、`stor.state2`：返回挂载状态；
- `stor.getStorGeneral`。

改写上游响应：

- `stor.getUserStorage`：补充 `stor` 数组；
- `stor.calcSpace`：补充 `storTotal`、`fssizeStor`、`frsizeStor`、`SSD` 等字段。

这两个改写只处理上游 `result = succ` 的响应；会话过期、权限不足等上游错误会
原样保留，桥不会把失败伪装成可用存储。

虚拟卷条目使用 `storId = N`、`mountpoint = /volN`，其中 `N` 由
`--volume-mount` 推导（默认 `/vol1`）。fnOS 的挂载判定是：

```js
Number.isInteger(storId) && storId > 0 && mountpoint === `/vol${storId}`
```

因此挂载点必须是 `/vol1`，不能写成 `/vol01`。

## 4. 运行

先确保测试容器内存在虚拟卷目录（把 `fnos` 换成实际容器名），例如：

```bash
podman exec fnos sh -lc \
  'mkdir -p /vol1 && printf "bridge read-only volume\n" > /vol1/README.txt'
```

启动兼容桥：

```bash
./fnos-container bridge \
  --upstream-port 5666 \
  --listen 127.0.0.1:5668 \
  --virtual-volume \
  --volume-name vol1 \
  --volume-mount /vol1 \
  --volume-size 8589934592
```

然后打开：

```
http://127.0.0.1:5668/
```

该地址是桥接后的前端；直接访问 5666 仍是未修改的 fnOS。

可选参数：

| 参数 | 默认值 | 说明 |
|---|---|---|
| `--listen` | `127.0.0.1:5668` | 只允许回环 |
| `--upstream-host` | `127.0.0.1` | 只允许回环 |
| `--upstream-port` | 配置中的 `http_port` | 指定后不要求配置文件存在 |
| `--virtual-volume` | 关闭 | 启用只读虚拟卷元数据 |
| `--volume-name` | `vol1` | 显示名称 |
| `--volume-mount` | `/vol1` | 必须是 `/volN`，`storId` 由此推导 |
| `--volume-size` | 8 GiB | 元数据容量 |
| `-v` / `--verbose` | 关闭 | 记录请求、失败方法与 provider 命中 |

## 5. 2026-12-08 阶段 A 验证结果

环境：Fedora Server、SELinux `Enforcing`、rootless Podman、共享宿主内核、
测试容器 `fnos-test`，未传入任何块设备。

已验证：

- 通过桥打开 `系统设置 → 设备信息`，页面完整渲染，不再白屏；
- 浏览器控制台无 `TypeError: Cannot read properties of undefined (reading 'net')`；
- “硬盘类型”显示为 `SSD`，内存与系统盘字段不再为空/`Unknown`；
- `存储空间管理` 出现 `存储空间 1`，标签为 `只读`、级别 `Basic`，容量 8 GB；
- 存储条目的挂载状态通过 `storId=1` 与 `mountpoint=/vol1` 校验；
- `/vol1/README.txt` 在容器内可读。

仍未验证/未打通：

- 文件管理器的根目录仍提示“无可用存储空间”。日志显示它进一步调用
  `file.lsDir`、`file.team.lsDir`、`file.ls`，这些请求由 fnOS 后端返回
  `errno 327681`，桥尚未模拟文件服务层；
- 应用中心安装、相册、影视、回收站、缩略图未验证；
- 重启后元数据不持久，桥不写 fnOS 数据库；
- “只读”是元数据与界面语义，桥不强制底层目录只读；需要真正只读时应对容器
  内目录使用只读 bind mount 或文件权限。

## 6. 扩展新 Provider

Provider 只需实现三个可选入口：

```python
class MyProvider(Provider):
    name = "my-area"

    def methods(self):
        return ("appcgi.example.read", "appcgi.example.write")

    def immediate_methods(self):
        # 仅只读方法允许立即合成并跳过上游
        return ("appcgi.example.read",)

    def immediate(self, method, request, state):
        if method == "appcgi.example.read":
            return [_data_response(request, method, {"ok": True})]
        return None

    def transform(self, method, request, response, state):
        # 改写真实响应；返回 None 表示保持不变
        return response
```

在 `default_providers(state)` 中注册即可。注意：

- `immediate` 会阻止请求到达 fnOS，只能用于无副作用的只读方法；
- 需要保留 fnOS 原有字段时，在 `transform` 中复制并补充，不要整包替换；
- 新 Provider 应继续遵守第 2 节的安全约束。

## 7. 回滚

1. 停止兼容桥进程；
2. 直接访问原端口 `5666`，桥不修改 fnOS 状态；
3. 删除测试容器内的 `/vol1`（仅限一次性测试实例）；
4. 确认宿主 SELinux 仍为 `Enforcing`，无新增 loop/dm/FUSE 挂载。

桥本身不持久化任何配置，也不在容器中安装服务。进程退出后所有模拟即消失。