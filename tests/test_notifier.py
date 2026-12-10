"""Unit tests for src/notifier.py."""

from __future__ import annotations

import time
import unittest
from unittest.mock import MagicMock

from src.api_client import normalise_seats
from src.config_loader import AlertsConfig, SeatsConfig
from src.models import DiffEvent, Showtime
from src.notifier import AlertDispatcher, format_alert_message, ntfy_alert, telegram_alert
from src.seat_scorer import recommend_seats
from tests.fixtures import make_hall_payload


class TestNotifier(unittest.TestCase):
    def _sample_event(self) -> DiffEvent:
        shows = (
            Showtime("s1", "Avengers: Doomsday", "chattogram", "2026-12-18", "1:30 PM", "Hall 1"),
            Showtime(
                "s2",
                "Avengers: Doomsday",
                "chattogram",
                "2026-12-18",
                "7:30 PM",
                "Hall 2",
                booking_url="https://ticket.cineplexbd.com/show/s2",
            ),
            Showtime("s3", "Avengers: Doomsday", "chattogram", "2026-12-18", "10:30 PM", "Hall 2"),
        )
        plan = normalise_seats(make_hall_payload(), show_id="s2")
        rec = recommend_seats(plan, SeatsConfig())
        return DiffEvent(
            event_type="DROP",
            watch_key="chattogram|2026-12-18",
            cinema_id="chattogram",
            date="2026-12-18",
            showtimes=shows,
            all_open_showtimes=shows,
            recommendation=rec,
            featured_showtime=shows[1],
        )

    def test_message_format_matches_spec_sections(self) -> None:
        ev = self._sample_event()
        ascii_title, body, url = format_alert_message(ev, cinema_name="Star Cineplex Chattogram")
        self.assertIn("DOOMSDAY TICKETS LIVE", ascii_title)
        self.assertIn("Date: Fri 18 Dec 2026", body)
        self.assertIn("Showtime: 7:30 PM, Hall 2", body)
        self.assertIn("Best 3 together:", body)
        self.assertIn("Quality:", body)
        self.assertIn("Backups:", body)
        self.assertIn("Other showtimes open: 1:30 PM, 10:30 PM", body)
        self.assertEqual(url, "https://ticket.cineplexbd.com/show/s2")

    def test_private_seat_map_message_graceful(self) -> None:
        show = Showtime("s2", "Avengers: Doomsday", "chattogram", "2026-12-18", "7:30 PM", "Hall 2")
        ev = DiffEvent(
            event_type="DROP",
            watch_key="chattogram|2026-12-18",
            cinema_id="chattogram",
            date="2026-12-18",
            showtimes=(show,),
            all_open_showtimes=(show,),
            recommendation=None,
            featured_showtime=show,
            seat_map_status="private",
        )
        _, body, _ = format_alert_message(ev, cinema_name="Star Cineplex Chattogram")
        self.assertIn("Seat map requires login", body)

    def test_ntfy_alert_headers_are_latin1_safe_and_urgent(self) -> None:
        mock_sess = MagicMock()
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_sess.post.return_value = mock_resp

        res = ntfy_alert(
            topic="doomsday-test-123",
            title="🚨 DOOMSDAY LIVE — CHATTOGRAM",
            body="Best 3: H9, H10, H11",
            url="https://ticket.cineplexbd.com/",
            urgent=True,
            session=mock_sess,
        )
        self.assertTrue(res["sent"])
        _, kwargs = mock_sess.post.call_args
        headers = kwargs["headers"]
        self.assertEqual(headers["Priority"], "urgent")
        self.assertIn("Book now", headers["Actions"])
        # Confirm header encodes to latin-1 cleanly
        headers["Title"].encode("latin-1")

    def test_telegram_alert_includes_book_now_button(self) -> None:
        mock_sess = MagicMock()
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_sess.post.return_value = mock_resp

        res = telegram_alert(
            bot_token="fake-token",
            chat_id="12345",
            body="Alert body",
            booking_url="https://ticket.cineplexbd.com/",
            session=mock_sess,
        )
        self.assertTrue(res["sent"])
        _, kwargs = mock_sess.post.call_args
        buttons = kwargs["json"]["reply_markup"]["inline_keyboard"]
        self.assertEqual(buttons[0][0]["url"], "https://ticket.cineplexbd.com/")

    def test_escalation_loop_fires_repeats_and_stops_cleanly(self) -> None:
        mock_sess = MagicMock()
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_sess.post.return_value = mock_resp

        cfg = AlertsConfig(
            telegram=False,
            ntfy_topic="doomsday-test-esc",
            escalate_after_minutes=0.001,  # ~60ms for fast test
            max_escalations=3,
        )
        dispatcher = AlertDispatcher(cfg, dry_run=False, session=mock_sess)
        try:
            dispatcher.dispatch(self._sample_event(), cinema_name="Star Cineplex Chattogram", escalate=True)
            time.sleep(0.35)
        finally:
            dispatcher.close()

        # 1 initial + 2 repeats = 3 total ntfy posts
        self.assertEqual(mock_sess.post.call_count, 3)


if __name__ == "__main__":
    unittest.main()
