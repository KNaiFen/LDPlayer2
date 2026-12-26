#!/usr/bin/env python3
"""Export a zero-dependency offline single-file HTML script configurator synced with ui.json or .xsp."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ldplayer2_core.script_config import (  # noqa: E402
    decode_ui_json_bytes,
    extract_ui_json_from_xsp_path,
    parse_script_ui_schema,
    render_standalone_configurator_html,
    resolve_script_ui_schema,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="导出离线单文件 HTML 脚本配置器")
    parser.add_argument("--source", type=Path, default=None, help="可选：指定 ui.json 或 .xsp 文件路径")
    parser.add_argument(
        "--output",
        type=Path,
        default=ROOT / "data" / "script_configurator_offline.html",
        help="输出 HTML 文件路径",
    )
    args = parser.parse_args(argv)
    if args.source is not None:
        source = args.source.resolve()
        if source.suffix.lower() == ".xsp":
            raw_ui = extract_ui_json_from_xsp_path(source)
            schema = parse_script_ui_schema(raw_ui, source_kind="xsp_file", source_label=source.name)
        else:
            raw_ui = decode_ui_json_bytes(source.read_bytes())
            schema = parse_script_ui_schema(raw_ui, source_kind="ui_json_file", source_label=source.name)
    else:
        schema = resolve_script_ui_schema()
    html = render_standalone_configurator_html(schema)
    output = args.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(html, encoding="utf-8")
    print(f"Exported standalone configurator ({schema.get('version') or 'synced'}, {len(schema['controls'])} controls) -> {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
