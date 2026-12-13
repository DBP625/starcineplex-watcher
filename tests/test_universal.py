"""Universal watcher: any movie x any branch, managed from Telegram."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from typing import Optional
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
from src.models import MovieListing, Showtime
from src.telegram_bot import TelegramBot
from tests.fixtures import make_hall_payload
from tests.test_telegram_bot import FakeTelegram
from src.api_client import normalise_seats
from watcher import WatcherEngine

CHAT = "1234567890"
BALI, FINLAY = "v-bali", "v-finlay"
DOOM, DUNE = "m-doom", "m-dune"


class FakeKichole:
    """Multi-branch source shaped like KicholeCineplexClient."""

    def __init__(self) -> None:
        self.shows: dict[str, list[Showtime]] = {DOOM: [], DUNE: []}
        self.fail: set[str] = set()

    def venue_id(self) -> str:
        return BALI

    def venues(self) -> list[dict]:
        return [
            {"id": BALI, "name": "Bali Arcade, Chattogram", "slug": "bali-arcade"},
            {"id": FINLAY, "name": "Finlay Square, Chattogram", "slug": "finlay"},
        ]

    def catalog(self) -> list[MovieListing]:
        return [
            MovieListing(title="Avengers: Doomsday", movie_id=DOOM, is_coming_soon=True),
            MovieListing(title="Dune: Part Three", movie_id=DUNE),
        ]

    def movies(self) -> list[MovieListing]:
        return self.catalog()

    def movie_shows(self, movie_id: str, venue_ids: list[str]) -> list[Showtime]:
        if movie_id in self.fail:
            raise RuntimeError("network down")
        return [s for s in self.shows[movie_id] if s.cinema_id in venue_ids]

    def showtimes(self, *a, **k):  # pragma: no cover - not used for multi-branch
        raise AssertionError("per-date queries should not be used")

    def seat_plan(self, show_id: str, cinema_id: str = "", date: str = ""):
        return normalise_seats(make_hall_payload(), show_id=show_id)

    def close(self) -> None:
        pass


def show(sid: str, movie: str, title: str, venue: str, date: str, time_: str = "7:30 PM") -> Showtime:
    return Showtime(show_id=sid, title=title, cinema_id=venue, date=date, time=time_, movie_id=movie,
                    booking_url=f"https://starcineplex.com/shows/{sid}/seats", raw={"time": "19:30"})


def cfg_for(path: Path) -> AppConfig:
    return AppConfig(
        movie=MovieConfig(title_match=["doomsday"], site_movie_id=DOOM, title="Avengers: Doomsday"),
        watch=WatchConfig(cinema_id="chattogram", cinema_name="Star Cineplex Chattogram (Bali Arcade)",
                          cinema_match=["chattogram"], dates=[], state_file=str(path)),
        seats=SeatsConfig(),
        alerts=AlertsConfig(telegram_bot_token="T", telegram_chat_id=CHAT),
        endpoints=EndpointsConfig(),
        playwright=PlaywrightConfig(enabled=False),
    )


def msg(text: str, uid: int = 1) -> dict:
    return {"update_id": uid, "message": {"chat": {"id": int(CHAT)}, "date": int(time.time()), "text": text}}


def tap(data: str) -> dict:
    return {"update_id": 5, "callback_query": {"id": "cb", "data": data,
                                               "message": {"message_id": 7, "chat": {"id": int(CHAT)}}}}


class TestUniversal(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = cfg_for(Path(self.tmp.name) / "state.json")
        self.src = FakeKichole()
        self.dispatcher = MagicMock()
        self.dispatcher.dispatch.return_value = {"sent": True}
        self.engine = WatcherEngine(self.cfg, self.src, self.dispatcher)
        self.tg = FakeTelegram()
        self.bot = TelegramBot(self.engine, self.dispatcher, session=self.tg)  # type: ignore[arg-type]

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_default_watch_is_config_movie_and_alert_names_it(self) -> None:
        self.src.shows[DOOM] = [show("d1", DOOM, "Avengers: Doomsday", BALI, "2099-12-16")]
        events = self.engine.run_once()
        self.assertEqual([(e.event_type, e.movie_title) for e in events], [("DROP", "Avengers: Doomsday")])
        self.assertEqual(events[0].watch_key, f"{DOOM}|{BALI}|2099-12-16")
        self.assertIn("Bali Arcade", events[0].cinema_name)

    def test_watch_already_on_sale_movie_is_silent_then_alerts_on_new_show(self) -> None:
        self.src.shows[DUNE] = [show("x1", DUNE, "Dune: Part Three", BALI, "2099-12-15")]
        self.bot.handle_update(msg("/watch dune"))
        self.assertIn("Watching Dune: Part Three", self.tg.last_text())
        self.assertEqual(self.engine.run_once(), [], "already on sale => baseline, no alarm")
        self.assertNotIn("baseline", str(load_state(self.cfg.watch.state_file)["settings"]["watches"]))
        self.src.shows[DUNE].append(show("x2", DUNE, "Dune: Part Three", BALI, "2099-12-15", "10:30 PM"))
        events = self.engine.run_once()
        self.assertEqual([(e.event_type, e.movie_title) for e in events], [("NEW_SHOWTIME", "Dune: Part Three")])

    def test_movies_buttons_toggle_watch(self) -> None:
        self.bot.handle_update(msg("/movies"))
        kb = self.tg.sent()[-1]["reply_markup"]["inline_keyboard"]
        labels = [row[0]["text"] for row in kb]
        self.assertIn("✅ Avengers: Doomsday", labels)
        self.assertIn("➕ Dune: Part Three", labels)
        self.bot.handle_update(tap(f"w:{DUNE}"))
        self.assertEqual({w["movie_id"] for w in self.engine.watches(load_state(self.cfg.watch.state_file))}, {DOOM, DUNE})
        edited = [p for m, p in self.tg.calls if m == "editMessageText"][-1]
        self.assertIn("✅ Dune: Part Three", str(edited["reply_markup"]))
        self.bot.handle_update(tap(f"w:{DOOM}"))
        self.assertEqual([w["movie_id"] for w in self.engine.watches(load_state(self.cfg.watch.state_file))], [DUNE])

    def test_unwatch_forgets_state(self) -> None:
        self.src.shows[DOOM] = [show("d1", DOOM, "Avengers: Doomsday", BALI, "2099-12-16")]
        self.engine.run_once()
        self.bot.handle_update(msg("/unwatch doomsday"))
        st = load_state(self.cfg.watch.state_file)
        self.assertEqual(st["settings"]["watches"], [])
        self.assertFalse(any(k.startswith(DOOM) for k in st["snapshots"]))

    def test_branch_toggle_adds_finlay_and_keeps_one(self) -> None:
        self.src.shows[DOOM] = [show("f1", DOOM, "Avengers: Doomsday", FINLAY, "2099-12-16")]
        self.assertEqual(self.engine.run_once(), [], "Finlay not selected yet")
        self.bot.handle_update(tap(f"b:{FINLAY}"))
        events = self.engine.run_once()
        self.assertEqual([e.cinema_name for e in events], ["Star Cineplex Finlay Square, Chattogram"])
        self.bot.handle_update(tap(f"b:{BALI}"))
        self.bot.handle_update(tap(f"b:{FINLAY}"))  # would leave zero branches
        self.assertEqual(self.engine.venue_ids(load_state(self.cfg.watch.state_file)), [FINLAY])

    def test_one_movie_failing_does_not_blind_the_others(self) -> None:
        self.bot.handle_update(msg("/watch dune"))
        self.engine.run_once()
        self.src.fail = {DOOM}
        self.src.shows[DUNE] = [show("x1", DUNE, "Dune: Part Three", BALI, "2099-12-15")]
        events = self.engine.run_once()
        self.assertTrue(self.engine.last_cycle_ok)
        self.assertEqual([e.movie_title for e in events], ["Dune: Part Three"])

    def test_seat_rechecks_are_spread_out_and_new_tickets_go_first(self) -> None:
        self.cfg.watch.seat_recheck_seconds = 300
        self.bot.handle_update(msg("/watch dune"))
        self.engine.run_once()
        days = ["2099-12-16", "2099-12-17", "2099-12-18"]
        self.src.shows[DOOM] = [
            show(f"d{d}{i}", DOOM, "Avengers: Doomsday", BALI, d) for d in days for i in range(3)
        ]
        self.assertEqual(len(self.engine.run_once()), 3)

        checked: list[str] = []
        real = self.src.seat_plan
        self.src.seat_plan = lambda show_id, **k: checked.append(show_id) or real(show_id, **k)
        self.engine.run_once()
        self.assertEqual(checked, [], "maps were just read for the drop alerts")

        for k in self.engine._seat_checked_at:
            self.engine._seat_checked_at[k] -= 301
        per_cycle = []
        for _ in range(4):
            checked.clear()
            self.engine.run_once()
            per_cycle.append(len(checked))
        self.assertEqual(per_cycle, [3, 3, 3, 0], "one group per cycle, each rechecked once")

        for k in self.engine._seat_checked_at:
            self.engine._seat_checked_at[k] -= 301
        self.src.shows[DUNE] = [show("new", DUNE, "Dune: Part Three", BALI, "2099-12-19")]
        checked.clear()
        events = self.engine.run_once()
        self.assertEqual([e.movie_title for e in events], ["Dune: Part Three"])
        self.assertEqual(checked[0], "new", "new tickets are handled before routine rechecks")

    def test_list_shows_and_seats_across_movies(self) -> None:
        self.bot.handle_update(msg("/watch dune"))
        self.engine.run_once()
        self.src.shows[DOOM] = [show("d1", DOOM, "Avengers: Doomsday", BALI, "2099-12-16")]
        self.src.shows[DUNE] = [show("x1", DUNE, "Dune: Part Three", BALI, "2099-12-16")]
        self.engine.run_once()
        self.bot.handle_update(msg("/list"))
        self.assertIn("Dune: Part Three — on sale: 16 Dec (1)", self.tg.last_text())
        self.bot.handle_update(msg("/shows dune"))
        self.assertNotIn("Doomsday", self.tg.last_text())
        self.bot.handle_update(msg("/seats 16 dune"))
        self.assertIn("Dune: Part Three 7:30 PM", self.tg.last_text())
        self.assertNotIn("Avengers", self.tg.last_text())


if __name__ == "__main__":
    unittest.main()
