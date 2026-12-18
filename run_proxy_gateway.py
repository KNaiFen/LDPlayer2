import argparse
import asyncio
import logging
from pathlib import Path

from ss2socks5.gateway import ProxyGateway, RESTART_EXIT_CODE, send_gateway_control_request


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the per-Core Shadowsocks proxy gateway.")
    parser.add_argument("--core-id", required=True)
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--log-file", type=Path)
    parser.add_argument("--log-level", type=str.upper, choices=("DEBUG", "INFO", "WARNING", "ERROR"), default="INFO")
    args = parser.parse_args()
    if args.data_dir is None and (
        args.core_id in ("", ".", "..") or any(c in args.core_id for c in "/\\:")
    ):
        parser.error("--core-id must be a directory name when --data-dir is omitted")
    handlers = [logging.StreamHandler()]
    if args.log_file is not None:
        args.log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(args.log_file, encoding="utf-8"))
    logging.basicConfig(level=args.log_level, handlers=handlers, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    gateway = ProxyGateway(args.core_id, args.data_dir or Path("data/proxy") / args.core_id)
    return asyncio.run(gateway.run())


if __name__ == "__main__":
    raise SystemExit(main())
