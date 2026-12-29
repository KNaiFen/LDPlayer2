"""Script UI schema synchronization, save_*.dat serialization, and standalone offline HTML configurator."""

from __future__ import annotations

from hashlib import sha256
import io
import json
from pathlib import Path
import re
import stat
from typing import Any
import zipfile

XSP_HEADER = b"xsp\x00000\x00"
ZIP_MAX_ENTRIES = 20_000
ZIP_MAX_UI_BYTES = 4 * 1024 * 1024
DEFAULT_CONFIG_FILENAME = "save_超进化物语.dat"
CONFIG_FILENAME_RE = re.compile(r"^[^/\\\x00-\x1f\x7f]{1,160}$")
SUPPORTED_INPUT_TYPES = frozenset({"ComboBox", "Edit", "RadioGroup", "CheckBoxGroup"})
VERSION_RE = re.compile(r"当前版本[：:]\s*([0-9A-Za-z._-]+)")


class ScriptConfigError(ValueError):
    def __init__(self, code: str, message: str, status_code: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def validate_config_filename(name: str) -> str:
    value = str(name or "").strip()
    if (
        not value
        or ".." in value
        or not CONFIG_FILENAME_RE.fullmatch(value)
        or value.startswith(".")
    ):
        raise ScriptConfigError("invalid_config_filename", "脚本存档文件名无效")
    return value


def extract_ui_json_from_xsp_bytes(raw: bytes) -> dict[str, Any]:
    if len(raw) <= len(XSP_HEADER) or not raw.startswith(XSP_HEADER):
        raise ScriptConfigError("xsp_ui_invalid", "XSP 文件头无效，无法提取 ui.json")
    stream = io.BytesIO(raw[len(XSP_HEADER):])
    try:
        with zipfile.ZipFile(stream) as archive:
            entries = archive.infolist()
            if len(entries) > ZIP_MAX_ENTRIES:
                raise ScriptConfigError("xsp_ui_invalid", "XSP 归档条目超出安全上限")
            target = next(
                (
                    entry
                    for entry in entries
                    if entry.filename in ("ui/ui.json", "ui.json")
                    and not (entry.flag_bits & 1)
                    and not stat.S_ISLNK(entry.external_attr >> 16)
                ),
                None,
            )
            if target is None:
                raise ScriptConfigError("xsp_ui_missing", "XSP 包内未找到 ui/ui.json")
            if target.file_size > ZIP_MAX_UI_BYTES:
                raise ScriptConfigError("xsp_ui_invalid", "ui/ui.json 超出安全大小上限")
            data = archive.read(target)
    except ScriptConfigError:
        raise
    except (zipfile.BadZipFile, OSError, KeyError, RuntimeError) as error:
        raise ScriptConfigError("xsp_ui_invalid", f"无法解析 XSP 包内的 ui/ui.json：{type(error).__name__}") from error
    return decode_ui_json_bytes(data)


def extract_ui_json_from_xsp_path(path: Path) -> dict[str, Any]:
    return extract_ui_json_from_xsp_bytes(Path(path).read_bytes())


def decode_ui_json_bytes(data: bytes) -> dict[str, Any]:
    if not data or len(data) > ZIP_MAX_UI_BYTES:
        raise ScriptConfigError("script_ui_invalid", "ui.json 为空或超出大小上限")
    try:
        parsed = json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError) as error:
        raise ScriptConfigError("script_ui_invalid", "ui.json 不是合法的 UTF-8 JSON") from error
    if not isinstance(parsed, dict) or not isinstance(parsed.get("views"), list):
        raise ScriptConfigError("script_ui_invalid", "ui.json 缺少有效的 views 数组")
    return parsed


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _initial_value(widget_type: str, node: dict[str, Any], options: list[str]) -> str:
    if widget_type == "Edit":
        raw = node.get("text")
        return str(raw) if raw is not None else ""
    if widget_type == "CheckBoxGroup":
        raw = str(node.get("select") or "")
        picked = sorted({
            int(tok)
            for tok in raw.split("@")
            if tok.strip().isdigit() and 0 <= int(tok) < len(options)
        })
        return "@".join(str(idx) for idx in picked)
    raw_sel = str(node.get("select") if node.get("select") is not None else "0").strip()
    idx = int(raw_sel) if raw_sel.isdigit() else 0
    if widget_type == "ComboBox":
        return str(idx if 0 <= idx < len(options) else 0)
    if widget_type == "RadioGroup":
        return str(idx) if 0 <= idx < len(options) else ""
    return raw_sel


def parse_script_ui_schema(
    raw_ui: dict[str, Any],
    *,
    source_kind: str = "bundled",
    source_label: str = "内置默认基线",
    artifact_id: str | None = None,
) -> dict[str, Any]:
    if not isinstance(raw_ui, dict) or not isinstance(raw_ui.get("views"), list):
        raise ScriptConfigError("script_ui_invalid", "ui.json 缺少顶层 views 列表")
    config_file = validate_config_filename(str(raw_ui.get("config") or DEFAULT_CONFIG_FILENAME))
    version: str | None = None
    changelog_preview: list[str] = []
    pages: list[dict[str, Any]] = []
    controls: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    def walk_views(views: list[Any], page_index: int, page_title: str, page_controls: list[dict[str, Any]]) -> None:
        nonlocal version
        prev_label = ""
        for entry in views:
            if not isinstance(entry, dict):
                continue
            wtype = str(entry.get("type") or "")
            if wtype == "Label":
                text = str(entry.get("text") or "").strip()
                if text:
                    prev_label = text
                    if version is None and (m := VERSION_RE.search(text)):
                        version = m.group(1)
                    if page_title == "更新记录" and len(changelog_preview) < 8:
                        changelog_preview.append(text)
            elif wtype in SUPPORTED_INPUT_TYPES:
                wid = str(entry.get("id") or "").strip()
                if wid and wid not in seen_ids:
                    seen_ids.add(wid)
                    options = [item.strip() for item in str(entry.get("list") or "").split(",")] if entry.get("list") else []
                    raw_search_keys = str(entry.get("search_keys") or "").strip()
                    search_keys = [item.strip() for item in raw_search_keys.split(",")] if raw_search_keys else []
                    raw_text = str(entry.get("text") or "").strip()
                    if wtype == "Edit":
                        label = prev_label or wid
                    else:
                        label = raw_text or prev_label or wid
                    default_value = _initial_value(wtype, entry, options)
                    control = {
                        "id": wid,
                        "type": wtype,
                        "label": label,
                        "page_index": page_index,
                        "page_title": page_title,
                        "options": options,
                        "default_value": default_value,
                        "prompt": str(entry.get("prompt") or "").strip() or None,
                        "searchable": bool(entry.get("searchable")),
                        "search_keys": search_keys,
                    }
                    controls.append(control)
                    page_controls.append(control)
            nested = entry.get("views")
            if isinstance(nested, list):
                walk_views(nested, page_index, page_title, page_controls)

    raw_views = raw_ui["views"]
    has_pages = any(isinstance(item, dict) and item.get("type") == "Page" for item in raw_views)
    if has_pages:
        for page_index, page in enumerate(raw_views):
            if not isinstance(page, dict) or page.get("type") != "Page":
                continue
            page_title = str(page.get("text") or f"页签 {page_index + 1}").strip()
            page_controls: list[dict[str, Any]] = []
            walk_views(page.get("views") if isinstance(page.get("views"), list) else [], page_index, page_title, page_controls)
            if page_controls:
                pages.append({
                    "index": page_index,
                    "key": f"page_{page_index}",
                    "title": page_title,
                    "control_ids": [c["id"] for c in page_controls],
                    "control_count": len(page_controls),
                })
    else:
        page_controls = []
        walk_views(raw_views, 0, "常规设置", page_controls)
        if page_controls:
            pages.append({
                "index": 0,
                "key": "page_0",
                "title": "常规设置",
                "control_ids": [c["id"] for c in page_controls],
                "control_count": len(page_controls),
            })

    if not controls:
        raise ScriptConfigError("script_ui_empty", "ui.json 未包含任何可配置控件")

    schema_digest = sha256(
        _canonical_json({
            "config_file": config_file,
            "controls": [
                {
                    "id": c["id"],
                    "type": c["type"],
                    "options": c["options"],
                    "default_value": c["default_value"],
                }
                for c in controls
            ],
        }).encode("utf-8")
    ).hexdigest()

    return {
        "schema_version": 1,
        "config_file": config_file,
        "version": version,
        "ui_sha256": schema_digest,
        "source": {
            "kind": source_kind,
            "label": source_label,
            "artifact_id": artifact_id,
        },
        "changelog_preview": changelog_preview,
        "pages": pages,
        "controls": controls,
        "defaults": {c["id"]: c["default_value"] for c in controls},
    }


def normalize_control_value(control: dict[str, Any], raw_value: Any) -> str:
    wtype = control["type"]
    options: list[str] = control.get("options") or []
    default_value = str(control.get("default_value") or "")
    text = default_value if raw_value is None else str(raw_value)
    if wtype == "ComboBox":
        text = text.strip()
        if text.isdigit():
            idx = int(text)
            if 0 <= idx < len(options):
                return str(idx)
        return default_value if (default_value.isdigit() and 0 <= int(default_value) < len(options)) else "0"
    if wtype == "RadioGroup":
        text = text.strip()
        if text.isdigit() and 0 <= int(text) < len(options):
            return str(int(text))
        return default_value
    if wtype == "CheckBoxGroup":
        picked = sorted({
            int(tok)
            for tok in text.split("@")
            if tok.strip().isdigit() and 0 <= int(tok) < len(options)
        })
        return "@".join(str(idx) for idx in picked)
    return text


class _SavedDatValues(dict[str, str]):
    """Normalized editor values carrying the original entries for merge writes."""

    def __init__(self, defaults: dict[str, str], entries: list[Any]):
        super().__init__(defaults)
        self.entries = entries


def saved_dat_to_values(schema: dict[str, Any], raw_bytes: bytes | str) -> tuple[dict[str, str], list[str]]:
    controls = schema["controls"]
    by_id = {c["id"]: c for c in controls}
    try:
        text = raw_bytes.decode("utf-8-sig") if isinstance(raw_bytes, (bytes, bytearray)) else raw_bytes.removeprefix("\ufeff")
        if not text.strip():
            raise ScriptConfigError("script_config_unreadable", "客机存档文件为空，无法局部合并", 409)
        parsed = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ScriptConfigError("script_config_unreadable", "客机存档 JSON 无法解析，无法局部合并", 409) from error
    if not isinstance(parsed, list):
        raise ScriptConfigError("script_config_unreadable", "客机存档格式不是数组，无法局部合并", 409)
    values = _SavedDatValues({c["id"]: c["default_value"] for c in controls}, parsed)
    has_valid_entry = False
    for entry in parsed:
        if not isinstance(entry, dict):
            continue
        wid = entry.get("id")
        val = entry.get("value")
        if not isinstance(wid, str) or val is None or isinstance(val, (dict, list)):
            continue
        control = by_id.get(wid)
        if control is None:
            continue
        values[wid] = normalize_control_value(control, val)
        has_valid_entry = True
    if not has_valid_entry:
        raise ScriptConfigError("script_config_unreadable", "客机存档没有有效字段，无法局部合并", 409)
    return values, []


def serialize_saved_dat(
    controls: list[dict[str, Any]],
    values: dict[str, Any],
    *,
    base_values: dict[str, str] | None = None,
    merge_ids: list[str] | set[str] | None = None,
) -> tuple[bytes, dict[str, str], int]:
    """Serialize UI values into XX_Executor save_*.dat JSON bytes (UiResultCollector compatible)."""
    merge_set = set(merge_ids) if merge_ids is not None else None
    merged: dict[str, str] = {}
    entries: list[Any] = []
    updated_count = 0

    for control in controls:
        wid = control["id"]
        wtype = control["type"]
        fallback = (base_values or {}).get(wid, control["default_value"])
        update = wid in values and (merge_set is None or wid in merge_set)
        if update:
            normalized = normalize_control_value(control, values[wid])
            updated_count += 1
        else:
            normalized = normalize_control_value(control, fallback)
        merged[wid] = normalized
        if merge_set is not None and isinstance(base_values, _SavedDatValues) and not update:
            continue
        if wtype == "ComboBox":
            stored: Any = int(normalized) if normalized.isdigit() else 0
        elif wtype == "CheckBoxGroup":
            stored = "" if not normalized else f"{normalized}@"
        else:
            stored = normalized
        entries.append({"id": wid, "value": stored})

    if merge_set is not None and isinstance(base_values, _SavedDatValues):
        updates = {entry["id"]: entry for entry in entries}
        replaced = set()
        entries = []
        for entry in base_values.entries:
            wid = entry.get("id") if isinstance(entry, dict) else None
            if isinstance(wid, str) and wid in updates:
                if wid not in replaced:
                    entries.append({**entry, "value": updates[wid]["value"]})
                    replaced.add(wid)
            else:
                entries.append(entry)
        entries.extend(entry for wid, entry in updates.items() if wid not in replaced)

    payload = json.dumps(entries, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return payload, merged, updated_count


def _sibling_script_ui_path() -> Path | None:
    repo_root = Path(__file__).resolve().parent.parent
    candidate = repo_root.parent / "Super_Evolution_Script" / "ui" / "ui.json"
    return candidate if candidate.is_file() else None


def _bundled_script_ui_path() -> Path:
    return Path(__file__).resolve().parent / "assets" / "default_script_ui.json"


def resolve_script_ui_schema(
    artifact_library: Any = None,
    *,
    artifact_id: str | None = None,
) -> dict[str, Any]:
    """Resolve authoritative script UI schema: specified XSP -> latest XSP artifact -> sibling repo -> bundled baseline."""
    sources: list[dict[str, Any]] = []
    xsp_artifacts: list[dict[str, Any]] = []
    if artifact_library is not None and getattr(artifact_library, "store", None) is not None:
        all_artifacts = artifact_library.store.list_artifacts()
        xsp_artifacts = [item for item in all_artifacts if item.get("kind") == "xsp"]
        for item in xsp_artifacts:
            sources.append({
                "kind": "xsp_artifact",
                "artifact_id": item["id"],
                "label": f"{item.get('display_name') or item['filename']}（{item['filename']}）",
                "uploaded_at": item.get("uploaded_at"),
                "sha256": item.get("sha256"),
            })

    sibling = _sibling_script_ui_path()
    if sibling is not None:
        sources.append({
            "kind": "workspace_sibling",
            "artifact_id": None,
            "label": "工作区 Super_Evolution_Script/ui/ui.json",
            "uploaded_at": None,
            "sha256": None,
        })
    sources.append({
        "kind": "bundled",
        "artifact_id": None,
        "label": "内置默认基线",
        "uploaded_at": None,
        "sha256": None,
    })

    if artifact_id:
        match = next((item for item in xsp_artifacts if item["id"] == artifact_id), None)
        if match is None:
            raise ScriptConfigError("artifact_not_found", "指定的 .xsp 脚本物料不存在", 404)
        blob = artifact_library.blobs / match["sha256"]
        if not blob.is_file():
            raise ScriptConfigError("artifact_blob_missing", "指定的 .xsp 物料文件缺失", 503)
        raw_ui = extract_ui_json_from_xsp_path(blob)
        schema = parse_script_ui_schema(
            raw_ui,
            source_kind="xsp_artifact",
            source_label=match.get("display_name") or match["filename"],
            artifact_id=match["id"],
        )
        schema["available_sources"] = sources
        return schema

    for item in xsp_artifacts:
        blob = artifact_library.blobs / item["sha256"]
        if not blob.is_file():
            continue
        try:
            raw_ui = extract_ui_json_from_xsp_path(blob)
            schema = parse_script_ui_schema(
                raw_ui,
                source_kind="xsp_artifact",
                source_label=item.get("display_name") or item["filename"],
                artifact_id=item["id"],
            )
            schema["available_sources"] = sources
            return schema
        except ScriptConfigError:
            continue

    if sibling is not None:
        raw_ui = decode_ui_json_bytes(sibling.read_bytes())
        schema = parse_script_ui_schema(
            raw_ui,
            source_kind="workspace_sibling",
            source_label="工作区 Super_Evolution_Script/ui/ui.json",
        )
        schema["available_sources"] = sources
        return schema

    bundled = _bundled_script_ui_path()
    raw_ui = decode_ui_json_bytes(bundled.read_bytes())
    schema = parse_script_ui_schema(
        raw_ui,
        source_kind="bundled",
        source_label="内置默认基线",
    )
    schema["available_sources"] = sources
    return schema


def render_standalone_configurator_html(schema: dict[str, Any]) -> str:
    """Render a zero-dependency, offline single-file HTML configurator embedding the synced script UI schema."""
    embedded = {
        "schema_version": schema.get("schema_version", 1),
        "config_file": schema["config_file"],
        "version": schema.get("version"),
        "ui_sha256": schema["ui_sha256"],
        "source": schema.get("source"),
        "pages": schema["pages"],
        "controls": schema["controls"],
        "defaults": schema["defaults"],
    }
    schema_json = json.dumps(embedded, ensure_ascii=False).replace("</", "<\\/")
    version_badge = embedded.get("version") or "已同步"
    return _STANDALONE_HTML_TEMPLATE.replace("__EMBEDDED_SCHEMA_JSON__", schema_json).replace("__SCRIPT_VERSION__", str(version_badge))


_STANDALONE_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN" data-theme="light">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>超进化物语 · 离线脚本与账号配置器 (__SCRIPT_VERSION__)</title>
<style>
:root {
  --bg: #f3f2ee;
  --panel: #faf9f6;
  --surface: #ffffff;
  --fg: #18181b;
  --muted: #62626a;
  --line: #dfddd6;
  --line-strong: #c8c5bc;
  --accent: #ea580c;
  --accent-soft: rgba(234, 88, 12, 0.11);
  --danger: #b91c1c;
  --ok: #15803d;
  --radius: 6px;
  --font-sans: "Segoe UI", "PingFang SC", "Microsoft YaHei", system-ui, -apple-system, sans-serif;
  --font-mono: ui-monospace, "Cascadia Code", Consolas, monospace;
}
[data-theme="dark"] {
  --bg: #141416;
  --panel: #1b1b1f;
  --surface: #222227;
  --fg: #f1f1f3;
  --muted: #9c9ca6;
  --line: #2d2d34;
  --line-strong: #41414b;
  --accent: #f97316;
  --accent-soft: rgba(249, 115, 22, 0.16);
  --danger: #f87171;
  --ok: #4ade80;
}
* { box-sizing: border-box; }
html, body { margin: 0; padding: 0; background: var(--bg); color: var(--fg); font-family: var(--font-sans); font-size: 13.5px; line-height: 1.5; }
button, input, select { font: inherit; color: inherit; }
.mono { font-family: var(--font-mono); font-variant-numeric: tabular-nums; }
.topbar {
  position: sticky; top: 0; z-index: 20; display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
  gap: 10px; padding: 10px 18px; background: color-mix(in srgb, var(--panel) 88%, transparent);
  backdrop-filter: blur(12px); border-bottom: 1px solid var(--line);
}
.brand { display: flex; align-items: center; gap: 10px; min-width: 0; }
.brand h1 { margin: 0; font-size: 15px; font-weight: 700; letter-spacing: -0.01em; white-space: nowrap; }
.badge { padding: 2px 7px; border: 1px solid var(--line-strong); border-radius: 999px; font-size: 11px; color: var(--muted); white-space: nowrap; }
.actions { display: flex; flex-wrap: wrap; align-items: center; gap: 7px; }
.btn {
  display: inline-flex; align-items: center; justify-content: center; gap: 5px; height: 31px; padding: 0 11px;
  border: 1px solid var(--line-strong); border-radius: var(--radius); background: var(--surface);
  font-size: 12.5px; font-weight: 600; cursor: pointer; white-space: nowrap; transition: border-color .15s, background .15s, transform .1s;
}
.btn:hover { border-color: var(--fg); }
.btn:active { transform: scale(.98); }
.btn.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
.btn.primary:hover { filter: brightness(1.06); }
.btn.danger { color: var(--danger); }
.btn.sm { height: 26px; padding: 0 8px; font-size: 11.5px; }
.layout { display: grid; grid-template-columns: 270px minmax(0, 1fr); min-height: calc(100vh - 54px); }
.sidebar { border-right: 1px solid var(--line); background: var(--panel); padding: 14px; display: flex; flex-direction: column; gap: 14px; }
.section-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.section-head h2 { margin: 0; font-size: 12px; text-transform: uppercase; letter-spacing: .04em; color: var(--muted); }
.profile-list { display: flex; flex-direction: column; gap: 6px; }
.profile-item {
  display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 8px 10px;
  border: 1px solid var(--line); border-radius: var(--radius); background: var(--surface); cursor: pointer; text-align: left;
}
.profile-item.active { border-color: var(--accent); background: var(--accent-soft); }
.profile-meta { min-width: 0; flex: 1; }
.profile-name { font-weight: 600; font-size: 13px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.profile-sub { font-size: 11px; color: var(--muted); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.main { padding: 16px 22px 48px; min-width: 0; display: flex; flex-direction: column; gap: 18px; }
.strip {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 190px), 1fr)); gap: 10px;
  padding-bottom: 16px; border-bottom: 1px solid var(--line);
}
.field { display: flex; flex-direction: column; gap: 4px; min-width: 0; }
.field label { font-size: 11.5px; font-weight: 600; color: var(--muted); }
.field input, .field select {
  height: 32px; padding: 0 9px; border: 1px solid var(--line-strong); border-radius: var(--radius);
  background: var(--surface); min-width: 0;
}
.field input:focus, .field select:focus { outline: 2px solid var(--accent-soft); border-color: var(--accent); }
.tabs { display: flex; flex-wrap: wrap; gap: 4px; border-bottom: 1px solid var(--line); padding-bottom: 10px; }
.tab {
  height: 30px; padding: 0 11px; border: 1px solid transparent; border-radius: var(--radius);
  background: transparent; color: var(--muted); font-size: 12.5px; font-weight: 600; cursor: pointer; white-space: nowrap;
}
.tab:hover { color: var(--fg); background: var(--surface); }
.tab.active { color: var(--fg); background: var(--surface); border-color: var(--line-strong); }
.tab .dot { display: inline-block; width: 6px; height: 6px; border-radius: 999px; background: var(--accent); margin-left: 5px; vertical-align: middle; }
.page-toolbar { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; }
.task-board { display: grid; grid-template-columns: minmax(0, 1.25fr) minmax(240px, 0.95fr); gap: 16px; align-items: start; }
.task-seq, .task-palette { display: flex; flex-direction: column; gap: 6px; }
.task-row {
  display: flex; align-items: center; gap: 8px; padding: 6px 9px; border: 1px solid var(--line);
  border-radius: var(--radius); background: var(--surface);
}
.task-idx { width: 24px; text-align: center; font-size: 11px; color: var(--muted); font-weight: 700; }
.task-name { flex: 1; min-width: 0; font-weight: 500; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.chip-grid { display: flex; flex-wrap: wrap; gap: 6px; }
.chip {
  padding: 5px 9px; border: 1px solid var(--line-strong); border-radius: var(--radius);
  background: var(--surface); font-size: 12px; cursor: pointer; white-space: nowrap;
}
.chip:hover { border-color: var(--accent); color: var(--accent); }
.switch-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(min(100%, 245px), 1fr)); gap: 8px; }
.switch-card {
  display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 9px 11px;
  border: 1px solid var(--line); border-radius: var(--radius); background: var(--surface); cursor: pointer;
}
.switch-card.on { border-color: var(--accent); background: var(--accent-soft); }
.switch-card.changed { box-shadow: inset 3px 0 0 var(--accent); }
.switch-title { font-size: 12.5px; font-weight: 600; min-width: 0; }
.switch-state { font-size: 11.5px; font-weight: 700; color: var(--muted); white-space: nowrap; }
.switch-card.on .switch-state { color: var(--accent); }
.formation-list { display: grid; grid-template-columns: repeat(auto-fill, minmax(min(100%, 330px), 1fr)); gap: 10px; }
.formation-row {
  display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 9px 11px;
  border: 1px solid var(--line); border-radius: var(--radius); background: var(--surface);
}
.seg { display: inline-flex; border: 1px solid var(--line-strong); border-radius: var(--radius); overflow: hidden; flex-shrink: 0; }
.seg button {
  border: 0; border-right: 1px solid var(--line); background: transparent; padding: 4px 9px;
  font-size: 12px; font-weight: 600; cursor: pointer; white-space: nowrap;
}
.seg button:last-child { border-right: 0; }
.seg button.active { background: var(--accent); color: #fff; }
.reinforce-wrap { display: grid; grid-template-columns: repeat(auto-fill, minmax(min(100%, 340px), 1fr)); gap: 12px; }
.reinforce-box { padding: 11px; border: 1px solid var(--line); border-radius: var(--radius); background: var(--surface); display: flex; flex-direction: column; gap: 8px; }
.rgrid { display: grid; grid-template-columns: repeat(7, minmax(0, 1fr)); gap: 4px; }
.rcell {
  height: 28px; border: 1px solid var(--line-strong); border-radius: 4px; background: var(--panel);
  font-size: 11px; font-weight: 600; cursor: pointer;
}
.rcell.active { background: var(--accent); border-color: var(--accent); color: #fff; }
.reinforce-groups { display: flex; flex-direction: column; gap: 18px; margin-top: 12px; }
.reinforce-group { display: flex; flex-direction: column; gap: 9px; padding-top: 14px; border-top: 1px solid var(--line); }
.reinforce-group:first-child { padding-top: 0; border-top: 0; }
.reinforce-group-head { display: flex; align-items: baseline; justify-content: space-between; gap: 8px; }
.reinforce-group-head h3 { margin: 0; font-size: 13px; font-weight: 700; letter-spacing: -0.01em; }
.reinforce-group-head span { font-size: 11.5px; color: var(--muted); }
.reinforce-slots { display: grid; grid-template-columns: repeat(auto-fill, minmax(min(100%, 196px), 1fr)); gap: 8px 10px; }
.rslot { display: flex; flex-direction: column; gap: 4px; min-width: 0; }
.rslot-label { display: flex; align-items: center; justify-content: space-between; gap: 6px; font-size: 11.5px; font-weight: 600; color: var(--muted); }
.sselect { position: relative; min-width: 0; }
.sselect-trigger {
  width: 100%; height: 32px; padding: 0 9px; display: flex; align-items: center; justify-content: space-between; gap: 6px;
  border: 1px solid var(--line-strong); border-radius: var(--radius); background: var(--surface);
  color: var(--fg); font-size: 12.5px; font-weight: 500; cursor: pointer; text-align: left;
  transition: border-color .14s, box-shadow .14s, background .14s;
}
.sselect-trigger:hover { border-color: var(--fg); }
.sselect-trigger.open { border-color: var(--accent); box-shadow: 0 0 0 2px var(--accent-soft); }
.sselect-trigger.changed { box-shadow: inset 3px 0 0 var(--accent); }
.sselect-trigger.changed.open { box-shadow: inset 3px 0 0 var(--accent), 0 0 0 2px var(--accent-soft); }
.sselect-val { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.sselect-val.is-auto { color: var(--muted); font-weight: 400; }
.sselect-caret { font-size: 10px; color: var(--muted); flex-shrink: 0; transition: transform .14s; }
.sselect-trigger.open .sselect-caret { transform: rotate(180deg); color: var(--accent); }
.sselect-pop {
  position: absolute; left: 0; right: 0; top: calc(100% + 4px); z-index: 60; min-width: 224px;
  border: 1px solid var(--line-strong); border-radius: var(--radius); background: var(--surface);
  box-shadow: 0 10px 28px rgba(0,0,0,.14); overflow: hidden;
}
.sselect-pop.is-up { top: auto; bottom: calc(100% + 4px); }
.sselect-search-bar {
  display: flex; align-items: center; gap: 6px; padding: 6px 8px;
  border-bottom: 1px solid var(--line); background: var(--panel);
}
.sselect-search {
  flex: 1; min-width: 0; height: 26px; padding: 0 6px; border: 1px solid var(--line-strong);
  border-radius: 4px; background: var(--surface); font-size: 12px; outline: none;
}
.sselect-search:focus { border-color: var(--accent); }
.sselect-clear {
  width: 22px; height: 22px; padding: 0; border: 0; border-radius: 4px;
  background: transparent; color: var(--muted); cursor: pointer; font-size: 13px; line-height: 1;
}
.sselect-clear:hover { color: var(--fg); background: var(--line); }
.sselect-count { font-size: 10.5px; color: var(--muted); white-space: nowrap; }
.sselect-list { max-height: 232px; overflow-y: auto; padding: 4px; }
.sselect-opt {
  width: 100%; display: flex; align-items: center; justify-content: space-between; gap: 8px;
  padding: 6px 8px; border: 0; border-radius: 4px; background: transparent;
  color: var(--fg); font-size: 12.5px; cursor: pointer; text-align: left;
}
.sselect-opt:hover, .sselect-opt.active { background: var(--accent-soft); }
.sselect-opt.selected { font-weight: 700; color: var(--accent); }
.sselect-opt-name { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.sselect-opt-hint { font-size: 11px; color: var(--muted); flex-shrink: 0; }
.sselect-empty { padding: 14px 10px; text-align: center; font-size: 12px; color: var(--muted); }
.spirit-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(min(100%, 240px), 1fr)); gap: 8px; }
.spirit-slot { padding: 8px 10px; border: 1px solid var(--line); border-radius: var(--radius); background: var(--surface); display: flex; flex-direction: column; gap: 6px; }
.toast {
  position: fixed; right: 18px; bottom: 18px; z-index: 40; padding: 9px 14px; border-radius: var(--radius);
  background: var(--fg); color: var(--bg); font-size: 12.5px; font-weight: 600; opacity: 0; pointer-events: none; transition: opacity .2s;
}
.toast.show { opacity: 1; }
.preset-list { display: flex; flex-direction: column; gap: 5px; }
.preset-row { display: flex; align-items: center; gap: 5px; }
.preset-row .btn { flex: 1; justify-content: flex-start; overflow: hidden; text-overflow: ellipsis; }
.notice { padding: 8px 11px; border-left: 3px solid var(--accent); background: var(--surface); border-radius: 0 var(--radius) var(--radius) 0; font-size: 12px; color: var(--muted); }
@media (max-width: 900px) {
  .layout { grid-template-columns: 1fr; }
  .sidebar { border-right: 0; border-bottom: 1px solid var(--line); }
  .task-board { grid-template-columns: 1fr; }
}
</style>
</head>
<body>
<header class="topbar">
  <div class="brand">
    <h1>超进化物语 · 脚本配置器</h1>
    <span id="schemaBadge" class="badge mono"></span>
  </div>
  <div class="actions">
    <input id="importJsonInput" type="file" accept=".json,application/json" hidden />
    <input id="importSchemaInput" type="file" accept=".json,application/json" hidden />
    <button class="btn" id="btnImportJson" type="button">导入配置 JSON</button>
    <button class="btn" id="btnImportSchema" type="button">更新 ui.json</button>
    <button class="btn" id="btnTheme" type="button">深浅主题</button>
    <button class="btn primary" id="btnExportJson" type="button">导出配置 JSON</button>
  </div>
</header>

<div class="layout">
  <aside class="sidebar">
    <div class="section-head">
      <h2>账号与方案 (<span id="profileCount" class="mono">1</span>)</h2>
      <button class="btn sm" id="btnAddProfile" type="button">+ 新增</button>
    </div>
    <div id="profileList" class="profile-list"></div>
    <div style="display:flex;gap:6px;">
      <button class="btn sm" id="btnDupProfile" type="button" style="flex:1;">复制当前</button>
      <button class="btn sm danger" id="btnDelProfile" type="button">删除</button>
    </div>

    <div class="section-head" style="margin-top:6px;">
      <h2>本地预设模板</h2>
    </div>
    <div style="display:flex;gap:6px;">
      <input id="inPresetName" type="text" placeholder="新预设名称" style="flex:1;min-width:0;height:26px;padding:0 8px;border:1px solid var(--line-strong);border-radius:var(--radius);background:var(--surface);font-size:12px;" />
      <button class="btn sm" id="btnSavePreset" type="button">保存</button>
    </div>
    <div id="presetList" class="preset-list"></div>
    <div class="notice">
      离线单文件运行，账号密码仅保存在你导出的本地 JSON 中，不会上传任何服务器。
    </div>
  </aside>

  <main class="main">
    <section class="strip" aria-label="账号与节点信息">
      <div class="field">
        <label for="inNodeName">节点名称 / 备注</label>
        <input id="inNodeName" type="text" placeholder="例如：大号1" />
      </div>
      <div class="field">
        <label for="inUsername">游戏账号（仅改配置可留空）</label>
        <input id="inUsername" type="text" autocomplete="off" placeholder="留空表示仅导出挂机配置" />
      </div>
      <div class="field">
        <label for="inPassword">游戏密码（仅改配置可留空）</label>
        <input id="inPassword" type="password" autocomplete="new-password" placeholder="留空表示不自动登号" />
      </div>
      <div class="field">
        <label for="inPlanId">期望运行计划 ID（可选）</label>
        <input id="inPlanId" type="text" placeholder="留空用 LDP 默认计划" />
      </div>
    </section>

    <nav id="pageTabs" class="tabs" aria-label="脚本配置页签"></nav>
    <div id="pageContent"></div>
  </main>
</div>

<div id="toast" class="toast" role="status" aria-live="polite"></div>

<script>
(() => {
  let schema = __EMBEDDED_SCHEMA_JSON__;
  const TASK_IDS = ["dygrw","degrw","dsangrw","dsigrw","dwgrw","dlgrw","dqgrw","dbgrw","djgrw","dshigrw","dsygrw","dsegrw","dssgrw","dssigrw","dswgrw","dslgrw","dsqgrw","dsbgrw","dsjgrw","desgrw"];
  const PRESET_KEY = "ldp_offline_script_presets_v1";
  const THEME_KEY = "ldp_offline_script_theme_v1";

  const makeProfile = (idx, baseValues) => ({
    id: "p_" + Date.now() + "_" + Math.random().toString(36).slice(2, 6),
    node_name: "节点 " + idx,
    plan_id: "",
    automation_enabled: false,
    account: { username: "", password: "" },
    script_ui: { ...schema.defaults, ...(baseValues || {}) },
  });

  let profiles = [makeProfile(1)];
  let activeProfileIdx = 0;
  let activePageKey = schema.pages[0]?.key || "";
  let toastTimer = null;

  const $ = (id) => document.getElementById(id);
  const current = () => profiles[activeProfileIdx];
  const controlById = () => Object.fromEntries(schema.controls.map((c) => [c.id, c]));

  function showToast(msg) {
    const el = $("toast");
    el.textContent = msg;
    el.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove("show"), 2600);
  }

  function isPositiveIndex(options) {
    if (options.length !== 2) return null;
    const [a, b] = options;
    if (a === "开启" && b === "关闭") return 0;
    if (a === "挑战" && b === "不挑战") return 0;
    if (a === "不买" && b === "买") return 1;
    if (a === "否" && b === "是") return 1;
    if (a.startsWith("关闭") && b.startsWith("开启")) return 1;
    return null;
  }

  function isFormation(control) {
    return control.type === "ComboBox" && control.options.length === 5 && control.options[0].includes("号阵");
  }

  function isLegacyPosReinforcement(control) {
    return control.type === "ComboBox" && control.options.length >= 14 && (control.options[0] || "").includes("排第");
  }

  function isReinforcement(control) {
    if (control.type !== "ComboBox") return false;
    if (isLegacyPosReinforcement(control)) return true;
    return control.id === "yhyj"
      || control.id === "ehyj"
      || /^buluoyuanjun(?:yi|er|san|si|wu|\d+)haoui$/i.test(control.id)
      || /^aozhanyuanjun\d+ui$/i.test(control.id)
      || /^jixianyuanjun\d+ui$/i.test(control.id);
  }

  function filterSearchableOptions(options, searchKeys, query) {
    const q = String(query || "").trim().toLowerCase();
    if (!q) return options.map((_, idx) => idx);
    const tokens = q.split(/\s+/).filter(Boolean);
    const scored = [];
    for (let i = 0; i < options.length; i++) {
      const label = String(options[i] || "").toLowerCase();
      const rawKey = Array.isArray(searchKeys) && searchKeys[i] ? String(searchKeys[i]).toLowerCase() : "";
      const keyParts = rawKey ? rawKey.split("|").filter(Boolean) : [];
      let worstRank = 0;
      let matched = true;
      for (const tok of tokens) {
        let tokRank = 3;
        if (label === tok || keyParts.some((k) => k === tok)) tokRank = 0;
        else if (label.startsWith(tok) || keyParts.some((k) => k.startsWith(tok))) tokRank = 1;
        else if (label.includes(tok) || keyParts.some((k) => k.includes(tok))) tokRank = 2;
        if (tokRank === 3) { matched = false; break; }
        if (tokRank > worstRank) worstRank = tokRank;
      }
      if (matched) scored.push([worstRank, i]);
    }
    scored.sort((a, b) => a[0] - b[0] || a[1] - b[1]);
    return scored.map((pair) => pair[1]);
  }

  function primarySearchHint(searchKey) {
    if (!searchKey) return "";
    const first = String(searchKey).split("|")[0]?.trim() || "";
    return first === "auto" ? "" : first;
  }

  function groupReinforcements(controls) {
    const groups = [
      { key: "baozou", title: "普通暴走", items: [] },
      { key: "buluo", title: "部落 BOSS", items: [] },
      { key: "aozhan", title: "鏖战起源", items: [] },
      { key: "jixian", title: "极限暴走", items: [] },
      { key: "other", title: "其他援军", items: [] },
    ];
    for (const c of controls) {
      if (c.id === "yhyj" || c.id === "ehyj") groups[0].items.push(c);
      else if (c.id.startsWith("buluoyuanjun")) groups[1].items.push(c);
      else if (c.id.startsWith("aozhanyuanjun")) groups[2].items.push(c);
      else if (c.id.startsWith("jixianyuanjun")) groups[3].items.push(c);
      else groups[4].items.push(c);
    }
    return groups.filter((g) => g.items.length > 0);
  }

  function shortReinforceLabel(control, idx) {
    const stripped = String(control.label || "")
      .replace(/^(?:极限暴走|部落BOSS|部落|暴走|鏖战起源|鏖战)/, "")
      .trim();
    return stripped || `${idx + 1}号援军`;
  }

  let activeDropdownCleanup = null;
  function closeActiveDropdown() {
    if (typeof activeDropdownCleanup === "function") {
      const fn = activeDropdownCleanup;
      activeDropdownCleanup = null;
      fn();
    }
  }

  function createSearchableSelect(control, currentVal, onPick) {
    const curIdx = Number(currentVal);
    const changed = String(currentVal) !== String(control.default_value);
    const wrap = document.createElement("div");
    wrap.className = "sselect";

    const trigger = document.createElement("button");
    trigger.type = "button";
    trigger.className = `sselect-trigger${changed ? " changed" : ""}`;
    trigger.title = `${control.label}：${control.options[curIdx] ?? currentVal}`;
    const valSpan = document.createElement("span");
    valSpan.className = `sselect-val${curIdx === 0 && (control.options[0] || "").startsWith("自动") ? " is-auto" : ""}`;
    valSpan.textContent = control.options[curIdx] ?? String(currentVal);
    const caret = document.createElement("span");
    caret.className = "sselect-caret";
    caret.textContent = "▾";
    trigger.append(valSpan, caret);
    wrap.appendChild(trigger);

    let pop = null;
    function openPop() {
      if (pop) { closeActiveDropdown(); return; }
      closeActiveDropdown();
      pop = document.createElement("div");
      pop.className = "sselect-pop";
      const rect = trigger.getBoundingClientRect();
      if (window.innerHeight - rect.bottom < 290 && rect.top > 290) {
        pop.classList.add("is-up");
      }

      const bar = document.createElement("div");
      bar.className = "sselect-search-bar";
      const inp = document.createElement("input");
      inp.type = "text";
      inp.className = "sselect-search";
      inp.placeholder = "怪名或拼音首字母，如 gq / yk";
      const clearBtn = document.createElement("button");
      clearBtn.type = "button";
      clearBtn.className = "sselect-clear";
      clearBtn.textContent = "×";
      clearBtn.title = "清空搜索";
      clearBtn.style.visibility = "hidden";
      const countEl = document.createElement("span");
      countEl.className = "sselect-count mono";
      bar.append(inp, clearBtn, countEl);

      const listEl = document.createElement("div");
      listEl.className = "sselect-list";
      pop.append(bar, listEl);
      wrap.appendChild(pop);
      trigger.classList.add("open");

      let filtered = filterSearchableOptions(control.options, control.search_keys, "");
      let activePos = Math.max(0, filtered.indexOf(curIdx));

      function renderList() {
        listEl.innerHTML = "";
        countEl.textContent = `${filtered.length}/${control.options.length}`;
        clearBtn.style.visibility = inp.value ? "visible" : "hidden";
        if (!filtered.length) {
          const empty = document.createElement("div");
          empty.className = "sselect-empty";
          empty.textContent = "无匹配怪兽";
          listEl.appendChild(empty);
          return;
        }
        filtered.forEach((optIdx, pos) => {
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = `sselect-opt${optIdx === curIdx ? " selected" : ""}${pos === activePos ? " active" : ""}`;
          const nameEl = document.createElement("span");
          nameEl.className = "sselect-opt-name";
          nameEl.textContent = control.options[optIdx];
          btn.appendChild(nameEl);
          const hint = primarySearchHint(control.search_keys?.[optIdx]);
          if (hint) {
            const hEl = document.createElement("span");
            hEl.className = "sselect-opt-hint mono";
            hEl.textContent = optIdx === curIdx ? `✓ ${hint}` : hint;
            btn.appendChild(hEl);
          } else if (optIdx === curIdx) {
            const hEl = document.createElement("span");
            hEl.className = "sselect-opt-hint";
            hEl.textContent = "✓";
            btn.appendChild(hEl);
          }
          btn.onmouseenter = () => {
            activePos = pos;
            listEl.querySelectorAll(".sselect-opt.active").forEach((el) => el.classList.remove("active"));
            btn.classList.add("active");
          };
          btn.onclick = (ev) => {
            ev.stopPropagation();
            closeActiveDropdown();
            onPick(String(optIdx));
          };
          listEl.appendChild(btn);
        });
      }

      function scrollActiveIntoView() {
        const el = listEl.children[activePos];
        if (el && typeof el.scrollIntoView === "function") el.scrollIntoView({ block: "nearest" });
      }

      inp.oninput = () => {
        filtered = filterSearchableOptions(control.options, control.search_keys, inp.value);
        activePos = 0;
        renderList();
      };
      clearBtn.onclick = (ev) => {
        ev.stopPropagation();
        inp.value = "";
        filtered = filterSearchableOptions(control.options, control.search_keys, "");
        activePos = Math.max(0, filtered.indexOf(curIdx));
        renderList();
        inp.focus();
      };
      inp.onkeydown = (ev) => {
        if (ev.key === "ArrowDown") {
          ev.preventDefault();
          if (filtered.length) { activePos = (activePos + 1) % filtered.length; renderList(); scrollActiveIntoView(); }
        } else if (ev.key === "ArrowUp") {
          ev.preventDefault();
          if (filtered.length) { activePos = (activePos - 1 + filtered.length) % filtered.length; renderList(); scrollActiveIntoView(); }
        } else if (ev.key === "Enter") {
          ev.preventDefault();
          if (filtered.length && filtered[activePos] !== undefined) {
            const picked = filtered[activePos];
            closeActiveDropdown();
            onPick(String(picked));
          }
        } else if (ev.key === "Escape") {
          ev.preventDefault();
          closeActiveDropdown();
          trigger.focus();
        }
      };

      renderList();
      requestAnimationFrame(() => { inp.focus(); scrollActiveIntoView(); });

      const onDocDown = (ev) => {
        if (!wrap.contains(ev.target)) closeActiveDropdown();
      };
      document.addEventListener("pointerdown", onDocDown, true);
      activeDropdownCleanup = () => {
        document.removeEventListener("pointerdown", onDocDown, true);
        trigger.classList.remove("open");
        if (pop && pop.parentNode) pop.parentNode.removeChild(pop);
        pop = null;
      };
    }

    trigger.onclick = (ev) => { ev.stopPropagation(); openPop(); };
    return wrap;
  }

  function isSpiritSlot(control) {
    return control.type === "ComboBox" && control.id.startsWith("xsld") && control.options.length === 5;
  }

  function loadPresets() {
    try {
      const raw = JSON.parse(localStorage.getItem(PRESET_KEY) || "[]");
      return Array.isArray(raw) ? raw : [];
    } catch { return []; }
  }

  function savePresets(list) {
    try { localStorage.setItem(PRESET_KEY, JSON.stringify(list)); } catch {}
  }

  function renderHeader() {
    $("schemaBadge").textContent = `${schema.version || "已同步"} · ${schema.controls.length} 项`;
  }

  function renderProfiles() {
    $("profileCount").textContent = String(profiles.length);
    const list = $("profileList");
    list.innerHTML = "";
    profiles.forEach((p, idx) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "profile-item" + (idx === activeProfileIdx ? " active" : "");
      const changed = schema.controls.filter((c) => String(p.script_ui[c.id] ?? c.default_value) !== String(c.default_value)).length;
      const acct = p.account.username ? `账号 ${p.account.username}` : "仅挂机配置";
      btn.innerHTML = `<div class="profile-meta"><div class="profile-name"></div><div class="profile-sub mono"></div></div>`;
      btn.querySelector(".profile-name").textContent = p.node_name || `节点 ${idx + 1}`;
      btn.querySelector(".profile-sub").textContent = `${acct} · 已改 ${changed} 项`;
      btn.onclick = () => { activeProfileIdx = idx; renderAll(); };
      list.appendChild(btn);
    });
    const p = current();
    $("inNodeName").value = p.node_name || "";
    $("inUsername").value = p.account.username || "";
    $("inPassword").value = p.account.password || "";
    $("inPlanId").value = p.plan_id || "";
    $("btnDelProfile").disabled = profiles.length <= 1;
  }

  function renderPresets() {
    const host = $("presetList");
    const presets = loadPresets();
    host.innerHTML = "";
    if (!presets.length) {
      host.innerHTML = `<div style="font-size:12px;color:var(--muted)">暂无本地预设</div>`;
      return;
    }
    presets.forEach((preset, idx) => {
      const row = document.createElement("div");
      row.className = "preset-row";
      const apply = document.createElement("button");
      apply.type = "button";
      apply.className = "btn sm";
      apply.textContent = preset.name;
      apply.onclick = () => {
        current().script_ui = { ...schema.defaults, ...preset.values };
        renderAll();
        showToast("已套用预设：" + preset.name);
      };
      const del = document.createElement("button");
      del.type = "button";
      del.className = "btn sm danger";
      del.textContent = "删";
      del.onclick = () => {
        const next = loadPresets().filter((_, i) => i !== idx);
        savePresets(next);
        renderPresets();
      };
      row.append(apply, del);
      host.appendChild(row);
    });
  }

  function renderTabs() {
    const nav = $("pageTabs");
    nav.innerHTML = "";
    const p = current();
    schema.pages.forEach((page) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "tab" + (page.key === activePageKey ? " active" : "");
      const hasDiff = page.control_ids.some((id) => String(p.script_ui[id] ?? schema.defaults[id]) !== String(schema.defaults[id]));
      btn.textContent = page.title;
      if (hasDiff) {
        const dot = document.createElement("span");
        dot.className = "dot";
        btn.appendChild(dot);
      }
      btn.onclick = () => { activePageKey = page.key; renderTabs(); renderPage(); };
      nav.appendChild(btn);
    });
  }

  function renderSwitchCard(control, posIdx, parent) {
    const p = current();
    const val = String(p.script_ui[control.id] ?? control.default_value);
    const isOn = val === String(posIdx);
    const changed = val !== String(control.default_value);
    const card = document.createElement("button");
    card.type = "button";
    card.className = `switch-card${isOn ? " on" : ""}${changed ? " changed" : ""}`;
    card.innerHTML = `<span class="switch-title"></span><span class="switch-state"></span>`;
    card.querySelector(".switch-title").textContent = control.label;
    card.querySelector(".switch-state").textContent = control.options[Number(val)] ?? val;
    card.onclick = () => {
      p.script_ui[control.id] = isOn ? String(1 - posIdx) : String(posIdx);
      renderAll();
    };
    parent.appendChild(card);
  }

  function renderPage() {
    const host = $("pageContent");
    host.innerHTML = "";
    const page = schema.pages.find((pg) => pg.key === activePageKey) || schema.pages[0];
    if (!page) return;
    const byId = controlById();
    const controls = page.control_ids.map((id) => byId[id]).filter(Boolean);
    const p = current();

    const toolbar = document.createElement("div");
    toolbar.className = "page-toolbar";
    const title = document.createElement("strong");
    title.textContent = `${page.title}（${controls.length} 项）`;
    const btns = document.createElement("div");
    btns.className = "actions";
    const binaryControls = controls.filter((c) => isPositiveIndex(c.options) !== null);
    if (binaryControls.length >= 3) {
      const allOn = document.createElement("button");
      allOn.type = "button"; allOn.className = "btn sm"; allOn.textContent = "本页全开";
      allOn.onclick = () => { binaryControls.forEach((c) => { p.script_ui[c.id] = String(isPositiveIndex(c.options)); }); renderAll(); };
      const allOff = document.createElement("button");
      allOff.type = "button"; allOff.className = "btn sm"; allOff.textContent = "本页全关";
      allOff.onclick = () => { binaryControls.forEach((c) => { p.script_ui[c.id] = String(1 - isPositiveIndex(c.options)); }); renderAll(); };
      btns.append(allOn, allOff);
    }
    const resetBtn = document.createElement("button");
    resetBtn.type = "button"; resetBtn.className = "btn sm"; resetBtn.textContent = "恢复本页默认";
    resetBtn.onclick = () => { controls.forEach((c) => { p.script_ui[c.id] = c.default_value; }); renderAll(); };
    btns.appendChild(resetBtn);
    toolbar.append(title, btns);
    host.appendChild(toolbar);

    const taskControls = controls.filter((c) => TASK_IDS.includes(c.id));
    if (taskControls.length >= 10) {
      const other = controls.filter((c) => !TASK_IDS.includes(c.id));
      if (other.length) {
        const sg = document.createElement("div");
        sg.className = "switch-grid";
        sg.style.margin = "10px 0 14px";
        other.forEach((c) => {
          const pos = isPositiveIndex(c.options);
          if (pos !== null) renderSwitchCard(c, pos, sg);
        });
        host.appendChild(sg);
      }
      const options = taskControls[0].options;
      const noopIdx = String(Math.max(0, options.findIndex((o) => o.includes("啥也不干"))));
      const activeSeq = taskControls.map((c) => String(p.script_ui[c.id] ?? c.default_value)).filter((v) => v !== noopIdx);
      const writeSeq = (seq) => {
        taskControls.forEach((c, i) => { p.script_ui[c.id] = seq[i] ?? noopIdx; });
        renderAll();
      };
      const board = document.createElement("div");
      board.className = "task-board";
      const left = document.createElement("div"); left.className = "task-seq";
      const lhead = document.createElement("div"); lhead.className = "section-head";
      lhead.innerHTML = `<h2>执行顺序（${activeSeq.length}/${taskControls.length}）</h2>`;
      const clearBtn = document.createElement("button"); clearBtn.type = "button"; clearBtn.className = "btn sm danger"; clearBtn.textContent = "清空顺序";
      clearBtn.onclick = () => writeSeq([]);
      lhead.appendChild(clearBtn);
      left.appendChild(lhead);
      if (!activeSeq.length) {
        const empty = document.createElement("div"); empty.className = "notice"; empty.textContent = "右侧点击任务即可依次加入执行序列。";
        left.appendChild(empty);
      }
      activeSeq.forEach((taskVal, i) => {
        const row = document.createElement("div"); row.className = "task-row";
        row.innerHTML = `<span class="task-idx mono">${i + 1}</span><span class="task-name"></span>`;
        row.querySelector(".task-name").textContent = options[Number(taskVal)] || taskVal;
        const up = document.createElement("button"); up.type = "button"; up.className = "btn sm"; up.textContent = "↑"; up.disabled = i === 0;
        up.onclick = () => { const s = [...activeSeq]; [s[i-1], s[i]] = [s[i], s[i-1]]; writeSeq(s); };
        const down = document.createElement("button"); down.type = "button"; down.className = "btn sm"; down.textContent = "↓"; down.disabled = i === activeSeq.length - 1;
        down.onclick = () => { const s = [...activeSeq]; [s[i+1], s[i]] = [s[i], s[i+1]]; writeSeq(s); };
        const rm = document.createElement("button"); rm.type = "button"; rm.className = "btn sm danger"; rm.textContent = "×";
        rm.onclick = () => writeSeq(activeSeq.filter((_, idx) => idx !== i));
        row.append(up, down, rm);
        left.appendChild(row);
      });
      const right = document.createElement("div"); right.className = "task-palette";
      right.innerHTML = `<div class="section-head"><h2>点击添加任务</h2></div>`;
      const cg = document.createElement("div"); cg.className = "chip-grid";
      options.forEach((opt, idx) => {
        if (String(idx) === noopIdx) return;
        const chip = document.createElement("button"); chip.type = "button"; chip.className = "chip"; chip.textContent = "+ " + opt;
        chip.onclick = () => {
          if (activeSeq.length >= taskControls.length) { showToast(`最多配置 ${taskControls.length} 个任务槽`); return; }
          writeSeq([...activeSeq, String(idx)]);
        };
        cg.appendChild(chip);
      });
      right.appendChild(cg);
      board.append(left, right);
      host.appendChild(board);
      return;
    }

    const formations = controls.filter(isFormation);
    const reinforces = controls.filter(isReinforcement);
    const spirits = controls.filter(isSpiritSlot);
    const handled = new Set();

    if (formations.length) {
      const wrap = document.createElement("div"); wrap.className = "formation-list"; wrap.style.marginTop = "12px";
      formations.forEach((c) => {
        handled.add(c.id);
        const row = document.createElement("div"); row.className = "formation-row";
        const lbl = document.createElement("span"); lbl.style.fontWeight = "600"; lbl.textContent = c.label;
        const seg = document.createElement("div"); seg.className = "seg";
        c.options.forEach((opt, idx) => {
          const b = document.createElement("button"); b.type = "button";
          b.textContent = `${idx + 1}阵`; b.title = opt;
          if (String(p.script_ui[c.id] ?? c.default_value) === String(idx)) b.classList.add("active");
          b.onclick = () => { p.script_ui[c.id] = String(idx); renderAll(); };
          seg.appendChild(b);
        });
        row.append(lbl, seg);
        wrap.appendChild(row);
      });
      host.appendChild(wrap);
    }

    if (reinforces.length) {
      const legacyOnly = reinforces.every(isLegacyPosReinforcement);
      if (legacyOnly) {
        const wrap = document.createElement("div"); wrap.className = "reinforce-wrap"; wrap.style.marginTop = "12px";
        reinforces.forEach((c) => {
          handled.add(c.id);
          const box = document.createElement("div"); box.className = "reinforce-box";
          const cur = Number(p.script_ui[c.id] ?? c.default_value);
          box.innerHTML = `<div class="section-head"><strong></strong><span class="badge mono"></span></div>`;
          box.querySelector("strong").textContent = c.label;
          box.querySelector(".badge").textContent = c.options[cur] || "";
          const grid = document.createElement("div"); grid.className = "rgrid";
          c.options.forEach((opt, idx) => {
            const cell = document.createElement("button"); cell.type = "button";
            cell.className = "rcell mono" + (cur === idx ? " active" : "");
            cell.title = opt;
            cell.textContent = `${Math.floor(idx / 7) + 1}-${(idx % 7) + 1}`;
            cell.onclick = () => { p.script_ui[c.id] = String(idx); renderAll(); };
            grid.appendChild(cell);
          });
          box.appendChild(grid);
          wrap.appendChild(box);
        });
        host.appendChild(wrap);
      } else {
        const groupsWrap = document.createElement("div"); groupsWrap.className = "reinforce-groups";
        groupReinforcements(reinforces).forEach((grp) => {
          const sec = document.createElement("section"); sec.className = "reinforce-group";
          const head = document.createElement("div"); head.className = "reinforce-group-head";
          const h3 = document.createElement("h3"); h3.textContent = grp.title;
          const cnt = document.createElement("span"); cnt.className = "mono"; cnt.textContent = `${grp.items.length} 槽`;
          head.append(h3, cnt);
          const slots = document.createElement("div"); slots.className = "reinforce-slots";
          grp.items.forEach((c, idx) => {
            handled.add(c.id);
            const slot = document.createElement("div"); slot.className = "rslot";
            const lbl = document.createElement("div"); lbl.className = "rslot-label";
            const nameSpan = document.createElement("span"); nameSpan.textContent = shortReinforceLabel(c, idx);
            lbl.appendChild(nameSpan);
            const curVal = String(p.script_ui[c.id] ?? c.default_value);
            const picker = createSearchableSelect(c, curVal, (nextVal) => {
              p.script_ui[c.id] = nextVal;
              renderAll();
            });
            slot.append(lbl, picker);
            slots.appendChild(slot);
          });
          sec.append(head, slots);
          groupsWrap.appendChild(sec);
        });
        host.appendChild(groupsWrap);
      }
    }

    const rest = controls.filter((c) => !handled.has(c.id) && !spirits.includes(c));
    const switches = rest.filter((c) => isPositiveIndex(c.options) !== null);
    const others = rest.filter((c) => isPositiveIndex(c.options) === null);

    if (switches.length) {
      const sg = document.createElement("div"); sg.className = "switch-grid"; sg.style.marginTop = "12px";
      switches.forEach((c) => renderSwitchCard(c, isPositiveIndex(c.options), sg));
      host.appendChild(sg);
    }

    if (others.length) {
      const strip = document.createElement("div"); strip.className = "strip"; strip.style.marginTop = "12px"; strip.style.borderBottom = "0";
      others.forEach((c) => {
        const f = document.createElement("div"); f.className = "field";
        const lbl = document.createElement("label"); lbl.textContent = c.label;
        f.appendChild(lbl);
        if (c.type === "ComboBox" || c.type === "RadioGroup") {
          if (c.options.length <= 5) {
            const seg = document.createElement("div"); seg.className = "seg";
            c.options.forEach((opt, idx) => {
              const b = document.createElement("button"); b.type = "button"; b.textContent = opt;
              if (String(p.script_ui[c.id] ?? c.default_value) === String(idx)) b.classList.add("active");
              b.onclick = () => { p.script_ui[c.id] = String(idx); renderAll(); };
              seg.appendChild(b);
            });
            f.appendChild(seg);
          } else if (c.searchable || c.options.length >= 25) {
            const curVal = String(p.script_ui[c.id] ?? c.default_value);
            f.appendChild(createSearchableSelect(c, curVal, (nextVal) => {
              p.script_ui[c.id] = nextVal;
              renderAll();
            }));
          } else {
            const sel = document.createElement("select");
            c.options.forEach((opt, idx) => {
              const o = document.createElement("option"); o.value = String(idx); o.textContent = opt;
              if (String(p.script_ui[c.id] ?? c.default_value) === String(idx)) o.selected = true;
              sel.appendChild(o);
            });
            sel.onchange = () => { p.script_ui[c.id] = sel.value; renderTabs(); renderProfiles(); };
            f.appendChild(sel);
          }
        } else {
          const inp = document.createElement("input");
          inp.type = "text"; inp.value = String(p.script_ui[c.id] ?? c.default_value);
          inp.oninput = () => { p.script_ui[c.id] = inp.value; renderTabs(); renderProfiles(); };
          f.appendChild(inp);
        }
        strip.appendChild(f);
      });
      host.appendChild(strip);
    }

    if (spirits.length) {
      const grid = document.createElement("div"); grid.className = "spirit-grid"; grid.style.marginTop = "12px";
      spirits.forEach((c, idx) => {
        const slot = document.createElement("div"); slot.className = "spirit-slot";
        const head = document.createElement("div"); head.className = "section-head";
        head.innerHTML = `<span class="mono" style="font-size:11.5px;color:var(--muted)">#${idx + 1}</span><strong style="font-size:12.5px"></strong>`;
        head.querySelector("strong").textContent = c.label;
        const seg = document.createElement("div"); seg.className = "seg";
        c.options.forEach((opt, oi) => {
          const b = document.createElement("button"); b.type = "button"; b.textContent = opt;
          if (String(p.script_ui[c.id] ?? c.default_value) === String(oi)) b.classList.add("active");
          b.onclick = () => { p.script_ui[c.id] = String(oi); renderAll(); };
          seg.appendChild(b);
        });
        slot.append(head, seg);
        grid.appendChild(slot);
      });
      host.appendChild(grid);
    }
  }

  function renderAll() { closeActiveDropdown(); renderHeader(); renderProfiles(); renderPresets(); renderTabs(); renderPage(); }

  $("inNodeName").oninput = (e) => { current().node_name = e.target.value; renderProfiles(); };
  $("inUsername").oninput = (e) => { current().account.username = e.target.value; renderProfiles(); };
  $("inPassword").oninput = (e) => { current().account.password = e.target.value; };
  $("inPlanId").oninput = (e) => { current().plan_id = e.target.value; };

  $("btnAddProfile").onclick = () => {
    profiles.push(makeProfile(profiles.length + 1));
    activeProfileIdx = profiles.length - 1;
    renderAll();
  };
  $("btnDupProfile").onclick = () => {
    const src = current();
    profiles.push(makeProfile(profiles.length + 1, src.script_ui));
    activeProfileIdx = profiles.length - 1;
    renderAll();
    showToast("已复制当前脚本配置到新账号");
  };
  $("btnDelProfile").onclick = () => {
    if (profiles.length <= 1) return;
    profiles.splice(activeProfileIdx, 1);
    activeProfileIdx = Math.min(activeProfileIdx, profiles.length - 1);
    renderAll();
  };
  $("btnSavePreset").onclick = () => {
    const rawName = ($("inPresetName").value || current().node_name || "").trim();
    const name = rawName || ("预设 " + (loadPresets().length + 1));
    const next = loadPresets().filter((item) => item.name !== name);
    next.unshift({ name, values: { ...current().script_ui } });
    savePresets(next.slice(0, 20));
    $("inPresetName").value = "";
    renderPresets();
    showToast("已保存本地预设：" + name);
  };

  $("btnExportJson").onclick = () => {
    const bundle = {
      schema_version: 1,
      kind: "ldp_script_profile_bundle",
      exported_at: new Date().toISOString(),
      script: { config_file: schema.config_file, version: schema.version, ui_sha256: schema.ui_sha256 },
      profiles: profiles.map((p, idx) => ({
        label: (p.node_name || `节点 ${idx + 1}`).trim(),
        node_name: (p.node_name || `节点 ${idx + 1}`).trim(),
        plan_id: p.plan_id.trim() || null,
        automation_enabled: Boolean(p.automation_enabled),
        account: (p.account.username.trim() || p.account.password)
          ? { username: p.account.username.trim(), password: p.account.password }
          : null,
        script_ui: { ...p.script_ui },
      })),
    };
    const blob = new Blob([JSON.stringify(bundle, null, 2)], { type: "application/json;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    const stem = profiles.length === 1 ? (bundle.profiles[0].node_name || "node") : `batch_${profiles.length}_nodes`;
    a.download = `ldp_profile_${stem.replace(/[\\/:*?"<>|]+/g, "_")}.json`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    showToast(`已导出 ${profiles.length} 个配置 JSON`);
  };

  $("btnImportJson").onclick = () => $("importJsonInput").click();
  $("importJsonInput").onchange = async (e) => {
    const file = e.target.files?.[0];
    e.target.value = "";
    if (!file) return;
    try {
      const parsed = JSON.parse(await file.text());
      const rows = Array.isArray(parsed?.profiles) ? parsed.profiles
        : (parsed && typeof parsed === "object" && parsed.script_ui) ? [parsed]
        : Array.isArray(parsed) ? [{ node_name: file.name.replace(/\.json$/i, ""), script_ui: Object.fromEntries(parsed.filter((x) => x && x.id).map((x) => [x.id, String(x.value ?? "")])) }]
        : null;
      if (!rows || !rows.length) throw new Error("未识别到 profiles 或 script_ui 配置");
      profiles = rows.map((row, idx) => ({
        id: "imp_" + idx + "_" + Date.now(),
        node_name: String(row.node_name || row.label || `节点 ${idx + 1}`),
        plan_id: String(row.plan_id || ""),
        automation_enabled: Boolean(row.automation_enabled),
        account: {
          username: String(row.account?.username || ""),
          password: String(row.account?.password || ""),
        },
        script_ui: { ...schema.defaults, ...(row.script_ui || {}) },
      }));
      activeProfileIdx = 0;
      renderAll();
      showToast(`已导入 ${profiles.length} 个配置`);
    } catch (err) {
      showToast("导入失败：" + (err?.message || "JSON 格式无效"));
    }
  };

  $("btnImportSchema").onclick = () => $("importSchemaInput").click();
  $("importSchemaInput").onchange = async (e) => {
    const file = e.target.files?.[0];
    e.target.value = "";
    if (!file) return;
    try {
      const raw = JSON.parse(await file.text());
      if (!raw || !Array.isArray(raw.views)) throw new Error("不是有效的脚本 ui.json");
      const pages = []; const controls = []; const seen = new Set(); let ver = null;
      const walk = (views, pi, pt, pc) => {
        let prev = "";
        for (const v of views) {
          if (!v || typeof v !== "object") continue;
          if (v.type === "Label") {
            const t = String(v.text || "").trim();
            if (t) { prev = t; const m = t.match(/当前版本[：:]\s*([0-9A-Za-z._-]+)/); if (m && !ver) ver = m[1]; }
          } else if (["ComboBox","Edit","RadioGroup","CheckBoxGroup"].includes(v.type) && v.id && !seen.has(v.id)) {
            seen.add(v.id);
            const opts = v.list ? String(v.list).split(",").map((s) => s.trim()) : [];
            const skeys = v.search_keys ? String(v.search_keys).split(",").map((s) => s.trim()) : [];
            const def = v.type === "Edit" ? String(v.text ?? "") : String(v.select ?? "0");
            const c = { id: v.id, type: v.type, label: v.type === "Edit" ? (prev || v.id) : (String(v.text || "").trim() || prev || v.id), page_index: pi, page_title: pt, options: opts, default_value: def, searchable: Boolean(v.searchable), search_keys: skeys };
            controls.push(c); pc.push(c);
          }
          if (Array.isArray(v.views)) walk(v.views, pi, pt, pc);
        }
      };
      raw.views.forEach((pg, pi) => {
        if (pg?.type !== "Page") return;
        const pc = [];
        walk(pg.views || [], pi, pg.text || `页签 ${pi+1}`, pc);
        if (pc.length) pages.push({ index: pi, key: `page_${pi}`, title: pg.text || `页签 ${pi+1}`, control_ids: pc.map((c) => c.id), control_count: pc.length });
      });
      if (!controls.length) throw new Error("未解析出可配置控件");
      const defaults = Object.fromEntries(controls.map((c) => [c.id, c.default_value]));
      schema = { ...schema, config_file: raw.config || schema.config_file, version: ver || "自定义", pages, controls, defaults };
      profiles.forEach((p) => { p.script_ui = { ...defaults, ...p.script_ui }; });
      activePageKey = pages[0].key;
      renderAll();
      showToast(`已同步新版 ui.json（${controls.length} 项）`);
    } catch (err) {
      showToast("同步失败：" + (err?.message || "文件无效"));
    }
  };

  const applyTheme = (theme) => {
    document.documentElement.setAttribute("data-theme", theme);
    try { localStorage.setItem(THEME_KEY, theme); } catch {}
  };
  try {
    const savedTheme = localStorage.getItem(THEME_KEY);
    if (savedTheme === "dark" || savedTheme === "light") applyTheme(savedTheme);
  } catch {}
  $("btnTheme").onclick = () => applyTheme(document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark");

  renderAll();
})();
</script>
</body>
</html>
"""
