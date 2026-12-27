# 可写目录卷部署与验收

## 新建本机测试实例

下例使用用户自行取得的 ISO。新建配置时，`--local-volume` 要求传入不存在或为空的独立目录，
同时开启 `volume_semantics` 和 `storage_simulation`，将两个 Web 端口限制到 127.0.0.1。
配置旁的 `config-data` 用于持久化，卷目录和数据目录启动时由 Podman 递归标记为
私有标签（`:Z`）。不要复用其他容器的目录。已有实例请在原配置中显式指定卷，
参见[测试说明](testing.md#可写目录卷验收)。

```bash
cfg="$HOME/.config/fnos-test/config.json"
./fnos-container build /path/to/fnos.iso --tag localhost/fnos-rootfs:1.2.1202
./fnos-container init --config "$cfg" --image localhost/fnos-rootfs:1.2.1202 \
  --local-volume "$HOME/.local/share/fnos-test-vol1"
./fnos-container start --config "$cfg" --wait 120
```

打开 http://localhost:5666/ 创建管理员。[登录飞牛账号](testing.md#飞牛账号与-fn-connect)时也请使用这个入口。新配置的 `auto_volume_access` 已开启。
容器内的 `fnos-volume-access.service` 每 5 秒检查可写卷、用户和应用授权，
补齐缺失的卷登记和用户私有目录（0700）。网页新建用户后检查其能否登录并上传。
本次验证的 XFS 挂载为 `noquota`，请选不限额，兼容层不模拟有限容量配额。

`umask 077` 下，CLI 为自动管理的新建可写卷根目录保留穿越权限（`0711`）。
用户可以访问自己的私有目录，不能靠穿越权限列出卷根。已有目录的模式保持不变。

## 核对启动结果

继续使用上面的 `cfg`。省略 `--config` 会改为读取默认实例。

```bash
./fnos-container status --config "$cfg" --json
./fnos-container doctor --config "$cfg" --json
./fnos-container logs --config "$cfg" --tail 100
```

`status --json` 输出状态后即返回 0。验收时查看 `container.status`、`web`、`volumes.error` 和 `volumes.mismatches`。其中 `storage_simulation.effective` 只表示发布端口与预期端口一致，启用存储桥时还要核对 `volumes_consistent` 和服务状态。`doctor --json` 返回检查项数组，全部通过时退出码为 0，有未通过项时为 1，可按各项的 `check`、`ok` 和 `detail` 排查。

## 直接读取已有文件

保留上面的可写 `/vol1`。把已有目录作为第二个只读卷，在配置的 `volumes` 数组中追加以下对象，
将 `host_path` 换成实际绝对路径。`init --local-volume` 仍仅用于独立空目录。

```json
{
  "host_path": "/srv/fnos-test/existing",
  "mount": "/vol2",
  "read_only": true,
  "relabel": "none"
}
```

1. 选择允许整个实例读取的专用目录。容器中的访问账号需要目录的读取和穿越权限、文件的读取权限。
   验收用目录 `0755`、文件 `0644`，宿主机外层测试目录 `0700`。不要递归放宽现有私有数据的权限。
2. `none` 保留 SELinux 标签。启用 SELinux 时，请先确认标签允许读取。本次在可丢弃的专用目录上
   显式使用 `private`（`:Z`）。**只读挂载也会在启动前递归重标记**，不要对主目录、共享目录或其他服务的数据使用 `:Z`。
3. 新实例执行 `start`。运行中的实例先按[恢复说明](recovery.md)用原配置备份，再修改配置并运行
   `./fnos-container start --config "$cfg" --replace --wait 120`。`restart` 不能增加挂载。
4. 在 HTTP 入口以管理员登录，打开 **文件管理 → 管理员视角 → 设备全部文件 → 存储空间2**。
   直接浏览原目录和下载文件，无需上传、导入或新建 `1000` 子目录。宿主机新增文件后刷新目录即可。
   该入口的验证范围是管理员视角。普通账号的“我的文件”和应用授权仍使用各自的权限规则。

`read_only` 限制容器写入，不限制宿主机写入，也不提供账号隔离。自动同步不会在该卷创建用户目录或写入 ACL。
`backup` 和 `upgrade` 会复制整个目录，停机期间也要暂停宿主机写入。恢复与升级副本读取各自的副本，
之后原目录新增的文件不会自动出现在副本中。

### 浏览器回归

测试用独立目录，在挂载前放入两个非空测试文件 `原有资料.txt` 和 `测试 子目录/sample.bin`。
登录凭据的设置见[测试说明](testing.md)。在装有可选 Python 包 `playwright` 和 Chromium 的环境中运行下列命令。
测试使用中文界面，通过文件管理器下载两份文件，与宿主机内容逐一比较 SHA-256，并复查属主、组、权限、inode 和修改时间。

```bash
FNOS_LIVE_EXISTING_DIR=/srv/fnos-test/existing \
  python3 -m unittest discover -s tests -p test_live_existing.py -v
```

2026-12-22 在 fnOS 1.2.1202、rootless Podman 6.2.1、SELinux Enforcing 和 tmpfs 上验证。
只读 `/vol2` 无需额外写入 `public.mount`。新挂载、同镜像重建和冷备份恢复后，网页下载的内容均与预置文件相同。
宿主机与首次挂载的容器内文件 inode 一致，容器尝试在卷根新建目录返回 `EROFS`。

## 已有实例升级与停用

先备份数据库和卷数据，确认已配置可写卷，并开启 `persist_trim_etc`、
`storage_simulation` 和 `volume_semantics`。在原配置中添加 `"auto_volume_access": true`，
运行 `./fnos-container restart --config "$cfg"` 更新桥接服务和兼容库。
运行 `./fnos-container doctor --config "$cfg"` 检查同步状态。异常时在容器内查看
`journalctl -u fnos-volume-access.service`，同步失败期间旧授权可能仍然有效。

移除卷配置前，先将开关改为 false，在运行中的实例执行
`./fnos-container sync-access --config "$cfg"`。该命令按开关启停服务，
停用时恢复未发生冲突的原 ACL，保留数据库记录和用户文件。确认权限后再移除卷。

若保持关闭，可为每个已有用户手动执行以下命令。

```bash
./fnos-container prepare-volume --config "$cfg" --mount /vol1 --user fnaccept
./fnos-container doctor --config "$cfg"
```

此命令只处理配置中可写、实际挂载且来源相符的卷。它调用容器内的 PostgreSQL，
向 `trim` 库的 `public.mount` 表补充 ID、UUID 与名称，创建归属目标 UID 的 0700 目录。
已有相同 ID 和 UUID 时保留记录，冲突、符号链接和目录所有者不符时停止。
不会修改已有用户目录的权限。文件系统与数据库操作不在一个事务中，若插入失败可能
留下新建的空目录。改动已有部署前请备份数据库。取消配置不会自动删除记录或文件。
不要通过存储管理页面格式化或修复目录卷。

应用中心读取原生 `appcgi.sysinfo.getAllVolsInfo`，卷登记后可能需要等待缓存刷新。
只有桥接页面显示卷时，应用下载仍可能返回 20001。检查返回的 `vols` 是否包含
对应 `index`、UUID 和 `state=0`。

## 应用访问

先在文件管理器中创建专用子目录，再从系统设置的应用权限页授权。开启同步后，
只读、读写和禁止访问分别映射为目录的 `r-x`、`rwx`、`---`，按需给祖先目录添加穿越权限。
不会递归改写文件权限。删除授权记录会恢复原 ACL，原有组权限仍可能允许访问。
移动或删除授权目录前请先撤权并确认同步完成。已有手工条目、ACL 或目录身份变化
可能导致冲突，需核对原权限和 `/usr/trim/etc/fnos-container-access.json` 中的记录。

### 未开启同步时手动设置

严格的 0700
用户根目录可能仍会阻止应用穿过父目录。以下命令仅适用于本次新建的测试目录，
先用 `getfacl` 查看现有 ACL，避免重新计算 mask 扩大其他条目的有效权限。
测试的音乐账号是 `trim.music`，影视是 `trim-media`。仅给父目录搜索权限，
给选定媒体目录读取和搜索权限。文件本身也需要可读。没有递归修改文件。

```bash
podman exec fnos getfacl -p /vol1/1000 /vol1/1000/MusicTest
podman exec fnos setfacl -m u:trim.music:--x /vol1/1000
podman exec fnos setfacl -m u:trim.music:r-x /vol1/1000/MusicTest
```

手动加的 ACL 需要单独撤销。若该账号原先没有 ACL 条目且无其他目录需要穿过
父目录，执行 `setfacl -x u:trim.music` 分别删除两处条目，并从应用设置取消授权。
不要依赖应用设置自动撤销手工写入的 ACL。

## 2026-12-17 验收

Fedora 45、SELinux Enforcing、rootless Podman 6.2.1、fnOS 1.2.1202、
XFS 目录卷。测试使用独立数据目录，未挂载任何宿主块设备。
完整重启容器后，同步服务自动启动，缺失的测试用户目录自动补齐，音乐读写和影视只读权限仍有效。
测试实例的 WebDAV 未配置自启，手动启动后通过下列检查。权限兼容层不会自动开启共享服务。

| 项目 | 结果 |
|---|---|
| 文件管理 | 网页新建目录、拖拽、下载内容比对、重命名、复制通过。签名 RPC 移动、回收站恢复和清空通过 |
| 用户隔离 | UID 1001 和 1002 各自列目录、上传预检成功，互访返回 4101、4352 |
| 音乐 1.1.19 | 官方商店安装，授权后扫描本地 MP3，音频流 206，播放计时前进。重启后库和播放记录保留 |
| 相册 0.9.18 | 网页上传 JPEG、索引入库、缩略图请求 200 |
| 影视 0.9.9 | 其他视频库扫描 18 MB 样片，生成缩略图，1280×720 原画播放。默认过滤小于 3 MB 的文件 |
| SMB | 启动原生 smbd 后，在容器内通过用户共享上传、下载、删除，SHA-256 相同，匿名登录被拒 |
| WebDAV | 容器内 5005 端口 PROPFIND 207、PUT 201、GET 200，MKCOL 201，文件和目录 DELETE 204，父目录只读时删除返回 405 且内容保留 |
| 仍有限制 | 未发布共享端口，未验证局域网客户端、卷安装型 FPK、NFS、硬件转码和 Docker Compose。后续的[重建验收](recovery.md#验证边界)覆盖了音乐、相册和影视 |

`doctor` 读取 `/proc/<pid>/maps` 受限时会报告无法确认映射。启动初期受检服务均可读取，
重启后 trim_main、trim_upload 的映射在运行一段时间后不可读，文件操作实测仍通过。
不要为检查映射增加特权。SELinux 审计中，受限进程启动 Podman 可能产生
`nnp_transition` 拒绝。本次使用匹配版本的 podman-remote 连接已有的本机用户套接字后，
不再反复触发这类拒绝。另观察到目录扫描和重启期间 killall 读取受限路径的拒绝。
未安装策略模块，也未关闭告警。私有卷 MCS 排查见 [bridge.md](bridge.md)。

在隔离测试实例中设置 [测试凭据](testing.md)，启用 `FNOS_LIVE_APPCENTER=1`、
`FNOS_LIVE_FILES=1`、`FNOS_LIVE_ACL_ACCOUNT=trim.music` 和 `FNOS_CONTAINER`。
设置 `FNOS_LIVE_DAV_SHARE=MusicTest` 测试已开启的 WebDAV 可写共享。
另配置 `FNOS_TEST_USER_A`、`FNOS_TEST_PASSWORD_A`、`FNOS_TEST_USER_B`、
`FNOS_TEST_PASSWORD_B` 两组普通账号。运行 `python3 -m unittest discover -s tests -v`。
文件回归仅操作 UID 1000 的唯一临时目录，不清空用户回收站。
