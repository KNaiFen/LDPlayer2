import hashlib
import ipaddress
import json
from pathlib import Path
import re
import subprocess
from typing import Any

from .config import DDNS_SOURCE_ID_RE
from .receiver_config import DDNSReceiverConfig


CLIENT_PASS_LINE_RE = re.compile(r"^\s*client\s+pass\b", re.I)
FROM_LINE_RE = re.compile(r"^(\s*)from\s*:.*$")
SOCKSMETHOD_USERNAME_RE = re.compile(r"^\s*socksmethod\s*:\s*username\b", re.I)
MANAGED_BEGIN = "# BEGIN SS2SOCKS5 MANAGED SOURCES"
MANAGED_END = "# END SS2SOCKS5 MANAGED SOURCES"
MANAGED_STATE = "# ss2socks5-state: "
MANAGED_TEMPLATE = "# ss2socks5-template: "


class ManagedSourcesConflict(RuntimeError):
    pass


def update_danted_allowlist(config: DDNSReceiverConfig, state: Any, ip: str, *, apply) -> bool:
    path = Path(config.ddns.danted_config_path)
    original = path.read_bytes()
    if MANAGED_BEGIN.encode() in original or MANAGED_END.encode() in original:
        raise ManagedSourcesConflict("danted uses v2 managed sources; v1 updates are forbidden")
    candidate, _ = update_danted_client_pass_source(original.decode("utf-8"), ip)
    return apply(config, state, path, original, candidate.encode("utf-8"), (ip,))


def read_managed_sources(state_line: str, template_line: str) -> tuple[dict[str, str], Any]:
    if not state_line.startswith(MANAGED_STATE) or not template_line.startswith(MANAGED_TEMPLATE):
        raise ValueError("missing danted managed state or template")
    entries = json.loads(state_line[len(MANAGED_STATE):], object_pairs_hook=tuple)
    if not isinstance(entries, tuple):
        raise ValueError("danted managed state must be a JSON object")
    sources = {}
    for source_id, ip in entries:
        if (not DDNS_SOURCE_ID_RE.fullmatch(source_id) or source_id in sources
                or not isinstance(ip, str) or normalize_ipv4(ip) != ip):
            raise ValueError("invalid danted managed source")
        sources[source_id] = ip
    return sources, json.loads(template_line[len(MANAGED_TEMPLATE):])


def managed_source_line(template: Any) -> int:
    if (not isinstance(template, list) or not template
            or any(not isinstance(line, str) or "\r" in line or "\n" in line for line in template)
            or any(line.startswith((MANAGED_STATE, MANAGED_TEMPLATE)) or MANAGED_BEGIN in line or MANAGED_END in line
                   for line in template)
            or find_client_pass_blocks(template) != [(0, len(template))]):
        raise ValueError("invalid danted managed template")
    from_lines = [index for index, line in enumerate(template) if FROM_LINE_RE.match(line)]
    if len(from_lines) != 1 or not re.match(r"^\s*from\s*:\s*\{IP\}/32\s+\S", template[from_lines[0]]):
        raise ValueError("invalid danted managed template from line")
    return from_lines[0]


def migrate_client_pass_template(lines: list[str]) -> tuple[int, int, list[str]]:
    blocks = find_client_pass_blocks(lines)
    username_blocks = [
        (start, end) for start, end in blocks
        if any(SOCKSMETHOD_USERNAME_RE.match(line) for line in lines[start:end])
    ]
    selected = username_blocks or blocks
    if len(selected) != 1:
        raise ValueError("v2 migration requires one unambiguous danted client pass block")
    start, end = selected[0]
    template = [line.rstrip("\r\n") for line in lines[start:end]]
    for index, line in enumerate(template):
        if match := FROM_LINE_RE.fullmatch(line):
            source = re.fullmatch(r"(\s*from\s*:\s*)\S+(\s+\S.*)", line)
            template[index] = (
                f"{source[1]}{{IP}}/32{source[2]}" if source else
                f"{match[1]}from: {{IP}}/32 port 1-65535 to: 0.0.0.0/0"
            )
            return start, end, template
    raise ValueError("danted client pass from line not found")


def update_danted_managed_sources(
    config: DDNSReceiverConfig, state: Any, source_id: str, ip: str | None, *, apply, write,
) -> tuple[bool, dict[str, str]]:
    path = Path(config.ddns.danted_config_path)
    original = path.read_bytes()
    lines = original.decode("utf-8").splitlines(keepends=True)
    markers = [index for index, line in enumerate(lines) if MANAGED_BEGIN in line or MANAGED_END in line]
    if markers:
        if len(markers) != 2:
            raise ValueError("invalid danted managed sources markers")
        start, last = markers
        if last < start + 3 or lines[start].strip() != MANAGED_BEGIN or lines[last].strip() != MANAGED_END:
            raise ValueError("invalid danted managed sources markers")
        end = last + 1
        sources, template = read_managed_sources(lines[start + 1], lines[start + 2])
        if any(line.startswith((MANAGED_STATE, MANAGED_TEMPLATE)) for line in lines[start + 3:last]):
            raise ValueError("duplicate danted managed state or template")
    else:
        if ip is None:
            return False, {}
        start, end, template = migrate_client_pass_template(lines)
        sources = {}
    from_index = managed_source_line(template)

    removed = sources.pop(source_id, None) if ip is None else None
    if ip is not None:
        sources[source_id] = ip
    sources = dict(sorted(sources.items()))
    active_ips = tuple(sorted(set(sources.values())))
    if ip is None and removed is None:
        apply(config, state, path, original, original, active_ips)
        return False, sources
    newline = "\r\n" if lines[start].endswith("\r\n") else "\n"
    managed = [
        MANAGED_BEGIN,
        MANAGED_STATE + _canonical_json_bytes(sources).decode("utf-8"),
        MANAGED_TEMPLATE + _canonical_json_bytes(template).decode("utf-8"),
        *(line.replace("{IP}/32", f"{active_ip}/32", 1) if index == from_index else line
          for active_ip in active_ips for index, line in enumerate(template)),
        MANAGED_END,
    ]
    if lines[end - 1].endswith("\n"):
        managed.append("")
    managed_text = newline.join(managed)
    managed_lines = managed_text.splitlines(keepends=True)
    candidate = ("".join(lines[:start]) + managed_text + "".join(lines[end:])).encode("utf-8")
    state_only = bool(markers) and (
        lines[start] == managed_lines[0] and lines[start + 2:end] == managed_lines[2:]
    )
    if not markers:
        backup = path.with_name(path.name + ".pre-v2.bak")
        if not backup.exists():
            write(backup, original, mode=path.stat().st_mode)
    changed = apply(config, state, path, original, candidate, active_ips, state_only=state_only)
    return changed, sources


def apply_danted_config(
    config: DDNSReceiverConfig, state: Any, path: Path, original: bytes, candidate: bytes,
    active_ips: tuple[str, ...], *, state_only: bool = False, restart, write,
) -> bool:
    candidate_hash = hashlib.sha256(candidate).hexdigest()
    changed = original != candidate
    if not changed and state.last_applied_content_hash == candidate_hash:
        return False

    skip_restart = (
        state_only and state.last_applied_active_ips == active_ips
        and state.last_applied_content_hash == hashlib.sha256(original).hexdigest()
    )
    mode = path.stat().st_mode
    backup = path.with_name(path.name + ".bak")
    write(backup, original, mode=mode)
    write(path, candidate, mode=mode)
    command = config.ddns.danted_restart_command
    try:
        if not skip_restart:
            restart(command)
    except (OSError, RuntimeError, subprocess.SubprocessError) as apply_error:
        step = "restoring old config"
        try:
            write(path, backup.read_bytes(), mode=mode)
            step = "restarting with old config"
            restart(command)
        except (OSError, RuntimeError, subprocess.SubprocessError) as restore_error:
            state.last_applied_active_ips = state.last_applied_content_hash = None
            raise RuntimeError(
                f"danted restart failed: {apply_error}; {step} failed: {restore_error}"
            ) from apply_error
        raise RuntimeError(f"danted restart failed: {apply_error}; old config restored") from apply_error
    state.last_applied_active_ips = active_ips
    state.last_applied_content_hash = candidate_hash
    return changed


def update_danted_client_pass_source(content: str, ip: str) -> tuple[str, bool]:
    source_ip = normalize_ipv4(ip)
    lines = content.splitlines(keepends=True)
    block_ranges = find_client_pass_blocks(lines)
    if not block_ranges:
        raise ValueError("danted client pass block not found")

    selected_range = block_ranges[0]
    for block_range in block_ranges:
        block_lines = lines[block_range[0] : block_range[1]]
        if any(SOCKSMETHOD_USERNAME_RE.match(line) for line in block_lines):
            selected_range = block_range
            break

    for index in range(selected_range[0], selected_range[1]):
        line = lines[index]
        match = FROM_LINE_RE.match(line)
        if match is None:
            continue
        newline = "\r\n" if line.endswith("\r\n") else "\n" if line.endswith("\n") else ""
        replacement = (
            f"{match.group(1)}from: {source_ip}/32 "
            f"port 1-65535 to: 0.0.0.0/0{newline}"
        )
        changed = replacement != line
        lines[index] = replacement
        return "".join(lines), changed

    raise ValueError("danted client pass from line not found")


def find_client_pass_blocks(lines: list[str]) -> list[tuple[int, int]]:
    block_ranges: list[tuple[int, int]] = []
    in_client_pass = False
    saw_open_brace = False
    brace_depth = 0
    start_index = 0
    for index, line in enumerate(lines):
        if not in_client_pass and CLIENT_PASS_LINE_RE.match(line):
            in_client_pass = True
            saw_open_brace = "{" in line
            start_index = index
            brace_depth = line.count("{") - line.count("}")
            if saw_open_brace and brace_depth <= 0:
                block_ranges.append((start_index, index + 1))
                in_client_pass = False
            continue

        if not in_client_pass:
            continue

        if "{" in line:
            saw_open_brace = True
        brace_depth += line.count("{") - line.count("}")
        if saw_open_brace and brace_depth <= 0:
            block_ranges.append((start_index, index + 1))
            in_client_pass = False
    return block_ranges


def normalize_ipv4(value: str) -> str:
    ip = ipaddress.ip_address(value.strip())
    if ip.version != 4:
        raise ValueError(f"expected IPv4 address, got {value}")
    return str(ip)


def _canonical_json_bytes(payload: dict[str, Any] | list[str]) -> bytes:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
