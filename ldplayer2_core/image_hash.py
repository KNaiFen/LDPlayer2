from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np

from .logger import log


def read_screenshot_image(path: str | Path) -> np.ndarray | None:
    try:
        data = Path(path).read_bytes()
        image = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR) if data else None
    except (OSError, cv2.error) as error:
        log.warning(f"could not read screenshot {path}: {error}")
        return None
    if image is None:
        log.warning(f"could not decode screenshot {path}")
    return image


def get_phash(
    s_img_url: str, x0: int = 0, y0: int = 0, x1: int | None = None, y1: int | None = None,
) -> str | None:
    image = read_screenshot_image(s_img_url)
    if image is None:
        return None
    height, width = image.shape[:2]
    return phash_image(image, x0, y0, min(1279, width) if x1 is None else x1, min(719, height) if y1 is None else y1)


def phash_image(image: np.ndarray | None, x0: int, y0: int, x1: int, y1: int) -> str | None:
    if image is None or image.ndim < 2:
        return None
    height, width = image.shape[:2]
    if not (0 <= x0 < x1 <= width and 0 <= y0 < y1 <= height):
        return None
    region = image[y0:y1, x0:x1]
    resized = cv2.resize(region, (32, 32), cv2.INTER_AREA)
    gray = resized if resized.ndim == 2 else cv2.cvtColor(resized, cv2.COLOR_BGR2GRAY)
    low_frequencies = cv2.dct(np.float32(gray))[:8, :8]
    diff = low_frequencies > np.mean(low_frequencies)
    return "".join(str(b) for b in 1 * diff.flatten())


def get_hanming(s_hash_a: str, s_hash_b: str) -> int:
    if len(s_hash_a) != len(s_hash_b):
        log.error("GetHanming: Error: two hash dim is not same!")
        return 100000000
    n_hanmming = 0
    for i in range(len(s_hash_a)):
        if s_hash_a[i] != s_hash_b[i]:
            n_hanmming += 1
    return n_hanmming
