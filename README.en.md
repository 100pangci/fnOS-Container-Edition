# fnOS-Container

<a name="project-top"></a>

<p align="center"><img src=".github/readme-banner.svg" width="100%" alt="Containers / Linux — Run fnOS in a container"></p>

<p align="center"><strong>English</strong> · <a href="README.md">简体中文</a></p>

<p align="center"><a href="#guide-1">Status</a> &nbsp; · &nbsp; <a href="#guide-3">Quick start</a> &nbsp; · &nbsp; <a href="#guide-2">Requirements</a></p>

[![unit-tests](https://github.com/100pangci/fnOS-Container-Edition/actions/workflows/tests.yml/badge.svg)](https://github.com/100pangci/fnOS-Container-Edition/actions/workflows/tests.yml)
[![License: MPL-2.0](https://img.shields.io/badge/License-MPL_2.0-brightgreen.svg)](LICENSE)
[![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue.svg)](pyproject.toml)



Run the official fnOS userspace as an OCI container **without QEMU/KVM,
VirtualBox or any other virtual machine**. The project converts an official
fnOS ISO that you obtained yourself into a container image, so the full fnOS
userland can run under Docker or Podman on the host Linux kernel.

The goal is to keep the fnOS web desktop, accounts, file manager, application
center and native application ecosystem while isolating bare-metal
dependencies on kernel modules, block devices and hardware behind the container
boundary.

> **Important notice**
>
> - This is an independent community experiment. It is **not** an official
>   fnOS project and is not affiliated with or endorsed by the fnOS vendor.
>   “fnOS” and “飞牛” are trademarks of their respective owners.
> - Only original code, build tooling, configuration templates and
>   documentation are distributed here. **No proprietary fnOS binaries,
>   RootFS, system images or OCI images containing them are included.**
> - You must obtain the official ISO from official channels and use it
>   locally.
> - No hardware virtualization (QEMU, KVM, VirtualBox, etc.) is used.
> - The project does not replace, forge or bypass licenses or
>   authentication.
> - The container never automatically formats disks, changes partitions or
>   rebuilds RAID arrays. Destructive storage operations are out of scope.
> - You are responsible for complying with the fnOS license and local law.
>   Whether running fnOS in a container is permitted is your decision.

<a name="guide-1"></a>

## Status

The project has progressed beyond boot and web login to writable directory-backed
volumes, user isolation and real native application workloads.
The 2026-12-17 acceptance test used **fnOS 1.2.1202 / Fedora 45 / rootless
Podman 6.2.1 / SELinux Enforcing / XFS directory volume**, without host block
devices. Follow-up tests on December 22 covered existing read-only files,
container recreation and recovery. This is still experimental. Use dedicated test directories and back up
important data.

| Capability | Status |
|---|---|
| Read official ISO, locate `trimfs.tgz` | Verified |
| Stream-rebuild an OCI image from the ISO | Verified / regression-tested |
| systemd as PID 1 | Verified |
| Web desktop (5666/5667) | Verified |
| Initialization and administrator account | Verified |
| Login, desktop, persistence across restarts | Verified |
| CLI `start` data-volume seeding and `restart` | Verified |
| Rebuilds, offline backups and rollback | Verified login, Music and Media playback and Photos thumbnails after rebuilding and restoring. Upgrade and rollback used the same image. See [recovery instructions](docs/recovery.md) |
| Existing host files | Verified browsing and downloading files from a [read-only directory volume](docs/acceptance.md#直接读取已有文件) in the file manager's administrator view |
| Writable bind mounts | Verified on 1.2.1202 with automatic user directory setup, including browser drag-and-drop, file operations and isolation between two users |
| Trash / native ACL on bind-mounted volumes | Verified (opt-in `volume_semantics`; trash/restore/clear and kernel-enforced ACL) |
| Storage metadata | The bridge reports real filesystem capacity. Writable bind mounts need explicit configuration |
| Remote mount (WebDAV client) | Verified (opt-in FUSE; mount, read and write succeed) |
| SMB / WebDAV share export | In-container authenticated SMB read, write and delete passed; WebDAV listing, directory creation, read/write, deletion and read-only protection passed. Shared ports and LAN clients have not been tested |
| NFS sharing | Disabled / unverified |
| Application Center FPK installation | Verified (an official store app was downloaded, installed, started and stopped through the REST API; `install_type=root` apps live in `/usr/local/apps`, persisted by `persist_apps`; volume-type apps and the Web UI click path are not yet verified) |
| fnOS Music / Photos / Media | Music and video indexing and playback plus photo upload and thumbnail generation verified on 1.2.1202 |
| Automatic volume registration and application ACL sync | Verified; after a full restart, missing user directories were restored and Music read/write and Media read-only access remained effective |
| Nested Docker / Docker Compose | Disabled / unverified |
| Kernel / boot upgrades | Unsupported (shared host kernel) |

See [docs/acceptance.md](docs/acceptance.md) for the full deployment and acceptance results.
See [docs/architecture.md](docs/architecture.md) and
[docs/dependency-analysis.md](docs/dependency-analysis.md) for the detailed
analysis, [docs/remote-mount.md](docs/remote-mount.md) for remote-mount
configuration and [docs/app-center.md](docs/app-center.md) for the App Center
flow. The documentation is currently written in Chinese.

For a new local test instance, `init --local-volume DIR` uses an empty
private directory with `:Z` and binds the web ports to loopback. It enables
`auto_volume_access` to register volumes, create private user directories and
sync application permissions to POSIX ACLs. Existing configurations default to off. See [deployment and results](docs/acceptance.md).

To browse existing files, add a second entry to `volumes` with `mount` set to
`/vol2` and `read_only` set to `true`. Open File Manager → Administrator view →
All device files → Storage space 2. Even a read-only mount can change SELinux
labels recursively if you select `private` or `shared`.

<a name="guide-2"></a>

## Requirements

- A Linux host. Fedora Server (SELinux Enforcing) or Debian/Ubuntu are
  recommended.
- Podman (preferred) or Docker; Podman requires cgroup v2.
- For rootless Podman, subordinate UID/GID ranges in `/etc/subuid` and
  `/etc/subgid`.
- Python 3.9+ (the CLI uses only the standard library and has no third-party
  runtime dependencies).
- Writable directory volumes/volume semantics require a host C toolchain (`cc`,
  GCC or Clang, development headers) producing shared libraries compatible with
  the container libc. A basic web-desktop trial does not need compilation.
- Disk space: the ISO is about 3 GiB; the imported image plus data usually
  needs 15 GiB or more.
- An official fnOS x86_64 ISO obtained by you.

<a name="guide-3"></a>

## Quick start

Obtain an official fnOS x86_64 ISO (the latest acceptance test used 1.2.1202),
install Python 3, Podman and a C toolchain, then clone this repository:

```bash
git clone https://github.com/100pangci/fnOS-Container-Edition.git
cd fnOS-Container-Edition
```

**Recommended: a new local test instance with a writable directory volume.**
Replace the ISO path with your actual file. The volume directory must be
absent or empty and separate from persistent data, the configuration file
and other containers.

```bash
./fnos-container build /path/to/fnos.iso --tag localhost/fnos-rootfs:1.2.1202
./fnos-container init --image localhost/fnos-rootfs:1.2.1202 \
  --local-volume "$HOME/.local/share/fnos-test-vol1"
./fnos-container start --wait 120
```

Open **http://localhost:5666/**, create the super-administrator account on the
initialization page, then log in to the web desktop.
The new directory-volume configuration enables the storage bridge, volume
semantics and `auto_volume_access` to register `/vol1`, create private user
directories and sync application permissions. Choose unlimited user quotas;
finite capacity quotas are not supported.
The configuration defaults to `~/.config/fnos-container/config.json` or
`$XDG_CONFIG_HOME/fnos-container/config.json` when set. With `--local-volume`,
persistent data lives next to the configuration file in a directory named
from its stem, e.g. `config-data/` for `config.json` or `lab-data/` for `lab.json`. This mode binds the web
ports to localhost. For LAN access, change `web_local_only` and recreate the
container, taking account of access control and firewall rules. SELinux private
labels (`:Z`) recursively relabel the dedicated directories.

**Use `localhost` for local fnOS cloud sign-in.** The official login redirect can
change `127.0.0.1` to `localhost` in the callback URL. Browsers then drop the
message sent back to the original window. Reopen the desktop at `localhost` and
sign in again before configuring FN Connect. See [test scope](docs/testing.md#飞牛账号与-fn-connect).

Do not repeat `init --local-volume` for an existing instance. Back up your
data and follow the [deployment and acceptance guide](docs/acceptance.md)
to configure and enable writable directory volumes.
Omit `--local-volume` for a web-desktop-only trial; ordinary initialization
does not enable automatic volume access and does not restrict web ports to
loopback by default.

Optional ISO inspection and deployment diagnostics:

```bash
./fnos-container inspect /path/to/fnos.iso
./fnos-container inspect /path/to/fnos.iso --rootfs --hash --json
./fnos-container doctor
./fnos-container status
```

HTTPS at `https://localhost:5667/` uses a self-signed certificate and connects
directly to nginx, bypassing the storage bridge. Use the HTTP port for local
functional acceptance testing.

### Before rebuilding or upgrading

[Back up and verify the stopped instance](docs/recovery.md). Keep the original
container so `start --replace` can capture its accounts and application metadata.
Use `upgrade` to start a separate copy when changing images.

### Storage metadata bridge (enabled by default)

System status and directory-volume metadata are provided
by `fnos-storage-simulation.service` inside the container. `start` provisions
it automatically:

- the container HTTP port (5668) is published to the host `http_port`
  (5666 by default), and the bridge forwards to nginx on 5666;
- the bridge is enabled by default; without a configured writable volume it
  provides virtual-volume metadata only; a configured directory volume reports
  actual filesystem capacity;
- the service is managed by systemd inside the container; `status` reports
  the service and port mapping.

Opening `http://localhost:5666/` therefore goes through the simulation: the
device-information page no longer renders blank, the storage page no longer
shows `/vol1` as “removed”, and System Settings no longer reports a network
error. HTTPS 5667 connects straight to nginx and bypasses the simulation.

Changing `storage_simulation`, `simulation_port` or
`simulation_volume_mount` requires `start --replace`; `restart` refuses a
mismatched port mapping. For standalone debugging (without installing a service), see
[docs/bridge.md](docs/bridge.md).

The standalone bridge also enables the virtual volume by default; pass
`--no-virtual-volume` to keep only the system-status providers, then open
`http://localhost:5668/`. The standalone bridge only supplies metadata and does not create writable volumes
or user directories; real file operations require the directory-volume and volume-semantics configuration. See
[docs/bridge.md](docs/bridge.md) for the boundaries and extension model.

## CLI commands

| Command | Description |
|---|---|
| `inspect <iso>` | Check ISO structure and report the volume label, version, payload path and size |
| `inspect <iso> --hash` | Compute SHA-256 for both the ISO and `trimfs.tgz`. Can be combined with `--rootfs` and `--json` |
| `inspect <iso> --rootfs` | Stream `trimfs.tgz` and report OS, architecture, kernel, entry count and whether fstab mentions trimafs |
| `build <iso>` | Repack the RootFS, inject the compatibility layer, `podman import` as an OCI image |
| `init` | Create the local deployment configuration |
| `start [--wait SECONDS]` | A fresh start returns without waiting by default. Replacement and recovery starts default to a 120-second web and services check |
| `stop` / `restart` | Stop/restart the container |
| `backup --output DIR` | Back up a cleanly stopped local Podman instance and its directory volumes. Keep the unencrypted backup private |
| `restore BACKUP --to DIR` | Verify a trusted backup and restore it to a separate directory. Use `--verify-only` to check the files alone |
| `upgrade --image IMAGE --to DIR` | Start a copy on the requested local image and retain the original instance |
| `rollback --config DIR/config.json` | Stop the upgrade copy and start the original. New writes stay in the copy |
| `status [--json]` | Inspect the container, web endpoint, image, mount mismatches and bridge state |
| `logs [--tail N] [-f]` | Show the last 200 lines by default. Use `-f` to follow new output |
| `sync-access` | Enable or disable automatic user-directory and ACL sync according to configuration |
| `prepare-volume --mount /vol1 --user USER` | Register a writable directory volume and initialize a specified user's directory |
| `doctor [--json]` | Check runtime, rootless mode, SELinux, volume records, compatibility layers and upload services |
| `bridge` | Debug the system-status and volume metadata bridge; `--volumes-file` supplies directory-volume descriptors; managed mode is provisioned by `start` |
| `compat` | Manually build, install, uninstall and inspect volume-semantics/permission shims |

Show full options:

```bash
./fnos-container --help
./fnos-container build --help
```

### Standardised live login testing

fnOS authenticates over a WebSocket with an RSA/AES envelope followed by
HMAC-signed requests. The repository ships a stdlib-only `fnos-client` so the
flow does not have to be rewritten for every test:

| Command | Description |
|---|---|
| `fnos-client probe` | Check the socket, RSA public key and `si`; no password needed |
| `fnos-client login` | Real login; prints a redacted summary (no token/secret) |
| `fnos-client rpc <method>` | Call any signed JSON-RPC method after login |

```bash
PYTHONPATH=src python3 -m fnos_client --url http://127.0.0.1:5666 probe
FNOS_PASSWORD='***' PYTHONPATH=src python3 -m fnos_client \
  --url http://127.0.0.1:5666 --user your-user login
PYTHONPATH=src python3 -m fnos_client \
  --url http://127.0.0.1:5666 --user your-user --password-file /run/secrets/fnos \
  rpc stor.listStor
```

See [docs/testing.md](docs/testing.md) for the protocol, Python API, exit codes
and security notes. Pass credentials through an environment variable or a 0600
file, never through the repository or command-line arguments.

## Configuration

The example below represents ordinary initialization without a writable volume.
See [examples/config.json](examples/config.json) for the template. The default location is
`~/.config/fnos-container/config.json`:

```json
{
  "version": 1,
  "image": "localhost/fnos-rootfs:1.2.1202",
  "container_name": "fnos",
  "hostname": "fnos",
  "http_port": 5666,
  "https_port": 5667,
  "web_local_only": false,
  "data_dir": "/home/user/.local/share/fnos-container",
  "runtime": null,
  "extra_ports": [],
  "persist_postgres": true,
  "persist_trim_etc": true,
  "persist_trim_var": true,
  "persist_trim_logs": true,
  "persist_docker": false,
  "persist_apps": true,
  "storage_simulation": true,
  "simulation_port": 5668,
  "simulation_volume_mount": "/vol1",
  "persist_relabel": "private",
  "media_relabel": "private",
  "volumes": [],
  "ulimit_core_zero": true,
  "media_mounts": [],
  "auto_volume_access": false,
  "volume_semantics": false,
  "storage_mode": "none",
  "loop_device": "",
  "loop_allow_sys_admin": false,
  "fuse_remote_mount": false
}
```

- `data_dir` persists PostgreSQL, `/usr/trim/etc`, `/usr/trim/var`, logs and
  related directories.
- `persist_apps` defaults to true and bind-mounts `/usr/local/apps` to
  `data_dir/apps`. Application Center "system partition" installs
  (`install_type=root`) keep binaries and data there; without it, apps live
  only in the container layer and are lost on a rebuild. Application accounts and
  installation metadata also require [recovery](docs/recovery.md). On
  first start with an empty host directory the image's `/usr/local/apps`
  skeleton is copied in.
- `storage_simulation` defaults to true. `start` publishes the host
  `http_port` to the in-container bridge's `simulation_port` (5668 by
  default) and provisions `fnos-storage-simulation.service`; the bridge only
  rewrites storage/system JSON-RPC metadata. `simulation_volume_mount`
  defaults to `/vol1` and must be `/volN`. Changing these requires
  `start --replace`.
- `volume_semantics` defaults to false. When true, `start`/`restart` injects
  `volume_semantics.so` and `perm_access.so` into `trim_main.service`,
  `trim_upload.service`, `finder_service.service` and
  `filestor_service.service` (only units that are already running restart),
  and writes both shims to the container's `/etc/ld.so.preload` so that
  `sysinfo_service`, `trim_app_center`, sharing/backup services and
  app-center children (which scrub their environment) also load them. This
  restores trash syscalls, POSIX ACL mask repair and trimfs magic
  `faccessat` permission checks on a standard kernel, and does not change
  host mounts, block devices or SELinux. Inactive one-shot units only get the
  drop-in and are never started as a side effect. The permission shim performs real POSIX/ACL
  evaluation (ancestor search permission, strict ACL, symlink `NOFOLLOW`)
  and never allows blindly. See
  [docs/volume-semantics.md](docs/volume-semantics.md) and
  [docs/perm-access.md](docs/perm-access.md).
- `volumes` explicitly configures directory-backed volumes. For new instances use
  `init --local-volume DIR`; for existing instances follow the
  [deployment and acceptance guide](docs/acceptance.md). `auto_volume_access`
  defaults to false and is enabled by the new directory-volume mode. It requires
  a writable volume, `volume_semantics`, `storage_simulation` and `persist_trim_etc`,
  periodically registers volumes, creates private user directories and syncs
  application ACLs. Follow the guide to revoke synchronized grants before disabling it.
- `media_mounts` is a legacy bind-mount option; mounting a directory alone does
  not register a native volume.
- Set `web_local_only` to true to bind HTTP and HTTPS to `127.0.0.1`.
  This leaves `extra_ports` unchanged. Recreate the container after changing bindings.
- `persist_relabel` controls persistent data and `media_relabel` covers legacy
  media mounts. Each entry in `volumes` has its own `relabel` (default `none`).
  Both `private` (`:Z`, exclusive) and `shared` (`:z`, shared across containers)
  recursively change labels on the host.
- `ulimit_core_zero` prevents crashed container services from generating
  cores, which would otherwise trigger host `systemd-coredump` and SELinux
  denials.
- `storage_mode` defaults to `none`. `loop` only passes a `/dev/loopN` that
  you already bound on the host into the container and adds `CAP_SYS_ADMIN`.
  The CLI never runs `losetup`, `mkfs` or LVM. This mode requires rootful
  Podman, `loop_allow_sys_admin: true`, and accepts only `/dev/loopN` (host
  disks are rejected). Read-only loop access has been verified on the host and
  in a restricted rootful container; native fnOS recognition, volume creation
  and LVM are not verified. See
  [docs/rootful-loop-storage.md](docs/rootful-loop-storage.md). This is not
  the default deployment.
- `fuse_remote_mount` defaults to false. When true, the CLI passes the host
  `/dev/fuse` and `CAP_SYS_ADMIN` so that fnOS “Remote Mount” can mount
  SMB/WebDAV/FTP/SFTP/NFS through rclone/FUSE. The CLI never creates or mounts
  remote storage; configuration stays in the fnOS UI. WebDAV read/write has
  been verified under rootless Podman. Requires host FUSE support; the
  capability is high-risk and off by default.

## Security model

The default deployment explicitly avoids:

- `--privileged`
- exposing the host `/run/podman/podman.sock` or `/var/run/docker.sock` to fnOS
- mounting host block devices or `/dev/mem`
- disabling SELinux or modifying host global SELinux policy to “silence”
  errors
- forging licenses, bypassing login or replacing authorization components

### Experimental virtual-volume exception (block-device simulation off by default)

The project deliberately keeps “make fnOS see a virtual local volume” as an
experimental capability for researching the minimal local-volume dependency
of the file manager and Application Center. This exception covers
**in-container block-device-level simulation**: it is separate from the
default security model, off by default, and allowed only in disposable test
containers with explicit opt-in:

- It may simulate `/sys/block`, dm/LVM names, PARTUUIDs, mount state and
  capacity inside the container namespace so fnOS treats virtual entries as
  local volumes.
- Simulated objects must be in-container virtual devices; host block devices
  must never be passed in, taken over or formatted.
- No host partitioning, formatting, LVM or device-mapper operations.
- No disabling SELinux, loading policy modules or changing host file labels.
- No forging licenses, login or authorization state.
- No promise of real block I/O, `trimafs`/`/fs` semantics, Application Center
  installation, or Photos/Media availability.

The current metadata bridge is implemented by the default-on
`fnos_bridge` loopback proxy, provisioned by `start` as an in-container
systemd service. It only rewrites JSON-RPC metadata: it does not enter
`/sys`, create block devices or add container capabilities. The
block-device-level simulation described above remains off by default and
unimplemented. See [docs/bridge.md](docs/bridge.md) for operation and
provider extension, and [docs/virtual-volume.md](docs/virtual-volume.md)
for the security boundaries, failure conditions and rollback.

Other constraints already applied:

- Startup links for services that would modify host partitions, MAC
  addresses, GPIO, fans or LEDs are removed.
- No proprietary fnOS kernel modules (`trimafs2`) are loaded.
- Services that would crash-loop or depend on missing kernel capabilities are
  disabled, with reasons recorded in `/etc/fnos-container/compat.json`.
- Data directories are persisted as needed; accounts and configuration survive
  restarts.

## How the build works

1. Read ISO9660 + Rock Ridge directly, locate `trimfs.tgz`, and never copy or
   modify the original ISO.
2. Stream-unpack `trimfs.tgz` and inject the compatibility layer:
   - rewrite `/etc/fstab` to remove the `trimafs` mount;
   - remove systemd wants links that would cause host side effects or crash
     loops in the container;
   - mask `upower.service`;
   - restrict permissions on `lshw` and `dmidecode`;
   - create `/proc`, `/sys`, `/dev`, `/run` and other runtime directories;
   - write `/etc/fnos-container/compat.json` recording every change.
3. Recompress and stream into `podman import`, set `/sbin/init` as the entry
   point and `SIGRTMIN+3` as the stop signal, and record source ISO/payload
   SHA-256 labels.
4. Emit a build manifest for auditing source and patches.

## Repository layout

```
fnos-container                  # repository-local launcher
pyproject.toml                  # Python package configuration
src/fnos_container/
  iso.py                        # ISO9660/Rock Ridge reader
  rootfs.py                     # RootFS analysis, compatibility patches, image import
  runtime.py                    # Podman/Docker invocation wrapper
  config.py                     # local configuration
  simulation.py                 # in-container simulation service install/status/uninstall
  volume_compat.py              # volume-semantics shim build, injection and status
  perm_compat.py                # permission shim build, injection and status
  access_service.py             # automatic volume and user/application ACL sync service
  recovery.py                   # offline backups, verification, restores and upgrade copies
  offline.py                    # archive and account operations in the Podman user namespace
  cli.py                        # command-line entry point
src/fnos_bridge/
  protocol.py                   # HTTP/WebSocket framing and RPC parsing
  proxy.py                      # loopback reverse proxy and response rewriting
  providers.py                  # extensible system/storage simulation providers
  service.py                    # standalone bridge process used by managed mode
src/fnos_client/
  crypto.py                     # RSA/AES/HMAC login envelope (stdlib only)
  ws.py                         # minimal WebSocket client
  client.py                     # login, reqid/backId, signed RPC
  appcenter.py                  # Application Center REST client (never prints tokens)
  cli.py                        # probe / login / rpc commands
src/compat/
  storage_compat.c              # read-only volume probe (analysis only)
  volume_semantics.c            # opt-in trash/ACL shim (default off)
  perm_access.c                 # trimfs magic faccessat permission shim
docs/                           # architecture, dependency, bridge, storage, mount and testing notes
tests/                          # unit tests plus opt-in live acceptance tests
```

## Development and testing

```bash
python3 -m pytest        # if pytest is installed
python3 -m unittest discover -s tests -v
```

Tests do not need the official ISO: ISO parsing tests use synthetic directory
records, configuration/runtime tests use plain data, and login-protocol tests
use a mock fnOS WebSocket server that performs the full RSA/AES/HMAC flow. The
suite covers compatibility-bridge protocol, providers, proxy helpers, login,
Application Center, simulation services and directory-volume access. See
[docs/acceptance.md](docs/acceptance.md) for live acceptance testing.
Offline tests also cover backup integrity checks and rollback. The optional
[recovery test](docs/recovery.md) creates its own disposable Podman containers.

Live acceptance tests are skipped unless configured:

```bash
FNOS_URL=http://127.0.0.1:5666 FNOS_USER=your-user FNOS_PASSWORD='***' \
  python3 -m unittest tests.test_live_login -v
```

See [docs/testing.md](docs/testing.md) for tool and protocol details and
[docs/acceptance.md](docs/acceptance.md) for the opt-in file, sharing and ACL tests.

Cross-distribution CLI testing (measured on 2026-11-16, when the suite had
23 tests):

- Debian 12 base image (`python:3.11-slim-bookworm`): 23 tests passed;
- Ubuntu 24.04 with Python 3: 23 tests passed;
- Fedora host: 23 tests passed.

GitHub Actions also runs the same test suite on Debian 12, Ubuntu 24.04 and
Fedora. These results only verify CLI/config compatibility across
distributions, **not** real fnOS container operation. Real fnOS boot, login and
storage experiments have so far only been performed on Fedora Server + Podman.

## Known limitations

- Shared host kernel: proprietary fnOS kernel modules, kernel/boot upgrades and
  native hardware management are unsupported. The `trimafs` `/fs` aggregate
  view remains unavailable; native disk, RAID and LVM management and block-device
  simulation are not implemented.
- **Directory volumes are not native block-device volumes.** The verified path
  binds a dedicated host directory as `/vol1` and uses the metadata bridge,
  volume registration and userspace compatibility shims for file management,
  trash and ACLs. A bind mount alone or the metadata bridge alone is insufficient.
  Do not format or repair directory volumes through Storage Manager.
  Finite capacity quotas are not implemented; the XFS acceptance test used unlimited quotas.
- Directory and application ACL sync does not recursively rewrite file permissions;
  pre-existing manual ACLs, directory identity changes and group permissions can
  affect access. Revoke grants and verify sync before moving or deleting an
  authorized directory. See [docs/acceptance.md](docs/acceptance.md).
- System-partition FPK installation through REST and selected functions of fnOS
  Music, Photos and Media have been verified. Volume-type FPKs, Web UI click-to-install,
  app upgrades, remote mounts as installation volumes and hardware transcoding
  are unverified. Application accounts and grants survived a full restart,
  same-image rebuild and offline restore for all three apps.
- Backups contain credentials and private data in unencrypted archives. Restore
  only trusted backups. Cross-version migration remains unverified.
- SMB and WebDAV share export passed in-container authenticated read/write and
  delete tests only. Published share ports, LAN clients and NFS have not been
  tested. Shared services need to be enabled separately; the permission
  compatibility layer does not start them automatically.
- Remote mounts require explicit `fuse_remote_mount` opt-in (host `/dev/fuse`
  and high-risk `CAP_SYS_ADMIN`). WebDAV client read/write passed; other remote
  protocols have not been individually verified. See
  [docs/remote-mount.md](docs/remote-mount.md).
- Nested Docker is disabled by default; Docker Compose is unverified.
  Experimental rootful loop mode has only verified read-only device access,
  not native volume creation or LVM, and is not the recommended deployment.
- Uptime and similar information can reflect the host (shared `/proc`).
  HTTPS 5667 bypasses the storage bridge and uses a self-signed certificate;
  configure suitable TLS and access control for external access.
- Cross-distribution tests cover the CLI/configuration, not actual fnOS runtime.
  Real fnOS acceptance tests have been performed on Fedora + rootless Podman;
  other hosts, filesystems and Docker environments still need community testing.

Historical read-only-volume experiments and diagnostic probes are documented in
[architecture](docs/architecture.md), [dependency analysis](docs/dependency-analysis.md),
[virtual volumes](docs/virtual-volume.md) and [the bridge](docs/bridge.md).
Use the [latest acceptance record](docs/acceptance.md) for current deployment status.

## Security reporting

Please **do not** report security vulnerabilities in public issues. Use
GitHub private vulnerability reporting:

<https://github.com/100pangci/fnOS-Container-Edition/security/advisories/new>

This project involves high-risk opt-in capabilities such as `CAP_SYS_ADMIN`,
`/dev/fuse` and read-only loop devices. Include the configuration, host
environment and reproduction steps. See [SECURITY.md](SECURITY.md).

## Contributing

Issues, compatibility reports and code are welcome. Read
[CONTRIBUTING.md](CONTRIBUTING.md) first.

- Do not upload proprietary fnOS files, RootFS, images or keys to the
  repository, issues or pull requests.
- Do not write personal data, host paths, intranet addresses or proxy
  configuration into generic files.
- Code changes need tests; run `python3 -m unittest discover -s tests -v`
  before submitting.
- Changes involving storage writes, block devices, `CAP_SYS_ADMIN` or SELinux
  must explain the threat model and rollback in the pull request.

## License

This project is licensed under the
[Mozilla Public License 2.0](LICENSE) (MPL-2.0).

Copyright © 2026 100pangci and contributors.

MPL-2.0 is file-level weak copyleft: modified MPL source files must remain
available under MPL-2.0, while other files may be combined under different
licenses. Keep `LICENSE` and the license notices in source files when
redistributing.

The project comes with no warranty. You assume the risks of using fnOS images,
container runtimes and high-risk capabilities.

---

<p align="center"><a href="https://github.com/100pangci">100pangci</a> &nbsp; · &nbsp; <a href="#project-top">↑ fnOS-Container-Edition</a></p>
