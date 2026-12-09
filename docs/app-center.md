# 应用中心（实验性验证结果）

fnOS 应用中心（`trim_app_center`）是 Go 服务，nginx 把 `/app-center` 代理到
`/var/run/com.trim.app.center.web.sock`。它复用 fnOS 登录体系：把登录返回的
token 作为 `fnos-token` Cookie 即可调用 REST API，没有额外的 token 交换或
授权旁路。本仓库的 `fnos_client.AppCenterClient` 封装了下面这些已验证调用。

## 已验证的完整流程（2026-12-09）

环境：fnOS 1.2.1000、Fedora 45 宿主、rootless Podman、SELinux Enforcing，
容器内 `/vol1` 为宿主目录 bind mount，未使用块设备、LVM、device-mapper、
`--privileged` 或 `CAP_SYS_ADMIN`。

1. `user.login` 取得登录 token；
2. `GET /app-center/v1/app/list` 加载官方商店列表（752 个条目）；
3. `POST /app-center/v1/download/task` 下载官方包到
   `/vol1/appcenter-downloads/<app>-<version>-tpk`；
4. `GET /app-center/v1/install/info?appName=...&version=...` 读取
   `wizardInfo.installType`（`trim.seek 1.3.2` 为 `root`）；
5. `POST /app-center/v1/install/task` 创建安装任务，轮询
   `POST /app-center/v1/install/status {"taskId": ...}`；
6. 状态 `5` 表示成功，应用立即启动（`app/installed` 中
   `status:"running"`，Seek 的进程和内置 PostgreSQL 均在运行）；
7. `POST /app-center/v1/start/start`、`POST /app-center/v1/stop/start`
   可停止/启动应用，`POST /app-center/v1/uninstall/start` 卸载；
8. 卸载后二进制被删除、进程停止，`@appdata` 数据目录保留（与 fnOS 行为一致）。

## 关键请求字段

早期只发送顶层 `volumeID` 会得到 `code 10208`（VolumeIDException）。实际的
`InstallStartRequest` 字段如下：

```json
{
  "appName": "trim.seek",
  "version": "1.3.2",
  "packageType": "cloud",
  "systemParameters": {
    "agreedToProtocol": true,
    "installVolumeID": 0,
    "dataVolumeId": 1,
    "immediateStart": true,
    "apiScope": {}
  },
  "customParameters": []
}
```

- `installVolumeID=0` 表示系统分区。`install_type=root` 的应用（如 Seek）由
  fnOS 前端固定选择系统分区，装入 `/usr/local/apps/@appcenter/<app>`；
- `dataVolumeId` 是**小写 `d`**；卷编号来自
  `com.trim.sysinfo.getAllVolsInfo` 返回的 `index`。容器内 bind 的 `/vol1`
  在 `sysinfo_service` 中已报告为 `index:1,state:0`，因此指定 `1` 即可；
- `customParameters` 必须是数组，`apiScope` 必须是对象；类型不符会让服务端
  JSON 绑定 panic 并返回 `code 10000`；
- 下载请求为
  `{"packageSourceType":"cloud","appName":...,"sourceID":...,"version":...,"volumeID":1}`，
  `sourceID` 来自应用列表，且必须是字符串。

`systemParameters.installVolumeID` 与 `dataVolumeId` 都缺失时，服务端日志会
打印 `volume id is invalid ... dataVolumeID=0`，最终任务状态 `3`、`code 10208`。

## 状态值

实测（`trim.seek 1.3.2`）：

| API | 值 | 含义 |
|---|---|---|
| `download/status.status` | 1 → 2 | 下载中 → 成功 |
| `install/status.status` | 1 → 2 → 5 | 安装中 → 收尾（progress 100）→ 成功 |
| `install/status.status` | 3 | 失败，同时返回错误码 |

失败时 `code` 常见值：`10208` 卷编号无效、`10100` 包不存在、`11011/11012/11013`
卷不可用、`10030` 参数错误、`10000` 服务端绑定/内部错误。

## 持久化与目录

- 系统分区应用（`install_type=root`）装在 `/usr/local/apps`；容器内这是可写层。
  配置项 `persist_apps`（默认 true）把它 bind 到 `data_dir/apps`，并在首次启动
  时从镜像拷贝骨架，`--replace` 或重建镜像后应用与数据仍在；
- 从旧版本升级且已在可写层安装过应用时，新增的 bind mount 会遮住旧内容。
  升级前先 `podman cp <容器>:/usr/local/apps/. <data_dir>/apps/`，或卸载后重装；
- 运行时数据位于 `/usr/local/apps/@appdata/<app>`；Seek 的 PostgreSQL 数据在
  `@appdata/trim.seek/pgsql_data`，随同一挂载持久化；
- `/vol1/@appmeta/<app>` 也由应用中心创建；卷安装型应用还会使用
  `/volN/@appdata|@appconf|@apphome|@apptemp|@appui`。

## 自动化调用

```python
import os
from fnos_client import FnOSClient, AppCenterClient

async with FnOSClient("http://127.0.0.1:5666") as c:
    token = (await c.login("user", os.environ["FNOS_PASSWORD"])).token

ac = AppCenterClient(token, "http://127.0.0.1:5666")
ac.remember_volume(1)                       # 可选：记住上次选择
task = ac.download("trim.seek", "1.3.2", "177", volume_id=1)
# 轮询 ac.download_status(task) 直到 status == 2
install_task = ac.install("trim.seek", "1.3.2",
                          install_volume_id=0, data_volume_id=1)["taskId"]
# 轮询 ac.install_status(install_task) 直到 status 为 5（成功）或 3（失败）
ac.stop_app("trim.seek")
ac.start_app("trim.seek")
ac.uninstall("trim.seek")
```

`AppCenterClient` 不会打印或持久化 token；调用方需自行保证 token 与凭据安全。

## 安全边界

- 只使用用户自己的 fnOS 登录、授权与许可证流程；没有绕过认证、授权或签名校验；
- 下载的官方包存放在用户自己的存储中，安装产物只在用户自己的容器/数据目录内；
  仓库不分发官方二进制或预构建镜像，验证后应删除下载缓存；
- 不修改宿主块设备、LVM、device-mapper、内核或 SELinux 策略，不启用
  `--privileged` 或默认 `CAP_SYS_ADMIN`；
- `persist_apps` 只是 `data_dir` 内的 bind mount，沿用其他数据卷的 `:Z` 标签。

## 未验证 / 限制

- 卷安装型应用（`install_type != root`，数据写入 `/volN/@app*`）尚未实测；
  bind 目录作为卷的完整注册仍是文件管理器目标的一部分；
- Web UI 点击安装流程尚未逐屏验证（其请求字段已从同版本前端代码确认）；
- 应用升级、依赖应用批量安装、许可证受限应用未验证；
- 应用内功能（Seek 的素材管理、相册缩略图等）超出本次验证范围。