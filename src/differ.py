"""Atomic snapshot state persistence and DROP / NEW_SHOWTIME / SEAT_IMPROVED differ."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

DEFAULT_STATE_FILE = "state.json"
MAX_DELIVERY_LOG_ENTRIES = 200


def empty_state() -> dict[str, Any]:
    return {
        "snapshots": {},
        "best_seat": {},
        "best_block": {},
        "alerted": {},
        "delivery_log": [],
    }


def load(state_path: str | Path = DEFAULT_STATE_FILE) -> dict[str, Any]:
    """Load state JSON safely, returning an initialized structure if missing or corrupt."""
    path = Path(state_path)
    if not path.exists():
        return empty_state()
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            return empty_state()
        base = empty_state()
        base.update(data)
        for key in ("snapshots", "best_seat", "best_block", "alerted"):
            if not isinstance(base.get(key), dict):
                base[key] = {}
        if not isinstance(base.get("delivery_log"), list):
            base["delivery_log"] = []
        return base
    except Exception:
        return empty_state()


def save(state: dict[str, Any], state_path: str | Path = DEFAULT_STATE_FILE) -> None:
    """Persist state JSON atomically using a temporary file + os.replace."""
    path = Path(state_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2, ensure_ascii=False)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, path)


def make_watch_key(cinema_id: str, date: str) -> str:
    return f"{cinema_id.strip().lower()}|{date.strip()}"


def diff_showtimes(
    state: dict[str, Any],
    key: str,
    current_show_ids: list[str] | set[str],
) -> tuple[Optional[str], list[str]]:
    """Diff showtimes for `key` (e.g. 'chattogram|2026-12-18').

    Returns:
        ("DROP", sorted_ids) when previously empty and now non-empty.
        ("NEW_SHOWTIME", sorted_added_ids) when new showtime IDs appear.
        (None, []) when nothing new appeared.
    """
    prev = set(state.setdefault("snapshots", {}).get(key, []))
    curr = {str(sid) for sid in current_show_ids if sid}
    state["snapshots"][key] = sorted(curr)

    if not prev and curr:
        return "DROP", sorted(curr)
    added = curr - prev
    if added:
        return "NEW_SHOWTIME", sorted(added)
    return None, []


def seat_improved(
    state: dict[str, Any],
    key: str,
    score: float,
    threshold: float,
    block_label: str = "",
    allow_initial_alert: bool = False,
) -> bool:
    """Check if `score` beats previously observed best seat score for `key` by `> threshold`.

    When `allow_initial_alert` is False and no best score existed yet (first-ever measurement,
    typically during a DROP), the baseline is recorded without triggering a duplicate SEAT_IMPROVED.
    """
    best_map = state.setdefault("best_seat", {})
    block_map = state.setdefault("best_block", {})

    has_prev = key in best_map and best_map[key] is not None
    prev_best = float(best_map.get(key, 0.0)) if has_prev else 0.0

    if not has_prev and not allow_initial_alert:
        best_map[key] = round(float(score), 1)
        if block_label:
            block_map[key] = block_label
        return False

    if score > prev_best + threshold:
        best_map[key] = round(float(score), 1)
        if block_label:
            block_map[key] = block_label
        return True

    if score > prev_best:
        best_map[key] = round(float(score), 1)
        if block_label:
            block_map[key] = block_label
    return False


def mark(state: dict[str, Any], key: str) -> None:
    state.setdefault("alerted", {})[key] = time.time()


def record_delivery(
    state: dict[str, Any],
    event_type: str,
    watch_key: str,
    channels: dict[str, Any],
    summary: str = "",
) -> None:
    """Append an auditable delivery record (capped to prevent unbounded growth)."""
    log = state.setdefault("delivery_log", [])
    log.append(
        {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "event_type": event_type,
            "watch_key": watch_key,
            "channels": channels,
            "summary": summary,
        }
    )
    if len(log) > MAX_DELIVERY_LOG_ENTRIES:
        del log[:-MAX_DELIVERY_LOG_ENTRIES]
