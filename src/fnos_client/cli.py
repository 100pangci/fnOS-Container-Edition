# SPDX-License-Identifier: MPL-2.0
"""Command line entry point for the standardised fnOS login test tool."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from typing import Optional

from .client import FnOSClient, FnOSError, LoginError, TwoFactorRequired


def _read_password(args) -> str:
    if args.password_file:
        if args.password_file == "-":
            value = sys.stdin.readline()
        else:
            with open(args.password_file, "r", encoding="utf-8") as handle:
                value = handle.readline()
        return value.rstrip("\r\n")
    env_name = args.password_env
    value = os.environ.get(env_name, "")
    if not value:
        raise SystemExit(
            f"未找到密码：请设置环境变量 {env_name}，或使用 --password-file"
        )
    return value


def _print(value, as_json: bool) -> None:
    if as_json:
        print(json.dumps(value, ensure_ascii=False, indent=2))
        return
    print(json.dumps(value, ensure_ascii=False, indent=2))


async def _run(args) -> int:
    client = FnOSClient(args.url, insecure=args.insecure)
    try:
        await client.connect()
        if args.command == "probe":
            pub = await client.fetch_public_key()
            _print(
                {
                    "reachable": True,
                    "si": "<set>" if client.si else "",
                    "public_key": "<set>" if pub.get("pub") else "",
                },
                args.json,
            )
            return 0
        password = _read_password(args)
        result = await client.login(
            args.user,
            password,
            device_name=args.device_name,
            device_type=args.device_type,
            stay=not args.no_stay,
        )
        if args.command == "login":
            _print(result.summary(), args.json)
            return 0
        if args.command == "rpc":
            params = json.loads(args.params) if args.params else None
            if params is not None and not isinstance(params, dict):
                raise SystemExit("--params 必须是 JSON 对象")
            response = await client.request(args.method, params)
            _print(response, args.json)
            return 0
        raise SystemExit(f"未知命令: {args.command}")
    except TwoFactorRequired as exc:
        _print({"two_factor_required": True, "ticket": exc.ticket}, args.json)
        return 3
    except LoginError as exc:
        _print(
            {"login_failed": True, "errno": exc.errno, "errmsg": exc.errmsg},
            args.json,
        )
        return 2
    except (FnOSError, OSError) as exc:
        _print({"error": str(exc)}, args.json)
        return 2
    finally:
        await client.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fnos-client",
        description="标准化 fnOS 真实登录与 JSON-RPC 测试工具（仅使用 Python 标准库）",
    )
    parser.add_argument("--url", default=os.environ.get("FNOS_URL", "http://127.0.0.1:5666"))
    parser.add_argument("--user", default=os.environ.get("FNOS_USER", ""))
    parser.add_argument(
        "--password-env",
        default="FNOS_PASSWORD",
        help="保存密码的环境变量名（默认 FNOS_PASSWORD）",
    )
    parser.add_argument("--password-file", help="从文件读取密码（首行），- 表示标准输入")
    parser.add_argument("--insecure", action="store_true", help="接受自签名 HTTPS 证书")
    parser.add_argument("--device-name", default="fnos-container-test")
    parser.add_argument("--device-type", type=int, default=1)
    parser.add_argument("--no-stay", action="store_true", help="不申请长期登录")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("login", help="登录并输出脱敏摘要")
    sub.add_parser("probe", help="只检查 RSA 公钥与 si，不登录")
    rpc = sub.add_parser("rpc", help="登录后调用一个 JSON-RPC 方法")
    rpc.add_argument("method")
    rpc.add_argument("--params", help="JSON 对象参数")
    return parser


def main(argv: Optional[list] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command != "probe" and not args.user:
        parser.error("登录/调用 RPC 需要 --user 或 FNOS_USER")
    return asyncio.run(_run(args))


if __name__ == "__main__":
    sys.exit(main())