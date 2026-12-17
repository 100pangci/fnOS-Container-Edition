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

Stage 1 (container boot, web UI and accounts) works. Some capabilities are
still under development:

| Capability | Status |
|---|---|
| Read official ISO, locate `trimfs.tgz` | Verified |
| Stream-rebuild an OCI image from the ISO | Verified / regression-tested |
| systemd as PID 1 | Verified |
| Web desktop (5666/5667) | Verified |
| Initialization and administrator account | Verified |
| Login, desktop, persistence across restarts | Verified |
| CLI `start` data-volume seeding and `restart` | Verified |
| Writable bind mounts | Verified on 1.2.1202 with automatic user directory setup, including browser drag-and-drop, file operations and isolation between two users |
| Trash / native ACL on bind-mounted volumes | Verified (opt-in `volume_semantics`; trash/restore/clear and kernel-enforced ACL) |
| Storage metadata | The bridge reports real filesystem capacity. Writable bind mounts need explicit configuration |
| Remote mount (WebDAV client) | Verified (opt-in FUSE; mount, read and write succeed) |
| SMB / NFS / WebDAV share export | Authenticated SMB read, write and delete verified inside the container. WebDAV read, write, MKCOL and DELETE passed. NFS disabled |
| Application Center FPK installation | Verified (an official store app was downloaded, installed, started and stopped through the REST API; `install_type=root` apps live in `/usr/local/apps`, persisted by `persist_apps`; volume-type apps and the Web UI click path are not yet verified) |
| fnOS Music / Photos / Media | Music and video indexing and playback plus photo upload and thumbnail generation verified on 1.2.1202 |
| Nested Docker | Disabled in stage 1 |
| Kernel / boot upgrades | Unsupported (shared host kernel) |

See [docs/architecture.md](docs/architecture.md) and
[docs/dependency-analysis.md](docs/dependency-analysis.md) for the detailed
analysis, [docs/remote-mount.md](docs/remote-mount.md) for remote-mount
configuration and [docs/app-center.md](docs/app-center.md) for the App Center
flow. The documentation is currently written in Chinese.

For a new local test instance, `init --local-volume DIR` uses an empty
private directory with `:Z` and binds the web ports to loopback. It enables
`auto_volume_access` to register volumes, create private user directories and
sync application permissions to POSIX ACLs. Existing configurations default to off. See [deployment and results](docs/acceptance.md).

<a name="guide-2"></a>

## Requirements

- A Linux host. Fedora Server (SELinux Enforcing) or Debian/Ubuntu are
  recommended.
- Podman (preferred) or Docker; Podman requires cgroup v2.
- For rootless Podman, subordinate UID/GID ranges in `/etc/subuid` and
  `/etc/subgid`.
- Python 3.9+ (the CLI uses only the standard library and has no third-party
  runtime dependencies).
- Disk space: the ISO is about 3 GiB; the imported image plus data usually
  needs 15 GiB or more.
- An official fnOS x86_64 ISO obtained by you.

<a name="guide-3"></a>

## Quick start

Run these commands from the repository root. First inspect the image:

```bash
./fnos-container inspect /path/to/fnos_Mainland-PE_x86_1.2.1000_3039.iso
```

Analyze the RootFS payload (streams `trimfs.tgz` without modifying the ISO):

```bash
./fnos-container inspect /path/to/fnos.iso --rootfs --json
```

Build the OCI image. The build happens locally and writes no fnOS files into
the repository:

```bash
./fnos-container build /path/to/fnos.iso \
  --tag localhost/fnos-rootfs:1.2.1000 \
  --workdir /var/tmp/fnos-build
```

Initialize the local configuration (defaults to
`~/.config/fnos-container/config.json`):

```bash
./fnos-container init --image localhost/fnos-rootfs:1.2.1000
```

Start the container:

```bash
./fnos-container start --wait 120
```

Then open:

- HTTP: `http://127.0.0.1:5666/`
- HTTPS: `https://127.0.0.1:5667/` (self-signed certificate; trust it manually)

The first visit opens the `/system` initialization page, where you create the
super-administrator account. After that you can log in to the desktop.

### Storage-metadata simulation (enabled by default)

The stage-A system-status and read-only virtual-volume metadata are provided
by `fnos-storage-simulation.service` inside the container. `start` provisions
it automatically:

- the container HTTP port (5668) is published to the host `http_port`
  (5666 by default), and the bridge forwards to nginx on 5666;
- virtual-volume metadata is on by default, with no extra flags;
- the service is managed by systemd inside the container; `status` reports
  the service and port mapping.

Opening `http://127.0.0.1:5666/` therefore goes through the simulation: the
device-information page no longer renders blank, the storage page no longer
shows `/vol1` as “removed”, and System Settings no longer reports a network
error. HTTPS 5667 connects straight to nginx and bypasses the simulation.

Changing `storage_simulation`, `simulation_port` or
`simulation_volume_mount` requires `start --replace`; `restart` refuses a
mismatched port mapping. The standalone bridge remains available for
debugging (it installs no service):

```bash
podman exec fnos sh -lc \
  'mkdir -p /vol1 && printf "bridge read-only volume\n" > /vol1/README.txt'

./fnos-container bridge --upstream-port 5666
```

The standalone bridge also enables the virtual volume by default; pass
`--no-virtual-volume` to keep only the system-status providers, then open
`http://127.0.0.1:5668/`. This mode only fixes metadata; the file manager and
application installation are still not connected. See
[docs/bridge.md](docs/bridge.md) for the boundaries and extension model.

## CLI commands

| Command | Description |
|---|---|
| `inspect <iso>` | Validate the ISO; show version, payload size and SHA-256 |
| `inspect <iso> --rootfs` | Stream-analyze `trimfs.tgz` (distribution, architecture, service files, fstab) |
| `build <iso>` | Repack the RootFS, inject the compatibility layer, `podman import` as an OCI image |
| `init` | Create the local deployment configuration |
| `start` | Create and start the container; optional `--wait` for web readiness |
| `stop` / `restart` | Stop/restart the container |
| `status` | Show container and image status |
| `logs` | View container logs |
| `doctor` | Check runtime, rootless mode, cgroups, SELinux, ports, subuid, etc. |
| `bridge` | Run the compatibility bridge manually for debugging (system status and read-only virtual-volume metadata; virtual volume on by default, `--no-virtual-volume` disables it; managed mode is provisioned by `start`) |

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
  --url http://127.0.0.1:5666 --user ywpc login
PYTHONPATH=src python3 -m fnos_client \
  --url http://127.0.0.1:5666 --user ywpc --password-file /run/secrets/fnos \
  rpc stor.listStor
```

See [docs/testing.md](docs/testing.md) for the protocol, Python API, exit codes
and security notes. Pass credentials through an environment variable or a 0600
file, never through the repository or command-line arguments.

## Configuration

See [examples/config.json](examples/config.json). The default location is
`~/.config/fnos-container/config.json`:

```json
{
  "version": 1,
  "image": "localhost/fnos-rootfs:1.2.1000",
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
  only in the container layer and are lost on `--replace` or a rebuild. On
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
- `media_mounts` bind-mounts host directories into the container, e.g.
  `"/srv/media:/vol01"`. At this stage it is only an explicit mount point;
  fnOS volume registration is not implemented.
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

The stage-A read-only metadata PoC is implemented by the default-on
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
docs/                           # architecture, dependency, bridge, storage, mount and testing notes
tests/                          # unit tests plus the opt-in live login test
```

## Development and testing

```bash
python3 -m pytest        # if pytest is installed
python3 -m unittest discover -s tests -v
```

Tests do not need the official ISO: ISO parsing tests use synthetic directory
records, configuration/runtime tests use plain data, and login-protocol tests
use a mock fnOS WebSocket server that performs the full RSA/AES/HMAC flow. The
repository currently contains **78 unit tests**, including compatibility-bridge
protocol, provider, proxy-helper, login-client, Application Center client,
simulation-unit and loopback-probe tests.

The live login test is skipped unless configured:

```bash
FNOS_URL=http://127.0.0.1:5666 FNOS_USER=ywpc FNOS_PASSWORD='***' \
  python3 -m unittest tests.test_live_login -v
```

See [docs/testing.md](docs/testing.md) for the tool and protocol details.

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

- A shared host kernel means fnOS kernel modules, kernel upgrades and hardware
  management are unavailable.
- The missing `trimafs` makes the `/fs` aggregate view unavailable; directory
  bind mounts and the diagnostic compatibility shim are not substitutes.
- fnOS 1.2.1000 has no official directory-backed storage interface:
  `stor.create` accepts only disks/RAID, and the remote driver set has no
  `local`. Binding a host directory to `/vol01` is not recognized as a volume;
  without the simulation bridge a `mount` record also appears as “removed”
  because local-volume validation depends on LVM/dm block devices. The default
  metadata bridge only changes what the frontend displays, not this real
  backend decision.
- `src/compat/storage_compat.c` is a diagnostic probe for disposable
  instances only. Intercepting `is_trim_storage` alone does not create a
  normal volume: fnOS enumerates volumes from `/sys/block` block devices, and
  the predicate actually receives names such as `nvme0n1` and `zram0`. The
  probe is not part of the default build and is not a production
  compatibility layer.
- The default deployment does not forge block devices. No usable rootless
  local-volume path has been found. Read-only loop access works on the host
  and in a restricted rootful container, but native fnOS recognition, volume
  creation and LVM are unverified; device-mapper is a host-global resource, so
  rootful loop cannot guarantee all operations stay inside a dedicated image
  and is not the default.
- The metadata simulation bridge is enabled by default and synthesizes or
  rewrites JSON-RPC metadata through an in-container loopback HTTP/WebSocket
  proxy. Stage A verified that System Settings loads completely, the desktop
  and storage page no longer report “removed”, and a read-only `/vol1` is
  visible. It only simulates metadata: it does not simulate `/sys/block`,
  create block devices, mount anything or run LVM, and is not a production
  storage, file-manager or volume-install promise. See
  [docs/bridge.md](docs/bridge.md) and [docs/virtual-volume.md](docs/virtual-volume.md).
- The local volume is only a read-only metadata PoC. The file manager still
  calls `file.lsDir`/`file.ls`, which return “no available storage”. The
  Application Center REST flow is verified (an official `install_type=root`
  app can be downloaded, installed, started, stopped and uninstalled), but the
  Web UI click path, volume-type apps and Photos/Media remain unverified. The
  existing experiments do not prove that every containerization path is
  impossible; `/fs` aggregation remains a separate problem.
- Remote mounts use rclone/FUSE. Rootless containers need
  `fuse_remote_mount` so the CLI passes `/dev/fuse` and `CAP_SYS_ADMIN`.
  WebDAV read/write is verified; SMB/FTP/SFTP/NFS remote mounts are not
  individually verified.
- The file manager still says “no storage created” even when the bridge shows
  a virtual volume on the settings page; the remote-mount category works.
- Application Center's REST flow is verified: an official `install_type=root`
  app can be downloaded, installed, started, stopped and uninstalled. The Web
  UI click path, volume-type apps, remote mounts as installation volumes, and
  Photos/Media remain unverified.
- In-container “uptime” and similar system information may show host data
  (shared `/proc`).
- The self-signed HTTPS certificate must be trusted manually. For production,
  terminate TLS at a reverse proxy.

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
