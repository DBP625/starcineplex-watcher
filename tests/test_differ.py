"""Unit tests for src/differ.py."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from src.differ import (
    diff_showtimes,
    empty_state,
    load,
    make_watch_key,
    mark,
    record_delivery,
    save,
    seat_improved,
)


class TestDiffer(unittest.TestCase):
    def test_drop_noop_and_new_showtime(self) -> None:
        st = empty_state()
        key = make_watch_key("Chattogram", "2026-12-18")
        self.assertEqual(key, "chattogram|2026-12-18")

        ev, ids = diff_showtimes(st, key, [])
        self.assertIsNone(ev)
        self.assertEqual(ids, [])

        ev, ids = diff_showtimes(st, key, ["s2", "s1"])
        self.assertEqual(ev, "DROP")
        self.assertEqual(ids, ["s1", "s2"])

        ev, ids = diff_showtimes(st, key, ["s1", "s2"])
        self.assertIsNone(ev)
        self.assertEqual(ids, [])

        ev, ids = diff_showtimes(st, key, ["s1", "s2", "s3"])
        self.assertEqual(ev, "NEW_SHOWTIME")
        self.assertEqual(ids, ["s3"])

    def test_seat_improved_respects_threshold_and_initial_baseline(self) -> None:
        st = empty_state()
        key = "chattogram|2026-12-18"

        # Baseline recording on DROP does not fire SEAT_IMPROVED
        self.assertFalse(seat_improved(st, key, 72.0, threshold=6.0, block_label="F4, F5, F6"))
        self.assertEqual(st["best_seat"][key], 72.0)

        # +4 points updates best_seat silently without alerting
        self.assertFalse(seat_improved(st, key, 76.0, threshold=6.0, block_label="G5, G6, G7"))
        self.assertEqual(st["best_seat"][key], 76.0)

        # +15 points triggers SEAT_IMPROVED
        self.assertTrue(seat_improved(st, key, 91.0, threshold=6.0, block_label="H9, H10, H11"))
        self.assertEqual(st["best_seat"][key], 91.0)
        self.assertEqual(st["best_block"][key], "H9, H10, H11")

    def test_atomic_save_load_and_corrupt_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            st = empty_state()
            diff_showtimes(st, "chattogram|2026-12-18", ["s1"])
            mark(st, "chattogram|2026-12-18")
            record_delivery(st, "DROP", "chattogram|2026-12-18", {"ntfy": {"sent": True}}, "H9, H10, H11")
            save(st, path)

            reloaded = load(path)
            self.assertEqual(reloaded["snapshots"]["chattogram|2026-12-18"], ["s1"])
            self.assertEqual(len(reloaded["delivery_log"]), 1)

            # Corrupt JSON should recover cleanly to empty state
            path.write_text("{bad json", encoding="utf-8")
            recovered = load(path)
            self.assertEqual(recovered["snapshots"], {})


if __name__ == "__main__":
    unittest.main()
