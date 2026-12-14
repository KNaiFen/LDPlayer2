from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PROJECT_ROOT), str(PROJECT_ROOT / "tests")]

from testdata.generator import PRESETS, generate_testdata, verify_dataset
from testdata.profile import DEFAULT_PROD_ROOT, DEFAULT_PROFILE_PATH, extract_production_profile
from testdata.prod_sync import sync_production_data


def _image_size(value: str) -> tuple[int, int]:
    try:
        width, height = value.lower().split("x", 1)
        parsed = (int(width), int(height))
    except (ValueError, TypeError) as exc:
        raise argparse.ArgumentTypeError("image size must be WxH, for example 640x360") from exc
    if min(parsed) < 1:
        raise argparse.ArgumentTypeError("image dimensions must be positive")
    return parsed


def _anchor(value: str) -> datetime:
    try:
        return datetime.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("anchor time must be ISO format, for example 2026-12-14T12:00:00") from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成隔离测试数据或只读同步脱敏生产数据")
    commands = parser.add_subparsers(dest="command", required=True)

    extract = commands.add_parser("extract-profile", help="只读提取脱敏生产画像")
    extract.add_argument("--prod-root", type=Path, default=DEFAULT_PROD_ROOT)
    extract.add_argument("--output", type=Path, default=DEFAULT_PROFILE_PATH)

    generate = commands.add_parser("generate", help="生成确定性假数据")
    generate.add_argument("--preset", choices=sorted(PRESETS), default="prod-like")
    generate.add_argument("--target", type=Path, default=Path("."))
    generate.add_argument("--seed", type=int, default=20261214)
    generate.add_argument("--days", type=int)
    generate.add_argument("--nodes", type=int)
    generate.add_argument("--previews-per-node", type=int)
    generate.add_argument("--multi-core", action="store_true")
    generate.add_argument("--runtime-state", choices=("paused", "stopped", "none"), default="paused")
    generate.add_argument("--image-size", type=_image_size)
    generate.add_argument("--anchor-time", type=_anchor)
    generate.add_argument("--force", action="store_true")

    sync = commands.add_parser("sync-prod", help="只读复制并脱敏生产数据")
    sync.add_argument("--prod-root", type=Path, default=DEFAULT_PROD_ROOT)
    sync.add_argument("--target", type=Path, default=Path("."))
    sync.add_argument("--preview-mode", choices=("balanced", "latest-only", "full"), default="balanced")
    sync.add_argument("--max-history-per-node", type=int, default=16)
    sync.add_argument("--anonymize-names", action="store_true")
    sync.add_argument("--force", action="store_true")

    verify = commands.add_parser("verify-dataset", help="通过真实存储契约校验数据集")
    verify.add_argument("--target", type=Path, default=Path("."))

    args = parser.parse_args(argv)
    if args.command == "extract-profile":
        profile = extract_production_profile(args.prod_root, output_path=args.output)
        result = {"output": str(args.output.resolve()), "cores": len(profile["cores"]), "nodes": len(profile["nodes"])}
    elif args.command == "generate":
        result = generate_testdata(
            args.target, preset=args.preset, seed=args.seed, days=args.days, node_count=args.nodes,
            previews_per_node=args.previews_per_node, multi_core=args.multi_core,
            runtime_state=args.runtime_state, image_size=args.image_size,
            anchor_time=args.anchor_time, allow_overwrite=args.force,
        )
    elif args.command == "sync-prod":
        result = sync_production_data(
            args.prod_root, args.target, preview_mode=args.preview_mode,
            max_history_per_node=args.max_history_per_node, anonymize_names=args.anonymize_names,
            allow_overwrite=args.force,
        )
    else:
        result = verify_dataset(args.target)
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return 0 if result.get("ok", True) else 1


if __name__ == "__main__":
    raise SystemExit(main())
