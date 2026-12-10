"""Tests for the interactive Telegram bot (src/telegram_bot.py) and its engine hooks."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

from src.config_loader import (
    AlertsConfig,
    AppConfig,
    EndpointsConfig,
    MovieConfig,
    PlaywrightConfig,
    SeatsConfig,
    WatchConfig,
)
from src.differ import load as load_state
from src.telegram_bot import TelegramBot, _resolve_day
from tests.fixtures import MockCineplexClient
from watcher import WatcherEngine

CHAT = "1234567890"


class FakeResp:
    def __init__(self, result: Any) -> None:
        self._result = result

    def json(self) -> dict:
        return {"ok": True, "result": self._result}


class FakeTelegram:
    """Records every Bot API call; getUpdates serves queued updates once."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.queue: list[dict] = []

    def post(self, url: str, json: dict, timeout: float) -> FakeResp:
        method = url.rsplit("/", 1)[-1]
        self.calls.append((method, json))
        if method == "getUpdates":
            out, self.queue = self.queue, []
            return FakeResp(out)
        return FakeResp(True)

    def sent(self) -> list[dict]:
        return [p for m, p in self.calls if m == "sendMessage"]

    def last_text(self) -> str:
        return self.sent()[-1]["text"]


def make_cfg(state_file: Path) -> AppConfig:
    return AppConfig(
        movie=MovieConfig(title_match=["doomsday"]),
        watch=WatchConfig(
            cinema_id="chattogram",
            cinema_name="Star Cineplex Chattogram (Bali Arcade)",
            cinema_match=["chattogram"],
            dates=["2026-12-18"],
            wildcard_first_available=False,
            state_file=str(state_file),
        ),
        seats=SeatsConfig(),
        alerts=AlertsConfig(telegram_bot_token="TOKEN", telegram_chat_id=CHAT),
        endpoints=EndpointsConfig(),
        playwright=PlaywrightConfig(enabled=False),
    )


def msg(text: str, chat: str = CHAT, age: float = 0.0, uid: int = 1) -> dict:
    return {"update_id": uid, "message": {"chat": {"id": int(chat)}, "date": int(time.time() - age), "text": text}}


class TestTelegramBot(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = make_cfg(Path(self.tmp.name) / "state.json")
        self.dispatcher = MagicMock()
        self.dispatcher.dispatch.return_value = {"sent": True}
        self.dispatcher.acknowledge.return_value = True
        self.engine = WatcherEngine(self.cfg, MockCineplexClient(), self.dispatcher)
        self.tg = FakeTelegram()
        self.bot = TelegramBot(self.engine, self.dispatcher, session=self.tg)  # type: ignore[arg-type]

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_ignores_strangers_and_stale_messages(self) -> None:
        self.bot.handle_update(msg("/status", chat="111"))
        self.bot.handle_update(msg("/status", age=3600))
        self.assertEqual(self.tg.sent(), [])

    def test_status_before_and_after_a_cycle(self) -> None:
        self.bot.handle_update(msg("/status"))
        self.assertIn("Last check: not yet", self.tg.last_text())
        self.engine.run_once()
        self.bot.handle_update(msg("/status"))
        text = self.tg.last_text()
        self.assertIn("✅ OK", text)
        self.assertIn("18 Dec: 3 show(s)", text)
        self.assertIn("Best seats seen", text)

    def test_shows_lists_with_book_buttons(self) -> None:
        self.bot.handle_update(msg("/shows"))
        self.assertIn("No Doomsday shows on sale yet", self.tg.last_text())
        self.engine.run_once()
        self.bot.handle_update(msg("/shows"))
        payload = self.tg.sent()[-1]
        self.assertEqual(len(payload["reply_markup"]["inline_keyboard"]), 3)
        self.assertIn("7:30 PM", payload["text"])

    def test_seats_runs_live_check_and_ranks_best_first(self) -> None:
        self.engine.run_once()
        self.bot.handle_update(msg("/seats 18"))
        texts = [p["text"] for p in self.tg.sent()]
        self.assertTrue(texts[-2].startswith("🔎"))
        report = texts[-1]
        self.assertIn("Best 3 together", report)
        first_show_line = report.splitlines()[2]
        self.assertIn("H9, H10, H11", first_show_line)

    def test_seats_bad_day(self) -> None:
        self.engine.run_once()
        self.bot.handle_update(msg("/seats 31"))
        self.assertIn("Couldn't read the day", self.tg.last_text())

    def test_pause_mutes_alerts_and_resume_restores(self) -> None:
        self.bot.handle_update(msg("/pause"))
        events = self.engine.run_once()
        self.assertEqual([e.event_type for e in events], ["DROP"])
        self.dispatcher.dispatch.assert_not_called()
        log = load_state(self.cfg.watch.state_file)["delivery_log"]
        self.assertEqual(log[-1]["channels"], {"muted": True})
        self.bot.handle_update(msg("/resume"))
        self.engine.run_once()
        self.assertFalse(self.engine.paused)

    def test_group_and_pref_change_settings_and_reset_baseline(self) -> None:
        self.engine.run_once()
        self.assertTrue(load_state(self.cfg.watch.state_file)["best_seat"])
        self.bot.handle_update(msg("/group 4"))
        self.bot.handle_update(msg("/pref middle"))
        st = load_state(self.cfg.watch.state_file)
        self.assertEqual(st["settings"], {"group_size": 4, "preference": "middle"})
        self.assertEqual(st["best_seat"], {})
        # Survives a restart: a fresh engine picks the overrides up from state.
        cfg2 = make_cfg(Path(self.cfg.watch.state_file))
        engine2 = WatcherEngine(cfg2, MockCineplexClient(), self.dispatcher)
        engine2.run_once()
        self.assertEqual((cfg2.seats.group_size, cfg2.seats.preference), (4, "middle"))

    def test_group_rejects_bad_values(self) -> None:
        self.bot.handle_update(msg("/group 50"))
        self.assertIn("Usage: /group", self.tg.last_text())

    def test_stop_and_silence_button_acknowledge(self) -> None:
        self.bot.handle_update(msg("/stop"))
        self.assertIn("silenced", self.tg.last_text())
        self.bot.handle_update(
            {"update_id": 9, "callback_query": {"id": "cb1", "data": "silence", "message": {"chat": {"id": int(CHAT)}}}}
        )
        self.assertEqual(self.dispatcher.acknowledge.call_count, 2)
        self.assertEqual(self.tg.calls[-1][0], "answerCallbackQuery")

    def test_poll_persists_offset(self) -> None:
        self.tg.queue = [msg("/help", uid=41)]
        self.assertEqual(self.bot.poll(0), 1)
        self.assertEqual(load_state(self.cfg.watch.state_file)["telegram_offset"], 42)
        bot2 = TelegramBot(self.engine, self.dispatcher, session=self.tg)  # type: ignore[arg-type]
        self.assertEqual(bot2.offset, 42)

    def test_unknown_and_plain_text(self) -> None:
        self.bot.handle_update(msg("/dance"))
        self.assertIn("Unknown command", self.tg.last_text())
        self.bot.handle_update(msg("hello"))
        self.assertIn("/help", self.tg.last_text())

    def test_resolve_day(self) -> None:
        dates = ["2026-12-16", "2026-12-18"]
        self.assertEqual(_resolve_day("18", dates), "2026-12-18")
        self.assertEqual(_resolve_day("2026-12-19", dates), "2026-12-19")
        self.assertIsNone(_resolve_day("31", dates))


class TestAcknowledge(unittest.TestCase):
    def test_ack_stops_escalation_and_new_alert_rearms(self) -> None:
        from src.models import DiffEvent
        from src.notifier import AlertDispatcher

        cfg = AlertsConfig(telegram=False, ntfy_topic="t", escalate_after_minutes=0.01, max_escalations=4)
        session = MagicMock()
        d = AlertDispatcher(cfg, session=session)
        ev = DiffEvent(event_type="DROP", watch_key="k", cinema_id="c", date="2026-12-18", showtimes=())
        d.dispatch(ev, cinema_name="X")
        self.assertTrue(d.acknowledge())
        time.sleep(1.0)
        self.assertEqual(session.post.call_count, 1, "no repeats after /stop")
        d.dispatch(ev, cinema_name="X")
        time.sleep(1.5)
        self.assertGreater(session.post.call_count, 2, "a new alert rings again")
        d.close()


if __name__ == "__main__":
    unittest.main()
