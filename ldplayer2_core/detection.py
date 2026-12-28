from __future__ import annotations

from functools import cache
from typing import Any, Callable, Mapping

import numpy as np

from .config import ScreenshotDetectionCondition, ScreenshotDetectionConfig, ScreenshotDetectionRule
from .image_hash import get_hanming, phash_image, read_screenshot_image


def inspect_screenshot_pair(
    path_before: str,
    path_now: str,
    detection: ScreenshotDetectionConfig,
    hash_list: dict[str, str],
    click_targets: dict[str, tuple[int, int]] | dict[str, list[int]],
) -> list[dict[str, Any]]:
    """Return configured detection actions for a before/after screenshot pair."""
    return inspect_screenshot_pair_detailed(
        path_before,
        path_now,
        detection,
        hash_list,
        click_targets,
    )["actions"]


def inspect_screenshot_pair_detailed(
    path_before: str,
    path_now: str,
    detection: ScreenshotDetectionConfig,
    hash_list: dict[str, str],
    click_targets: dict[str, tuple[int, int]] | dict[str, list[int]],
) -> dict[str, Any]:
    """Return detection actions plus rule diagnostics for observability."""
    load_image = cache(read_screenshot_image)
    return inspect_screenshot_images_detailed(
        lambda: load_image(path_before),
        lambda: load_image(path_now),
        detection,
        hash_list,
        click_targets,
    )


def inspect_screenshot_images_detailed(
    image_before: np.ndarray | Callable[[], np.ndarray | None] | None,
    image_now: np.ndarray | Callable[[], np.ndarray | None] | None,
    detection: ScreenshotDetectionConfig,
    hash_list: dict[str, str],
    click_targets: dict[str, tuple[int, int]] | dict[str, list[int]],
    *,
    before_shape: tuple[int, int] | None = None,
    before_region_hashes: Mapping[tuple[str, tuple[int, int, int, int]], str] | None = None,
    now_region_hashes_out: dict[tuple[str, tuple[int, int, int, int]], str] | None = None,
) -> dict[str, Any]:
    actions: list[dict[str, Any]] = []
    matches: list[dict[str, Any]] = []

    @cache
    def load_image(side: str) -> np.ndarray | None:
        image = image_before if side == "before" else image_now
        return image() if callable(image) else image

    @cache
    def phash(image: str, region: str, require_matching_shape: bool) -> str | None:
        coords = detection.regions.get(region)
        if coords is None:
            return None
        now = load_image("now") if require_matching_shape else None
        if image == "before" and before_region_hashes is not None:
            if not require_matching_shape or (now is not None and before_shape == now.shape[:2]):
                if cached := before_region_hashes.get((region, tuple(coords))):
                    return cached
        source = load_image(image)
        if require_matching_shape and (source is None or now is None or source.shape[:2] != now.shape[:2]):
            return None
        return phash_image(source, *coords)

    if now_region_hashes_out is not None:
        for region, coords in detection.regions.items():
            if (region_hash := phash("now", region, False)) is not None:
                now_region_hashes_out[(region, tuple(coords))] = region_hash

    for rule in detection.rules:
        if not rule.enabled:
            continue
        if not all(_condition_matches(condition, hash_list, phash) for condition in rule.conditions):
            continue
        action = _action_to_result(rule, click_targets)
        matches.append(
            {
                "rule_id": rule.id,
                "action": rule.action.type,
                "target": rule.action.target,
                "amount": rule.action.amount,
                "executable": action is not None,
            }
        )
        if action is not None:
            actions.append(action)
        if rule.stop_on_match:
            break
    first_match = matches[0] if matches else None
    return {
        "status": "matched" if first_match else "no_match",
        "actions": actions,
        "matches": matches,
        "matched_rule_id": first_match["rule_id"] if first_match else None,
        "matched_action": first_match["action"] if first_match else None,
        "skipped_reason": None,
    }


def _condition_matches(
    condition: ScreenshotDetectionCondition,
    hash_list: dict[str, str],
    phash: Callable[[str, str, bool], str | None],
) -> bool:
    if condition.type == "hash_match":
        actual_hash = phash(condition.image or "now", condition.region, False)
        if actual_hash is None:
            return False
        for hash_key in condition.hashes:
            expected_hash = hash_list.get(hash_key)
            if expected_hash is None:
                continue
            if _distance_matches(get_hanming(expected_hash, actual_hash), condition):
                return True
        return False
    if condition.type == "image_distance":
        before_hash = phash("before", condition.region, True)
        if before_hash is None:
            return False
        now_hash = phash("now", condition.region, False)
        return now_hash is not None and _distance_matches(get_hanming(before_hash, now_hash), condition)
    return False


def _distance_matches(distance: int, condition: ScreenshotDetectionCondition) -> bool:
    if condition.min_distance is not None and distance < condition.min_distance:
        return False
    if condition.max_distance is not None and distance > condition.max_distance:
        return False
    return True


def _action_to_result(
    rule: ScreenshotDetectionRule,
    click_targets: dict[str, tuple[int, int]] | dict[str, list[int]],
) -> dict[str, Any] | None:
    action = rule.action
    if action.type == "quit_success":
        return {"type": "quit_success", "rule_id": rule.id}
    if action.type == "reboot":
        return {"type": "reboot", "rule_id": rule.id}
    if action.type == "click" and action.target:
        coords = click_targets.get(action.target)
        if coords is not None:
            return {"type": "click", "rule_id": rule.id, "target": action.target, "point": list(coords)}
    if action.type == "warn":
        return {"type": "warn", "rule_id": rule.id, "amount": action.amount or 1}
    return None
