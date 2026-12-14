from __future__ import annotations

from datetime import datetime
import hashlib
import cv2
import numpy as np


_STATE_PALETTE_BGR: dict[str, tuple[tuple[int, int, int], tuple[int, int, int]]] = {
    "normal": ((36, 30, 26), (170, 215, 110)),
    "running": ((42, 34, 24), (215, 175, 85)),
    "quit_success": ((30, 44, 30), (110, 220, 145)),
    "threshold_reboot": ((28, 30, 56), (95, 120, 245)),
    "reboot": ((30, 38, 60), (80, 155, 250)),
    "warned": ((26, 42, 52), (75, 200, 245)),
    "timeout": ((42, 28, 48), (195, 120, 230)),
    "live": ((46, 36, 22), (245, 200, 95)),
}


def render_synthetic_frame(
    *,
    core_id: str,
    node_id: int,
    label: str = "normal",
    timestamp: datetime | None = None,
    width: int = 640,
    height: int = 360,
    frame_seq: int = 0,
    rule_id: str | None = None,
) -> np.ndarray:
    """Render a deterministic, visually distinct synthetic emulator screenshot."""
    safe_w, safe_h = int(width), int(height)
    bg_color, accent_color = _STATE_PALETTE_BGR.get(label, _STATE_PALETTE_BGR["normal"])

    # Slight per-node tint variation so adjacent cards are immediately distinguishable.
    tint_seed = int(hashlib.sha256(f"{core_id}:{node_id}".encode("utf-8")).hexdigest()[:6], 16)
    shift_b = (tint_seed & 0x0F) - 8
    shift_g = ((tint_seed >> 4) & 0x0F) - 8
    shift_r = ((tint_seed >> 8) & 0x0F) - 8
    base_bg = (
        max(12, min(70, bg_color[0] + shift_b)),
        max(12, min(70, bg_color[1] + shift_g)),
        max(12, min(70, bg_color[2] + shift_r)),
    )

    canvas = np.zeros((safe_h, safe_w, 3), dtype=np.uint8)
    canvas[:, :] = base_bg

    # Top header bar & left status ribbon
    header_h = max(24, safe_h // 8)
    canvas[:header_h, :] = (
        max(8, base_bg[0] - 8),
        max(8, base_bg[1] - 8),
        max(8, base_bg[2] - 8),
    )
    ribbon_w = max(6, safe_w // 64)
    canvas[:, :ribbon_w] = accent_color

    # Subtle diagnostic grid
    grid_step_x = max(32, safe_w // 8)
    grid_step_y = max(32, safe_h // 6)
    grid_color = (min(255, base_bg[0] + 14), min(255, base_bg[1] + 14), min(255, base_bg[2] + 14))
    for x in range(grid_step_x, safe_w, grid_step_x):
        cv2.line(canvas, (x, header_h), (x, safe_h), grid_color, 1)
    for y in range(header_h + grid_step_y, safe_h, grid_step_y):
        cv2.line(canvas, (ribbon_w, y), (safe_w, y), grid_color, 1)

    # Simulated HUD box + moving progress indicator based on frame_seq
    pad_x = max(18, safe_w // 18)
    box_top = header_h + max(16, safe_h // 10)
    box_bottom = safe_h - max(20, safe_h // 9)
    cv2.rectangle(canvas, (pad_x, box_top), (safe_w - pad_x, box_bottom), accent_color, 1)

    bar_y = box_bottom - max(14, safe_h // 14)
    bar_h = max(6, safe_h // 32)
    bar_w = max(20, safe_w - 2 * pad_x - 24)
    progress_ratio = ((node_id * 17 + frame_seq * 13) % 85 + 15) / 100.0
    fill_w = max(8, int(bar_w * progress_ratio))
    cv2.rectangle(
        canvas,
        (pad_x + 12, bar_y),
        (pad_x + 12 + bar_w, bar_y + bar_h),
        (60, 60, 66),
        -1,
    )
    cv2.rectangle(
        canvas,
        (pad_x + 12, bar_y),
        (pad_x + 12 + fill_w, bar_y + bar_h),
        accent_color,
        -1,
    )

    scale = max(0.38, safe_w / 640.0 * 0.65)
    thickness = 1 if safe_w < 500 else 2
    font = cv2.FONT_HERSHEY_SIMPLEX

    ts_text = (timestamp or datetime(1970, 1, 1)).strftime("%Y-%m-%d %H:%M:%S")
    cv2.putText(
        canvas,
        f"{core_id}:{node_id:02d}  [{label.upper()}]",
        (pad_x, max(18, header_h - 8)),
        font,
        scale * 0.9,
        (240, 244, 248),
        thickness,
        cv2.LINE_AA,
    )
    cv2.putText(
        canvas,
        ts_text,
        (pad_x + 12, box_top + max(24, safe_h // 9)),
        font,
        scale * 0.85,
        (215, 222, 232),
        1,
        cv2.LINE_AA,
    )
    detail_line = f"FRAME #{frame_seq}" + (f"  RULE: {rule_id}" if rule_id else "  SYNTHETIC TESTDATA")
    cv2.putText(
        canvas,
        detail_line,
        (pad_x + 12, box_top + max(48, safe_h // 4)),
        font,
        scale * 0.72,
        accent_color,
        1,
        cv2.LINE_AA,
    )
    return canvas


def encode_jpeg_and_thumbnail(
    frame: np.ndarray,
    *,
    jpeg_quality: int = 75,
    thumbnail_max_edge: int = 142,
    thumbnail_quality: int = 52,
) -> tuple[bytes, bytes]:
    ok_large, large_buf = cv2.imencode(
        ".jpg",
        frame,
        [int(cv2.IMWRITE_JPEG_QUALITY), max(1, min(100, int(jpeg_quality)))],
    )
    if not ok_large:
        raise RuntimeError("failed to encode synthetic preview jpeg")

    return large_buf.tobytes(), encode_thumbnail(frame, max_edge=thumbnail_max_edge, quality=thumbnail_quality)


def encode_thumbnail(frame: np.ndarray, *, max_edge: int, quality: int) -> bytes:
    h, w = frame.shape[:2]
    longest = max(h, w)
    if longest > max_edge:
        scale = max_edge / float(longest)
        thumb_w = max(1, int(round(w * scale)))
        thumb_h = max(1, int(round(h * scale)))
        thumb_frame = cv2.resize(frame, (thumb_w, thumb_h), interpolation=cv2.INTER_AREA)
    else:
        thumb_frame = frame

    ok_thumb, thumb_buf = cv2.imencode(
        ".jpg",
        thumb_frame,
        [int(cv2.IMWRITE_JPEG_QUALITY), max(1, min(100, int(quality)))],
    )
    if not ok_thumb:
        raise RuntimeError("failed to encode preview thumbnail jpeg")

    return thumb_buf.tobytes()


def create_synthetic_preview_pair(
    *,
    core_id: str,
    node_id: int,
    label: str = "normal",
    timestamp: datetime | None = None,
    width: int = 640,
    height: int = 360,
    frame_seq: int = 0,
    rule_id: str | None = None,
    jpeg_quality: int = 75,
    thumbnail_max_edge: int = 142,
    thumbnail_quality: int = 52,
) -> tuple[bytes, bytes]:
    frame = render_synthetic_frame(
        core_id=core_id,
        node_id=node_id,
        label=label,
        timestamp=timestamp,
        width=width,
        height=height,
        frame_seq=frame_seq,
        rule_id=rule_id,
    )
    return encode_jpeg_and_thumbnail(
        frame,
        jpeg_quality=jpeg_quality,
        thumbnail_max_edge=thumbnail_max_edge,
        thumbnail_quality=thumbnail_quality,
    )
