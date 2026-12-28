"""Live protocol payload validation and session data updates."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime
import json
import re
from typing import Any

from ldplayer2_core.h264_fmp4 import LDMP_INIT, LDMP_KEYFRAME, parse_ldmp_packet
from ldplayer2_core.live_capture import LIVE_INPUT_APP_TARGETS, LIVE_INPUT_SCRIPT_COMMANDS, is_valid_live_input_text


def build_live_session_status(
    current: dict[str, Any],
    *,
    monotonic: Callable[[], float],
    refresh_interval: float,
    iso_or_none: Callable[[Any], str | None],
) -> dict[str, Any]:
    cutoff = monotonic() - 2.0
    fps = sum(timestamp > cutoff for timestamp in current.get("frame_timestamps", ())) / 2.0
    return {
        "session_id": str(current["session_id"]),
        "core_id": str(current["core_id"]),
        "node_id": int(current["node_id"]),
        "node_key": str(current["node_key"]),
        "state": str(current.get("state") or "waiting"),
        "frame_version": int(current.get("frame_version") or 0),
        "last_frame_at": iso_or_none(current.get("last_frame_at")),
        "last_error": current.get("last_error"),
        "refresh_interval_ms": int(refresh_interval * 1000),
        "lease_expires_at": iso_or_none(current.get("lease_expires_at")),
        "transport": current.get("stream_mode", "poll"),
        "input_supported": bool(current.get("input_supported", False)),
        "input_text_supported": bool(current.get("input_text_supported", False)),
        "codec": current.get("codec", "jpeg"),
        "codec_mime": current.get("codec_mime"),
        "capture_mode": current.get("capture_mode"),
        "width": current.get("frame_width"),
        "height": current.get("frame_height"),
        "fps": fps,
        "stream_url": f"/viewer/live/{current['session_id']}/ws",
        "stream_stats": current.get("stream_stats"),
        "ended_reason": current.get("ended_reason"),
    }


def live_ws_json(message: dict[str, Any], *, max_bytes: int) -> dict[str, Any] | None:
    text = message.get("text")
    try:
        if (
            not isinstance(text, str) or len(text) > max_bytes
            or len(text.encode("utf-8")) > max_bytes
        ):
            return None
        value = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def live_input_identity(payload: dict[str, Any]) -> dict[str, Any]:
    identity = {}
    if type(input_id := payload.get("id")) is int and 1 <= input_id <= 2_147_483_647:
        identity["id"] = input_id
    if (action := payload.get("action")) in ("tap", "swipe", "key", "switch_app", "script", "text"):
        identity["action"] = action
    return identity


def sanitize_live_input(
    payload: dict[str, Any], identity: dict[str, Any], *, keycodes: Mapping[str, int],
) -> dict[str, Any] | None:
    if (action := identity.get("action")) is None or ("id" in payload and "id" not in identity):
        return None
    if action == "key":
        key = payload.get("key")
        return {**identity, "key": key} if isinstance(key, str) and key in keycodes else None
    if action == "text":
        value = payload.get("text")
        return {**identity, "text": value} if is_valid_live_input_text(value) else None
    if action == "switch_app":
        target = payload.get("target")
        return {**identity, "target": target} if isinstance(target, str) and target in LIVE_INPUT_APP_TARGETS else None
    if action == "script":
        command = payload.get("command")
        return {**identity, "command": command} if isinstance(command, str) and command in LIVE_INPUT_SCRIPT_COMMANDS else None

    fields = ("x", "y") if action == "tap" else ("x1", "y1", "x2", "y2")
    coordinates = {field: payload.get(field) for field in fields}
    # Both comparisons reject NaN and infinity without converting oversized integers to float.
    if not all(type(value) in (int, float) and 0.0 <= value <= 1.0 for value in coordinates.values()):
        return None
    if "frame_width" in payload or "frame_height" in payload:
        width, height = payload.get("frame_width"), payload.get("frame_height")
        if not (type(width) is int and 1 <= width <= 4096 and type(height) is int and 1 <= height <= 4096):
            return None
        coordinates.update(frame_width=width, frame_height=height)
    if action == "swipe":
        duration = payload.get("duration_ms", 200)
        if type(duration) is not int or not 50 <= duration <= 2000:
            return None
        coordinates["duration_ms"] = duration
    return {**identity, **coordinates}


def sanitize_live_input_ack(
    payload: dict[str, Any], identity: dict[str, Any], *, keycodes: Mapping[str, int],
) -> dict[str, Any] | None:
    if (action := identity.get("action")) is None or type(ok := payload.get("ok")) is not bool:
        return None
    ack = {**identity, "ok": ok}
    if action == "text":
        if not ok:
            error = payload.get("error")
            ack["error"] = error if error in (
                "操作队列繁忙，请稍候", "键盘文本必须为 1–256 个可打印 ASCII 字符",
                "当前连接不支持实时操控",
            ) else "客机键盘文本输入失败"
    elif ok and action == "key":
        if isinstance(key := payload.get("key"), str) and key in keycodes:
            ack["key"] = key
    elif ok and action == "switch_app":
        if isinstance(target := payload.get("target"), str) and target in LIVE_INPUT_APP_TARGETS:
            ack["target"] = target
    elif ok and action == "script":
        if isinstance(command := payload.get("command"), str) and command in LIVE_INPUT_SCRIPT_COMMANDS:
            ack["command"] = command
    elif ok:
        for field in ("x", "y"):
            if type(value := payload.get(field)) is int and 0 <= value <= 4096:
                ack[field] = value
    elif isinstance(error := payload.get("error"), str):
        ack["error"] = error[:256]
    return ack


def queue_live_input_ack(session: dict[str, Any], viewer_gen: int, ack: dict[str, Any]) -> None:
    session["viewer_input_acks"].append((viewer_gen, {"type": "input.ack", **ack}))
    session["frame_event"].set()


def live_jpeg_dimensions(data: bytes) -> tuple[int, int] | None:
    if not data.startswith(b"\xff\xd8") or not data.endswith(b"\xff\xd9"):
        return None
    # Read SOF before scan data; JPEG dimensions do not require decoding the image.
    offset = 2
    while offset + 3 < len(data) and data[offset] == 0xFF:
        offset += 1
        if data[offset] == 0xFF:
            continue
        marker = data[offset]
        length = int.from_bytes(data[offset + 1:offset + 3], "big")
        if marker in (0xDA, 0xD9) or length < 2 or offset + 1 + length > len(data):
            return None
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC) and length >= 8:
            height = int.from_bytes(data[offset + 4:offset + 6], "big")
            width = int.from_bytes(data[offset + 6:offset + 8], "big")
            return (width, height) if 1 <= width <= 4096 and 1 <= height <= 4096 else None
        offset += 1 + length
    return None


def sanitize_live_stream_stats(payload: dict[str, Any]) -> dict[str, Any] | None:
    def _non_neg_float(key: str, limit: float = 60_000.0) -> float | None:
        val = payload.get(key)
        if type(val) not in (int, float) or not (0.0 <= val <= limit):
            return None
        return round(float(val), 1)

    def _non_neg_int(key: str, limit: int = 100_000) -> int | None:
        val = payload.get(key)
        if type(val) is not int or not (0 <= val <= limit):
            return None
        return val

    capture_ms = _non_neg_float("capture_ms")
    encode_ms = _non_neg_float("encode_ms")
    send_ms = _non_neg_float("send_ms")
    avg_kb = _non_neg_float("avg_kb", limit=32_768.0)
    captured = _non_neg_int("captured")
    sent = _non_neg_int("sent")
    skipped_static = _non_neg_int("skipped_static")
    bitrate_kb_s = _non_neg_float("bitrate_kb_s", limit=100_000.0)
    encode_lock_wait_ms = _non_neg_float("encode_lock_wait_ms")
    if None in (capture_ms, encode_ms, send_ms, avg_kb, captured, sent, skipped_static):
        return None
    if "bitrate_kb_s" in payload and bitrate_kb_s is None:
        return None
    if "encode_lock_wait_ms" in payload and encode_lock_wait_ms is None:
        return None
    result = {
        "capture_ms": capture_ms,
        "encode_ms": encode_ms,
        "send_ms": send_ms,
        "captured": captured,
        "sent": sent,
        "skipped_static": skipped_static,
        "avg_kb": avg_kb,
        "bitrate_kb_s": bitrate_kb_s,
    }
    if "encode_lock_wait_ms" in payload:
        result["encode_lock_wait_ms"] = encode_lock_wait_ms
    return result


def mark_live_frame(
    session: dict[str, Any], *, now: Callable[[], datetime], monotonic: Callable[[], float],
) -> None:
    session["frame_version"] = int(session.get("frame_version") or 0) + 1
    session["last_frame_at"] = session["last_activity_at"] = now()
    session["last_error"] = None
    session["state"] = "streaming"
    if (frame_event := session.get("frame_event")) is not None:
        timestamps = session["frame_timestamps"]
        timestamp = monotonic()
        timestamps.append(timestamp)
        while timestamps[0] <= timestamp - 2.0:
            timestamps.popleft()
        frame_event.set()


def set_live_fmp4_init(
    session: dict[str, Any], data: bytes | None, init_gen: int, *, monotonic: Callable[[], float],
) -> None:
    session["fmp4_init"] = data
    session["fmp4_init_gen"] = init_gen
    session["fmp4_gen_ready"] = False
    session["fmp4_init_at"] = monotonic() if data is not None else None
    session["fmp4_chunks"].clear()
    session["fmp4_bytes"] = 0


def accept_live_fmp4(
    session: dict[str, Any],
    data: bytes,
    *,
    upload_max_bytes: int,
    max_bytes: int,
    max_chunks: int,
    set_init: Callable[[dict[str, Any], bytes, int], None],
    mark_frame: Callable[[dict[str, Any]], None],
) -> None:
    packet = parse_ldmp_packet(data, max_bytes=upload_max_bytes)
    if packet.kind == LDMP_INIT:
        set_init(session, data, packet.init_gen)
        session["frame_event"].set()
        return
    if session["fmp4_init"] is None or packet.init_gen != session["fmp4_init_gen"]:
        raise ValueError("LDMP media does not match the current init segment")
    if len(data) > max_bytes:
        raise ValueError("LDMP media exceeds the buffer byte limit")
    if packet.seq <= session["fmp4_last_seq"]:
        raise ValueError("LDMP media sequence is out of order")
    is_keyframe = packet.kind == LDMP_KEYFRAME
    if not is_keyframe and not session["fmp4_gen_ready"]:
        return
    chunks = session["fmp4_chunks"]
    chunks.append((packet.seq, is_keyframe, packet.init_gen, data))
    session["fmp4_last_seq"] = packet.seq
    total = session["fmp4_bytes"] + len(data)
    while len(chunks) > max_chunks or total > max_bytes:
        total -= len(chunks.popleft()[3])
    session["fmp4_bytes"] = total
    if is_keyframe:
        session["fmp4_gen_ready"] = True
    mark_frame(session)


def accept_live_meta(
    session: dict[str, Any], payload: dict[str, Any], *, clear_init: Callable[[dict[str, Any], None], None],
) -> None:
    capture_mode, codec, mime = (payload.get(key) for key in ("capture_mode", "codec", "codec_mime"))
    width, height = payload.get("width"), payload.get("height")
    if capture_mode not in ("raw", "fallback_png", "host_shm", "h264"):
        return
    if "codec" in payload and codec not in ("jpeg", "h264"):
        return
    if "codec_mime" in payload and not (
        isinstance(mime, str) and len(mime) <= 64 and mime.isprintable() and mime.isascii()
        and re.fullmatch(r'video/mp4;\s*codecs="avc1\.[0-9a-fA-F]{6}"', mime)
    ):
        return
    for field, value in (("width", width), ("height", height)):
        if field in payload and not (type(value) is int and 1 <= value <= 4096):
            return
    current_codec = session["codec"]
    if current_codec == "jpeg" and (codec == "h264" or capture_mode == "h264"):
        return
    if current_codec == "h264":
        if codec == "jpeg":
            clear_init(session, None)
            session["codec"] = "jpeg"
            session["codec_mime"] = None
        elif capture_mode == "h264" and mime is not None:
            # New metadata precedes its init; old fragments must not follow the new status.
            clear_init(session, None)
            session["codec_mime"] = mime
    session["capture_mode"] = capture_mode
    if width is not None:
        session["frame_width"] = width
    if height is not None:
        session["frame_height"] = height
    session["frame_event"].set()
