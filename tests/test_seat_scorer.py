"""Unit tests for src/seat_scorer.py."""

from __future__ import annotations

import unittest

from src.api_client import normalise_seats
from src.config_loader import SeatsConfig
from src.seat_scorer import recommend_seats
from tests.fixtures import make_hall_payload


class TestSeatScorer(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = SeatsConfig(group_size=3, preference="back", avoid_last_row=True, max_backups=2)

    def test_prefers_deep_back_center_over_wall_row_and_front(self) -> None:
        # Rows A..I (I is the back wall). Row H center (H8, H9, H10 or H9, H10, H11) should win!
        plan = normalise_seats(make_hall_payload(rows=("A", "B", "C", "D", "E", "F", "G", "H", "I"), cols=18))
        rec = recommend_seats(plan, self.cfg)
        self.assertIsNotNone(rec)
        assert rec is not None
        self.assertEqual(rec.best.row, "H")
        self.assertIn(rec.best.seats[0].col, (8, 9))
        self.assertGreaterEqual(rec.best.score, 90.0)
        self.assertIn("deep back row", rec.best.reason)
        self.assertIn("centre", rec.best.reason)

    def test_avoid_last_row_false_picks_very_back_row(self) -> None:
        cfg = SeatsConfig(group_size=3, preference="back", avoid_last_row=False, max_backups=2)
        plan = normalise_seats(make_hall_payload(rows=("A", "B", "C", "D", "E", "F", "G", "H", "I"), cols=18))
        rec = recommend_seats(plan, cfg)
        self.assertIsNotNone(rec)
        assert rec is not None
        self.assertEqual(rec.best.row, "I")

    def test_booked_seat_breaks_contiguity(self) -> None:
        # Only H7, H8, (H9 booked), H10, H11 open -> no 3 together in H; must drop to G or another span
        all_seats = {f"{r}{c}" for r in ("A", "B", "C", "D", "E", "F", "G", "H", "I") for c in range(1, 19)}
        open_seats = {"H7", "H8", "H10", "H11", "G8", "G9", "G10"}
        plan = normalise_seats(make_hall_payload(booked=all_seats - open_seats))
        rec = recommend_seats(plan, self.cfg)
        self.assertIsNotNone(rec)
        assert rec is not None
        self.assertEqual(rec.best.seat_ids, ["G8", "G9", "G10"])

    def test_center_beats_edge_in_same_row(self) -> None:
        all_seats = {f"{r}{c}" for r in ("A", "B", "C", "D", "E", "F", "G", "H", "I") for c in range(1, 19)}
        open_seats = {"H1", "H2", "H3", "H9", "H10", "H11"}
        plan = normalise_seats(make_hall_payload(booked=all_seats - open_seats))
        rec = recommend_seats(plan, self.cfg)
        self.assertIsNotNone(rec)
        assert rec is not None
        self.assertEqual(rec.best.seat_ids, ["H9", "H10", "H11"])
        self.assertEqual(len(rec.backups), 1)
        self.assertEqual(rec.backups[0].seat_ids, ["H1", "H2", "H3"])
        self.assertGreater(rec.best.score, rec.backups[0].score + 15.0)

    def test_backups_do_not_overlap_best_or_each_other(self) -> None:
        plan = normalise_seats(make_hall_payload(rows=("E", "F", "G", "H", "I"), cols=18))
        rec = recommend_seats(plan, self.cfg)
        self.assertIsNotNone(rec)
        assert rec is not None
        self.assertEqual(len(rec.backups), 2)
        seen = set(rec.best.seat_ids)
        for b in rec.backups:
            self.assertEqual(seen & set(b.seat_ids), set())
            seen.update(b.seat_ids)

    def test_returns_none_when_no_contiguous_group_of_3(self) -> None:
        all_seats = {f"{r}{c}" for r in ("G", "H", "I") for c in range(1, 10)}
        open_seats = {"H1", "H2", "H4", "H5", "G2", "G3"}
        plan = normalise_seats(make_hall_payload(rows=("G", "H", "I"), cols=9, booked=all_seats - open_seats))
        self.assertIsNone(recommend_seats(plan, self.cfg))


if __name__ == "__main__":
    unittest.main()
