# SPDX-License-Identifier: MPL-2.0
"""Standalone bridge service for in-container storage simulation.

``fnos-container start`` installs this module together with a small systemd
unit and publishes the HTTP port to the bridge instead of nginx.  The bridge
still talks to nginx on loopback and only rewrites JSON-RPC metadata; it never
creates block devices, mounts anything, or changes SELinux.

Run manually (inside the container):

    python3 -m fnos_bridge.service --listen 0.0.0.0:5668 \
        --upstream-port 5666 --allow-non-loopback \
        --volumes-file /usr/local/lib/fnos-container/volumes.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from pathlib import Path

from .providers import BridgeState, ProviderRegistry, default_providers
from .proxy import BridgeProxy

_LOOPBACK = {"127.0.0.1", "localhost", "::1"}
_VOLUME_MOUNT_RE = re.compile(r"/vol([1-9][0-9]*)")


def _hostport(value: str) -> tuple:
    if value.startswith("["):
        host, sep, port = value[1:].partition("]:")
        if not sep:
            raise argparse.ArgumentTypeError("expected [host]:port")
    else:
        host, sep, port = value.rpartition(":")
        if not sep:
            raise argparse.ArgumentTypeError("expected host:port")
    if not host:
        host = "127.0.0.1"
    try:
        number = int(port)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("port must be an integer") from exc
    if not 1 <= number <= 65535:
        raise argparse.ArgumentTypeError("port out of range")
    return host, number


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="fnOS storage metadata simulation bridge")
    parser.add_argument("--listen", default="127.0.0.1:5668", type=_hostport)
    parser.add_argument("--upstream-host", default="127.0.0.1")
    parser.add_argument("--upstream-port", default=5666, type=int)
    parser.add_argument(
        "--volumes-file",
        help="JSON list of real /volN directory volumes (managed deployments)",
    )
    parser.add_argument("--volume-name", default="vol1")
    parser.add_argument("--volume-mount", default="/vol1")
    parser.add_argument(
        "--volume-size", default=0, type=int,
        help="legacy metadata size hint; 0 means measure the mount with statvfs",
    )
    parser.add_argument("--volume-read-only", action=argparse.BooleanOptionalAction,
                        default=False)
    parser.add_argument("--no-virtual-volume", action="store_true")
    parser.add_argument(
        "--allow-non-loopback",
        action="store_true",
        help="allow listening on 0.0.0.0 (in-container use behind a port publish)",
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    return parser


def _load_volumes(path: str) -> list:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit(f"error: cannot read volumes file {path}: {exc}") from exc
    if not isinstance(data, list):
        raise SystemExit(f"error: {path} must contain a JSON list")
    for item in data:
        mount = item.get("mount") if isinstance(item, dict) else None
        if not isinstance(mount, str) or _VOLUME_MOUNT_RE.fullmatch(mount) is None:
            raise SystemExit(f"error: invalid volume entry in {path}: {item!r}")
    return data


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    listen_host, listen_port = args.listen
    if listen_host not in _LOOPBACK and not args.allow_non_loopback:
        print("error: non-loopback listen requires --allow-non-loopback", file=sys.stderr)
        return 2
    if args.upstream_host not in _LOOPBACK:
        print("error: upstream must be loopback", file=sys.stderr)
        return 2

    if args.volumes_file:
        volumes = _load_volumes(args.volumes_file)
        virtual = bool(volumes) and not args.no_virtual_volume
        state = BridgeState(
            virtual_volume=virtual,
            volumes=volumes,
            volume_name=args.volume_name,
            volume_id=1,
            volume_mount=args.volume_mount,
            volume_size=max(0, args.volume_size),
            volume_read_only=args.volume_read_only,
        )
    else:
        match = _VOLUME_MOUNT_RE.fullmatch(args.volume_mount)
        if match is None:
            print("error: --volume-mount must be /volN", file=sys.stderr)
            return 2
        state = BridgeState(
            virtual_volume=not args.no_virtual_volume,
            volume_name=args.volume_name,
            volume_id=int(match.group(1)),
            volume_mount=args.volume_mount,
            volume_size=max(0, args.volume_size),
            volume_read_only=args.volume_read_only,
        )
    proxy = BridgeProxy(
        listen_host,
        listen_port,
        args.upstream_host,
        args.upstream_port,
        ProviderRegistry(default_providers(state)),
        state,
        verbose=args.verbose,
    )
    try:
        asyncio.run(proxy.serve_forever())
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
