"""Weighted contiguous-seat recommendation engine for Star Cineplex halls."""

from __future__ import annotations

from collections import defaultdict
from typing import Optional

from src.api_client import row_sort_key
from src.config_loader import SeatsConfig
from src.models import Seat, SeatBlock, SeatPlan, SeatRecommendation


def recommend_seats(plan: SeatPlan, cfg: SeatsConfig) -> Optional[SeatRecommendation]:
    """Score all contiguous blocks of size `cfg.group_size` and return best + non-overlapping backups."""
    if not plan.seats:
        return None

    available_seats = plan.available_seats
    if len(available_seats) < cfg.group_size:
        return None

    row_order = list(plan.row_order) if plan.row_order else sorted(
        {s.row for s in plan.seats}, key=row_sort_key
    )
    if not row_order:
        return None
    row_index_map = {r: idx for idx, r in enumerate(row_order)}

    # Group all seats and available seats by row to preserve accurate per-row geometry
    all_by_row: dict[str, list[Seat]] = defaultdict(list)
    avail_by_row: dict[str, list[Seat]] = defaultdict(list)
    for seat in plan.seats:
        all_by_row[seat.row].append(seat)
        if seat.available:
            avail_by_row[seat.row].append(seat)

    global_min_col = plan.min_col if plan.min_col is not None else min(s.col for s in plan.seats)
    global_max_col = plan.max_col if plan.max_col is not None else max(s.col for s in plan.seats)

    scored_blocks: list[SeatBlock] = []
    group_size = cfg.group_size

    for row, row_avail in avail_by_row.items():
        if len(row_avail) < group_size:
            continue
        sorted_avail = sorted(row_avail, key=lambda s: s.col)
        avail_cols = {s.col for s in sorted_avail}

        row_all = all_by_row.get(row) or sorted_avail
        row_min_col = min(min(s.col for s in row_all), global_min_col)
        row_max_col = max(max(s.col for s in row_all), global_max_col)
        total_in_row = max(len(row_all), row_max_col - row_min_col + 1)

        row_idx = row_index_map.get(row, 0)
        num_rows = len(row_order)

        for i in range(len(sorted_avail) - group_size + 1):
            window = sorted_avail[i : i + group_size]
            # Strict contiguity check: consecutive integer columns (no booked seat or aisle gap)
            if not _is_contiguous(window):
                continue

            block = _score_block(
                row=row,
                window=tuple(window),
                row_idx=row_idx,
                num_rows=num_rows,
                row_min_col=row_min_col,
                row_max_col=row_max_col,
                avail_cols=avail_cols,
                total_in_row=total_in_row,
                cfg=cfg,
            )
            scored_blocks.append(block)

    if not scored_blocks:
        return None

    scored_blocks.sort(
        key=lambda b: (b.score, b.row_score, b.center_score, -b.seats[0].col),
        reverse=True,
    )

    best = scored_blocks[0]
    backups = _select_non_overlapping_backups(scored_blocks[1:], best, cfg.max_backups)
    return SeatRecommendation(
        show_id=plan.show_id,
        best=best,
        backups=tuple(backups),
        total_available=len(available_seats),
    )


def _is_contiguous(seats: list[Seat]) -> bool:
    for idx in range(len(seats) - 1):
        if seats[idx + 1].col != seats[idx].col + 1:
            return False
    return True


def _score_row(row_idx: int, num_rows: int, preference: str, avoid_last_row: bool) -> float:
    if num_rows <= 1:
        return 1.0

    pos = row_idx / (num_rows - 1)  # 0.0 = front screen, 1.0 = back wall

    if preference == "front":
        return max(0.0, min(1.0, 1.0 - pos))

    if preference == "middle":
        # Ideal viewing zone around 55% back from screen
        return max(0.0, min(1.0, 1.0 - abs(pos - 0.55) * 1.85))

    # Default: "back"
    if avoid_last_row and num_rows >= 3:
        if row_idx == num_rows - 1:
            # Penalize back-wall row so deep back rows (N-2, N-3) win cleanly
            return 0.52
        target_idx = num_rows - 2
        return max(0.05, min(1.0, row_idx / target_idx))

    return max(0.0, min(1.0, pos))


def _score_center(block_start: int, block_end: int, row_min_col: int, row_max_col: int) -> float:
    span = row_max_col - row_min_col
    if span <= 0:
        return 1.0
    mid = (row_min_col + row_max_col) / 2.0
    half = span / 2.0
    block_mid = (block_start + block_end) / 2.0
    dist_ratio = min(1.0, abs(block_mid - mid) / half)
    return max(0.0, 1.0 - (dist_ratio**1.35))


def _score_edge(block_start: int, block_end: int, row_min_col: int, row_max_col: int) -> float:
    left_dist = max(0, block_start - row_min_col)
    right_dist = max(0, row_max_col - block_end)
    min_dist = min(left_dist, right_dist)
    if min_dist == 0:
        return 0.0
    if min_dist == 1:
        return 0.45
    if min_dist == 2:
        return 0.80
    return 1.0


def _score_row_space(
    block_start: int,
    block_end: int,
    avail_cols: set[int],
    total_in_row: int,
) -> float:
    left_open = (block_start - 1) in avail_cols
    right_open = (block_end + 1) in avail_cols
    flank = (int(left_open) + int(right_open)) / 2.0
    open_ratio = min(1.0, len(avail_cols) / max(1, total_in_row))
    return 0.70 * flank + 0.30 * open_ratio


def _describe_block(
    row_idx: int,
    num_rows: int,
    center_score: float,
    edge_score: float,
    avoid_last_row: bool,
) -> str:
    if num_rows <= 1:
        row_desc = "only row"
    elif row_idx == num_rows - 1:
        row_desc = "back wall row" if avoid_last_row else "very back row"
    elif row_idx >= num_rows - 3 and num_rows >= 4:
        row_desc = "deep back row"
    elif row_idx / max(1, num_rows - 1) >= 0.55:
        row_desc = "mid-back row"
    elif row_idx / max(1, num_rows - 1) >= 0.30:
        row_desc = "middle row"
    else:
        row_desc = "front row"

    if center_score >= 0.90:
        pos_desc = "dead centre"
    elif center_score >= 0.72:
        pos_desc = "near centre"
    elif edge_score <= 0.45:
        pos_desc = "near edge"
    else:
        pos_desc = "off-centre"

    return f"{row_desc}, {pos_desc}"


def _score_block(
    row: str,
    window: tuple[Seat, ...],
    row_idx: int,
    num_rows: int,
    row_min_col: int,
    row_max_col: int,
    avail_cols: set[int],
    total_in_row: int,
    cfg: SeatsConfig,
) -> SeatBlock:
    b_start = window[0].col
    b_end = window[-1].col

    r_score = _score_row(row_idx, num_rows, cfg.preference, cfg.avoid_last_row)
    c_score = _score_center(b_start, b_end, row_min_col, row_max_col)
    e_score = _score_edge(b_start, b_end, row_min_col, row_max_col)
    s_score = _score_row_space(b_start, b_end, avail_cols, total_in_row)

    w = cfg.weights
    w_sum = w.row + w.center + w.edge_penalty + w.row_space
    total = 100.0 * (
        w.row * r_score + w.center * c_score + w.edge_penalty * e_score + w.row_space * s_score
    ) / w_sum

    reason = _describe_block(row_idx, num_rows, c_score, e_score, cfg.avoid_last_row)
    return SeatBlock(
        row=row,
        seats=window,
        score=round(total, 1),
        row_score=round(r_score, 3),
        center_score=round(c_score, 3),
        edge_score=round(e_score, 3),
        row_space_score=round(s_score, 3),
        reason=reason,
    )


def _select_non_overlapping_backups(
    candidates: list[SeatBlock],
    best: SeatBlock,
    max_backups: int,
) -> list[SeatBlock]:
    if max_backups <= 0:
        return []
    used_seats = set(best.seat_ids)
    backups: list[SeatBlock] = []
    for cand in candidates:
        cand_ids = set(cand.seat_ids)
        if cand_ids & used_seats:
            continue
        backups.append(cand)
        used_seats.update(cand_ids)
        if len(backups) >= max_backups:
            break
    return backups
