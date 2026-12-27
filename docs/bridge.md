# fnOS 兼容桥（实验性；虚拟卷模拟默认启用）

> **状态：阶段 A PoC 已验证；虚拟卷元数据模拟默认启用并由 `start` 托管，
> 但仍不是生产存储方案。**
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

兼容桥位于浏览器与 fnOS HTTP 端口之间，按方法名选择“延迟合成”或“改写上游
响应”。它把 fnOS 前端需要的字段补齐，使页面能按正常路径渲染。

延迟合成是安全边界的一部分：桥不会因为方法名匹配就直接返回模拟数据，而是
先把同一个请求转发给 fnOS。只有上游接受该请求（签名有效、会话有效、主体有
权限）后，桥才释放合成的只读数据；上游的认证失败或未知失败会原样返回给
浏览器。因此错误 HMAC、过期 token 或权限不足的请求只能得到 fnOS 的真实
失败，不会得到任何伪造响应。

## 2. 架构

```
浏览器 ── HTTP/WebSocket ──> fnOS Bridge (容器内 0.0.0.0:5668)
                                   │        宿主机 -p http_port:5668
                                   ├─ HTTP 静态资源/上传：原样转发
                                   └─ WebSocket JSON-RPC：
                                        ├─ 解析 reqid / req（不参与签名）
                                        ├─ 转发请求并等待上游认证判定
                                        ├─ 上游接受后释放 Provider 的只读合成数据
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
- 合成数据只对“上游刚刚接受过同一请求”的连接释放，且只包含只读元数据；
- 按每个 WebSocket 连接维护认证/身份状态，不跨连接共享；
- WebSocket 握手只接受来自桥自身 endpoint，或与请求 `Host` 头同源的浏览器
  请求（经宿主发布端口访问时）；其他 Origin 直接返回 `403`，避免跨站
  WebSocket 劫持；
- WebSocket 握手会移除 `Sec-WebSocket-Extensions`，避免压缩帧影响改写。

### 2.1 认证与授权状态

每个连接有独立的 `ConnectionAuth`：

- `authenticated`：只有 fnOS 明确返回成功的登录响应才置位；
- `uid` / `admin`：从登录响应和后续 `user.info`/`user.isAdmin` 的可见字段
  学习，作为 `stor.getUserStorage` 的授权主体。fnOS 会把主体放在顶层
  `userInfo`、`data.userInfo` 或 `data` 中，桥对这几个包装做有界扫描；
- `login_pending`：观察到加密登录请求后置位；收到**加密登录响应**后才判定
  成功或失败。

加密登录请求没有外层 `reqid`，其内层请求被加密。桥把“reqid 未知且带有
`aes`/token/登录方法名”的成功响应当作登录 verdict；已知 reqid 的并发成功
响应永远不会被误判为登录。登录失败、上游认证错误（errno `4224`/`65534`）
和 `user.logout` 都会立即清空认证与身份状态。桥没有“最近 600 秒登录过就
继续信任”的时间窗口。

`stor.getUserStorage` 只返回当前主体有权限的卷：

- `admin`：返回全部配置卷；
- 普通用户：只返回 `/volN/<uid>` 存在且目录 `st_uid == uid` 的卷；
- 主体未知：不合成，原样返回上游响应。

管理视图方法（`stor.listStor`、`stor.state`、`stor.state2`、`stor.general`、
`stor.getStorGeneral`）只对管理员合成；普通用户请求会继续走上游，由 fnOS
自身执行授权。

## 3. 内置 Provider

### network

延迟合成（上游接受后回答）：

- `appcgi.network.net.list` → `data.net.ifs`，至少包含一个有线接口；
- `appcgi.network.net.detect` → `data.ifs`。

这是修复设置页白屏的最小响应。接口默认名为 `eth0`，地址默认 `192.0.2.10`，
可用 CLI 参数覆盖。

### sysinfo

延迟合成。以下方法在容器内通常因缺少 trim/保留分区硬件而失败，因此上游
返回非认证失败时也会释放合成数据（见 `SYNTHESIZE_ON_FAILURE`）：

- `appcgi.sysinfo.getNetInfo`；
- `appcgi.sysinfo.getTrimDisk`；
- `appcgi.sysinfo.getTrimMachineFeature`；
- `appcgi.sysinfo.getReservedPartition`。

改写上游响应：

- `appcgi.sysinfo.getHardwareInfo`：补齐内存条数/频率/类型与系统盘字段，
  避免页面显示空值或 `Unknown`。

### storage（默认启用；`--no-virtual-volume` 关闭）

延迟合成（仅上游 `result = succ` 后回答；非认证失败原样转发）：

- `stor.listStor`：按 fnOS 的 observable 习惯发送两条消息，第一条含初始列表，
  第二条含更新列表；
- `stor.state`、`stor.state2`：返回挂载状态；
- `stor.general`：桌面状态栏与存储概览使用；真实后端对 bind 目录返回
  `{"removed": 1}`，这里返回 `removed: 0` 且 `mountpoint = /volN`，
  前端因此判定为正常；
- `stor.getStorGeneral`（兼容别名）。

改写上游响应：

- `stor.getUserStorage`：补充 `stor` 数组；
- `stor.calcSpace`：补充 `storTotal`、`fssizeStor`、`frsizeStor`、`SSD` 等字段。
  容器内没有 fnOS 系统盘，原生后端返回的 `fssizeSys`/`frsizeSys` 为 0；
  桥用根文件系统的真实 `statvfs` 填充这两个值，避免应用中心把安装位置显示为
  `0 B`。数据卷容量始终来自各卷的 `statvfs`，不会使用固定常量。

这两个改写只处理上游 `result = succ` 的响应；会话过期、权限不足等上游错误会
原样保留，桥不会把失败伪装成可用存储。

虚拟卷条目使用 `storId = N`、`mountpoint = /volN`，其中 `N` 由
`--volume-mount` 推导（默认 `/vol1`）。fnOS 的挂载判定是：

```js
Number.isInteger(storId) && storId > 0 && mountpoint === `/vol${storId}`
```

因此挂载点必须是 `/vol1`，不能写成 `/vol01`。

## 4. 运行

### 4.1 托管模式（默认）

配置中的 `storage_simulation` 默认为 `true`。`start` 会：

1. 把宿主 `http_port`（默认 5666）发布到容器的 `simulation_port`
   （默认 5668），而不是 nginx 的 5666；
2. 将 `fnos_bridge` 复制到容器内 `/usr/local/lib/fnos-container`；
3. 写入并启用 `fnos-storage-simulation.service`，以
   `--listen 0.0.0.0:5668 --upstream-host 127.0.0.1 --upstream-port 5666`
   运行，并只保留 `--allow-non-loopback` 这一个放宽项；
4. 轮询 systemd，确认服务 `active` 后才返回成功。

因此直接打开 `http://localhost:5666/` 就是桥接后的前端。`status` 会显示
服务的 active 状态与实际发布的容器端口；若端口仍直连 nginx，会明确警告
“模拟未生效，请 `start --replace`”。HTTPS 5667 不经过桥。

相关配置：

| 字段 | 默认值 | 说明 |
|---|---|---|
| `storage_simulation` | `true` | 关闭后 HTTP 直接发布到 nginx 5666，存储页恢复“已移除”、系统设置恢复“网络异常” |
| `simulation_port` | `5668` | 容器内桥监听端口，不能是 5666/5667 |
| `simulation_volume_mount` | `/vol1` | 必须是 `/volN`，`storId` 由此推导 |

切换 `storage_simulation` 或修改端口后必须 `start --replace`；`restart`
在发现现有端口映射与期望不一致时会拒绝执行并给出提示。

### 4.2 手动模式（调试）

手动桥在当前进程前台运行，不安装 systemd 服务。它从**运行桥的进程所在环境**读取挂载信息。如果在宿主启动，容器里的 `/vol1` 不会自动出现在该进程的挂载空间。只调试系统状态时可用 `--no-virtual-volume`。要核对实际目录卷，优先使用容器内托管桥。

以下示例假设宿主 5666 直接转发到容器 nginx，5668 尚未占用。请先用 `status --json` 确认上游端口，避免把手动桥叠加到托管桥上。

```bash
./fnos-container bridge \
  --upstream-port 5666 \
  --listen 127.0.0.1:5668 \
  --volume-name vol1 \
  --volume-mount /vol1 \
  --volume-read-only
```

然后打开 `http://localhost:5668/`。如果桥进程无法读取 `/vol1` 的文件系统统计，卷会显示为 `notReady`，容量为零。

手动模式参数：

| 参数 | 默认值 | 说明 |
|---|---|---|
| `--listen` | `127.0.0.1:5668` | 只允许回环 |
| `--upstream-host` | `127.0.0.1` | 只允许回环 |
| `--upstream-port` | 配置中的 `http_port` | 指定后不要求配置文件存在 |
| `--virtual-volume` / `--no-virtual-volume` | 启用 | 只读虚拟卷元数据；`--no-virtual-volume` 只保留系统状态 provider |
| `--volume-name` | `vol1` | 显示名称 |
| `--volume-mount` | `/vol1` | 必须是 `/volN`，`storId` 由此推导 |
| `--volume-size` | `0` | 旧版兼容参数。数据卷容量读取自 `statvfs`，传入数字不会设置容量或配额 |
| `--volume-read-only` | 关闭 | 单卷模式下把元数据标为只读。真实只读挂载仍报告只读，写入权限由挂载和文件系统控制 |
| `--volumes-file` | 未指定 | 从 JSON 数组读取目录卷描述，非空列表取代单卷参数。空数组关闭虚拟卷元数据 |
| `-v` / `--verbose` | 关闭 | 记录请求、失败方法与 provider 命中 |

### 4.3 SELinux/MCS 标签冲突（常见问题）

现象：GNOME 的“SELinux 警报浏览器”报告 `io-queue`、`filemanager` 等进程
`denied { read/search }` 于数据目录，系统设置或存储页面加载异常。AVC 中
`scontext` 与 `tcontext` 的 MCS 类别不同，例如：

```
scontext=...container_init_t:s0:c375,c534
tcontext=...container_file_t:s0:c359,c462
```

原因：同一个宿主目录被另一个容器以 `:Z` 绑定挂载过一次。`:Z` 会把目录
重新标记为那个容器的 MCS 类别；临时容器删除后标签不会自动恢复，原容器随后
访问就被拒绝。

处理：

1. 停止占用该目录的其他容器；
2. 重启托管容器（`podman restart <name>` 或
   `./fnos-container restart`），`:Z` 会递归恢复为当前容器的 MCS 类别；
3. 用 `stat -c '%C %n' <数据目录>` 确认标签与
   `podman inspect <name> --format '{{.ProcessLabel}}'` 一致。

不要用 `setenforce 0`、`label=disable` 或修改宿主策略来绕过；多容器测试应
为每个容器使用独立的数据目录。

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
- 应用中心 Web UI 安装流程、卷安装型应用、相册、影视、缩略图未验证
  （应用中心 REST 安装流程已在 [app-center.md](app-center.md) 单独验证）；
- 重启后元数据不持久，桥不写 fnOS 数据库；
- “只读”是元数据与界面语义，桥不强制底层目录只读；需要真正只读时应对容器
  内目录使用只读 bind mount 或文件权限。

### 5.1 2026-12-09 托管默认模式验证

在 `fnos-voltest` 上安装 `fnos-storage-simulation.service` 后，用
`podman commit` 生成临时镜像并以 `-p 127.0.0.1:15666:5668` 启动：

- 宿主 `curl http://127.0.0.1:15666/` 返回 `200`；
- 经 `http://127.0.0.1:15666` 登录成功，WebSocket 握手未因 Origin 检查被拒；
- `stor.getUserStorage` 返回 `vol1`，条目**不含 `state` 字段**（前端
  `validData` 以此判定为可用，不再显示“已移除”）；
- `appcgi.network.net.list` 返回 `data.net.ifs`（修复系统设置“网络异常”）；
- 临时容器、镜像和测试副本已删除；`fnos-voltest` 当时未受影响，后续为修正
  端口映射又重建了该测试容器，见 5.2。

### 5.2 2026-12-09 前端页面验证

发现旧测试容器的宿主端口仍是 `5666:5666`，桥虽然在容器内 `active`，浏览器
却直连 nginx，因此此前看到的“已移除”和设置页 `TypeError` 都未经过桥。
将容器层提交后以 `-p 5666:5668` 重建（保留原有数据库与账户状态），并用
无头 Chromium 实测：

- `系统设置` 完整渲染设备信息、用户、存储、网络等菜单，不再显示
  “网络异常，请检查后重试”；
- 控制台不再出现 `TypeError: Cannot read properties of undefined
  (reading 'net')`；
- 桌面状态栏存储卡片显示 `存储空间1  0 B / 8 GB`，不再显示“已移除”；
- `stor.general` 的真实 `removed: 1` 条目被替换为 `removed: 0`。

### 5.3 2026-12-10 认证与合成边界验证

- 离线测试 `python3 -m unittest discover -s tests`：**136 tests OK
  (skipped=5)**；跳过的 5 项是 `FNOS_URL`/`FNOS_USER`/`FNOS_PASSWORD`
  驱动的真实登录/上传测试。
- 新增 `PumpTests` 与 `DeferredSynthesisTests`，用脚本化上游验证：
  - 上游 `succ` 后才释放合成回复；
  - 错误签名/过期会话（errno `4224`/`65534`）只转发真实失败，绝不合成，
    即使是 trim 等“容器内预期失败”的方法；
  - 无 `result` 的 observable 帧不会触发合成，必须等待携带 verdict 的帧；
  - 客户端泵只转发请求并登记延迟合成，不再立即写回响应。
- 在 `fnos-vsys` 重新部署桥与两个 shim 后：
  - `fnos-storage-simulation.service` 为 `active`，宿主
    `http://127.0.0.1:15668/` 返回 `200`；
  - 容器内 `proxy.py` 包含 `synthetic_release_verdict`，服务重启后加载新代码。
- `fnos-voltest` 与 `fnos-vsys` 的桥都改为读取 `volumes.json` 后，直接用容器内
  Provider 验证：
  - `listStor`/`getUserStorage`：`fssize=745236279296`（约 694 GiB）、
    `readOnly=0`、`tagStatus=mounted`；
  - `calcSpace`：`fssizeSys=frsizeStor=745236279296`，不再是 0；
  - `userInfo` 包装的身份学习得到 `uid=1000, admin=True`。
- `fnos-voltest`（宿主 5666 入口）已从旧的 `--volume-size 8589934592` 改为
  `--volumes-file .../volumes.json` 并重启，桥返回 200。

**未验证（BLOCKED）**：没有 fnOS 真实账户凭据，无法完成浏览器登录后的
文件管理器/应用中心端到端验证；真实上游的登录响应字段仍需在人工授权环境
中确认。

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

    def immediate(self, method, request, state, context=None):
        # context: {"uid": int|None, "admin": bool|None, "authenticated": bool}
        if method == "appcgi.example.read":
            return [_data_response(request, method, {"ok": True})]
        return None

    def transform(self, method, request, response, state, context=None):
        # 改写真实响应；返回 None 表示保持不变
        return response
```

在 `default_providers(state)` 中注册即可。注意：

- `immediate` 返回的回复不会立即发出：桥先转发请求，只有上游成功（或
  provider 声明的“容器内预期失败”）后才释放；provider 不能绕过这一步；
- 不要为未知主体合成数据。`context` 中的 `uid`/`admin` 可能为 `None`，此时
  应返回 `None`，让请求走上游，由 fnOS 执行授权；
- 需要保留 fnOS 原有字段时，在 `transform` 中复制并补充，不要整包替换；
- 上游 `result = fail` 的响应必须先原样保留，再决定是否补充字段；
- 新 Provider 应继续遵守第 2 节的安全约束。

## 7. 回滚

托管模式：

1. 将配置改为 `"storage_simulation": false`；
2. 运行 `./fnos-container start --replace` 重建容器，HTTP 端口重新直接发布到
   nginx 5666；
3. 如需彻底移除，可删除容器内的
   `/etc/systemd/system/fnos-storage-simulation.service` 与
   `/usr/local/lib/fnos-container`（重建容器也会清除）。

手动模式：停止 `bridge` 进程，直接访问原端口 `5666` 即可。

两种模式都可以继续：

1. 删除测试容器内的 `/vol1`（仅限一次性测试实例）；
2. 确认宿主 SELinux 仍为 `Enforcing`，无新增 loop/dm/FUSE 挂载。

桥不修改 fnOS 数据库，也不持久化任何模拟配置；进程或服务停止后所有模拟即
消失。托管模式安装的是容器内普通 systemd 服务，不涉及宿主 systemd。
