"""Interactive Telegram bot: answers commands from your chat between poll cycles.

No webhook server needed: the watcher long-polls Telegram's getUpdates while it waits for the
next cycle, so this works the same on a PC and on GitHub Actions. Only the configured
TELEGRAM_CHAT_ID is answered; anyone else who finds the bot is ignored.

Commands:
    /movies             catalogue with tap-to-watch buttons
    /watch <name>       start watching a movie        /unwatch <name>  stop
    /list               your watch list and what's on sale
    /branch             choose cinemas (tap to toggle)
    /status             watcher health and settings
    /shows [movie]      open showtimes with Book buttons
    /seats [day] [movie]  live best-seat check, e.g. /seats 18 or /seats dune
    /stop               silence a repeating alarm (also the 🔕 button on alerts)
    /pause, /resume     mute / unmute ticket alerts
    /group N            seats needed together (1-10)
    /pref back|middle|front
    /help
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional

import requests

from src.differ import load as load_state, save as save_state
from src.notifier import SILENCE_CALLBACK, format_date_human

logger = logging.getLogger(__name__)

STALE_MESSAGE_SECONDS = 600  # ignore commands older than this when a run starts
MAX_SEAT_CHECKS = 8          # live seat-map fetches per /seats request
MAX_BUTTONS = 20
PREFERENCES = ("back", "middle", "front")

COMMANDS = [
    ("movies", "All movies — tap to watch / unwatch"),
    ("watch", "Watch a movie, e.g. /watch dune"),
    ("unwatch", "Stop watching, e.g. /unwatch dune"),
    ("list", "Your watch list and what's on sale"),
    ("branch", "Choose cinemas (tap to toggle)"),
    ("status", "Watcher health and settings"),
    ("shows", "Open showtimes with Book buttons"),
    ("seats", "Live best seats, e.g. /seats 18 or /seats dune"),
    ("stop", "Silence a repeating alarm"),
    ("pause", "Mute ticket alerts"),
    ("resume", "Unmute ticket alerts"),
    ("group", "Seats needed together, e.g. /group 4"),
    ("pref", "Where to sit: /pref back | middle | front"),
    ("help", "List commands"),
]

Button = dict[str, str]  # {"text":..., "url":...} or {"text":..., "callback_data":...}


class TelegramBot:
    def __init__(
        self,
        engine: Any,
        dispatcher: Any,
        health: Any = None,
        session: Optional[requests.Session] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.engine = engine
        self.cfg = engine.cfg
        self.dispatcher = dispatcher
        self.health = health
        self.token = self.cfg.alerts.telegram_bot_token
        self.chat_id = str(self.cfg.alerts.telegram_chat_id)
        # Own session: the alarm escalation threads use the dispatcher's.
        self.session = session or requests.Session()
        self.clock = clock
        self.started_at = clock()
        self.offset: Optional[int] = load_state(self.cfg.watch.state_file).get("telegram_offset")
        self._warned_strangers: set[str] = set()

    # --------------------------------------------------------------- transport
    def _api(self, method: str, http_timeout: float = 15.0, **payload: Any) -> Any:
        url = f"https://api.telegram.org/bot{self.token}/{method}"
        resp = self.session.post(url, json=payload, timeout=http_timeout)
        data = resp.json()
        if not data.get("ok"):
            raise RuntimeError(f"Telegram {method} failed: {data.get('description')}")
        return data.get("result")

    def send(self, text: str, buttons: Optional[list[Button]] = None) -> None:
        payload: dict[str, Any] = {"chat_id": self.chat_id, "text": text, "disable_web_page_preview": True}
        if buttons:
            payload["reply_markup"] = _keyboard(buttons)
        try:
            self._api("sendMessage", **payload)
        except Exception as exc:
            logger.error("Telegram reply failed: %s", exc)

    def _edit(self, message: dict[str, Any], text: str, buttons: list[Button]) -> None:
        try:
            self._api(
                "editMessageText",
                chat_id=self.chat_id,
                message_id=message.get("message_id"),
                text=text,
                reply_markup=_keyboard(buttons),
            )
        except Exception as exc:
            logger.debug("editMessageText failed (%s); sending a new message", exc)
            self.send(text, buttons)

    def _answer(self, cb: dict[str, Any], note: str) -> None:
        try:
            self._api("answerCallbackQuery", callback_query_id=cb["id"], text=note)
        except Exception:
            pass

    def setup(self) -> None:
        """Register the command menu shown when you type '/' in the chat."""
        try:
            self._api("setMyCommands", commands=[{"command": c, "description": d} for c, d in COMMANDS])
        except Exception as exc:
            logger.warning("Could not register Telegram command menu: %s", exc)

    def poll(self, wait_seconds: float) -> int:
        """Long-poll Telegram for up to `wait_seconds` and handle what arrives. Returns updates handled."""
        params: dict[str, Any] = {
            "timeout": max(0, int(wait_seconds)),
            "allowed_updates": ["message", "callback_query"],
        }
        if self.offset is not None:
            params["offset"] = self.offset
        try:
            updates = self._api("getUpdates", http_timeout=wait_seconds + 15, **params) or []
        except Exception as exc:
            logger.warning("Telegram getUpdates failed: %s", exc)
            time.sleep(min(wait_seconds, 5.0))
            return 0

        for upd in updates:
            self.offset = int(upd["update_id"]) + 1
            try:
                self.handle_update(upd)
            except Exception:
                logger.exception("Telegram command handling failed")
        if updates:
            self._update_state(lambda st: st.__setitem__("telegram_offset", self.offset))
        return len(updates)

    # ---------------------------------------------------------------- routing
    def handle_update(self, upd: dict[str, Any]) -> None:
        cb = upd.get("callback_query")
        if cb:
            message = cb.get("message") or {}
            if str((message.get("chat") or {}).get("id") or "") != self.chat_id:
                return
            data = str(cb.get("data") or "")
            if data == SILENCE_CALLBACK:
                was_ringing = self.dispatcher.acknowledge()
                self._answer(cb, "Alarm silenced" if was_ringing else "No alarm was ringing")
            elif data.startswith("w:"):
                self._answer(cb, self._toggle_watch(data[2:]))
                text, buttons = self._movies_view()
                self._edit(message, text, buttons)
            elif data.startswith("b:"):
                self._answer(cb, self._toggle_branch(data[2:]))
                text, buttons = self._branch_view()
                self._edit(message, text, buttons)
            return

        msg = upd.get("message") or {}
        chat = str((msg.get("chat") or {}).get("id") or "")
        if chat != self.chat_id:
            if chat and chat not in self._warned_strangers:
                self._warned_strangers.add(chat)
                logger.warning("Ignoring Telegram message from unknown chat %s", chat)
            return
        if float(msg.get("date") or 0) < self.started_at - STALE_MESSAGE_SECONDS:
            return  # sent while no watcher was running; don't replay old commands

        text = str(msg.get("text") or "").strip()
        if not text.startswith("/"):
            self.send("Send /help to see what I can do.")
            return
        parts = text.split()
        cmd = parts[0][1:].split("@", 1)[0].lower()
        args = parts[1:]
        handler = getattr(self, f"cmd_{cmd}", None)
        if handler is None:
            self.send(f"Unknown command /{cmd}. Send /help.")
            return
        logger.info("Telegram command: %s", text)
        handler(args)

    # ------------------------------------------------------- watch list / branches
    def _state(self) -> dict[str, Any]:
        return load_state(self.cfg.watch.state_file)

    def _watches(self) -> list[dict[str, Any]]:
        return self.engine.watches(self._state())

    def _watched_ids(self) -> set[str]:
        return {str(w.get("movie_id")) for w in self._watches() if w.get("movie_id")}

    def _catalog(self) -> list[Any]:
        try:
            return [m for m in self.engine.catalog() if m.movie_id]
        except Exception as exc:
            logger.warning("Catalogue unavailable: %s", exc)
            return []

    def _toggle_watch(self, movie_id: str) -> str:
        if movie_id in self._watched_ids():
            return self._unwatch_ids({movie_id})
        movie = next((m for m in self._catalog() if m.movie_id == movie_id), None)
        if movie is None:
            return "That movie is no longer listed"
        return self._watch_movie(movie)

    def _watch_movie(self, movie: Any) -> str:
        entry = {"movie_id": movie.movie_id, "title": movie.title, "match": [], "baseline": True}

        def apply(st: dict[str, Any]) -> None:
            watches = self.engine.watches(st)
            if movie.movie_id not in {str(w.get("movie_id")) for w in watches}:
                watches.append(entry)
            _settings(st)["watches"] = watches

        self._update_state(apply)
        return f"Watching {movie.title}"

    def _unwatch_ids(self, movie_ids: set[str]) -> str:
        removed: list[str] = []

        def apply(st: dict[str, Any]) -> None:
            keep = []
            for w in self.engine.watches(st):
                key = str(w.get("movie_id") or ((w.get("match") or [""])[0])).lower()
                if key in movie_ids or str(w.get("movie_id")) in movie_ids:
                    removed.append(str(w.get("title") or key))
                    _forget(st, key)
                else:
                    keep.append(w)
            _settings(st)["watches"] = keep

        self._update_state(apply)
        return f"Stopped watching {', '.join(removed)}" if removed else "Not on your watch list"

    def _toggle_branch(self, venue_id: str) -> str:
        names = {v["id"]: v["name"] for v in self.engine.all_venues()}
        if venue_id not in names:
            return "Unknown branch"
        result = ""

        def apply(st: dict[str, Any]) -> None:
            nonlocal result
            ids = self.engine.venue_ids(st)
            if venue_id in ids:
                if len(ids) == 1:
                    result = "Keep at least one branch"
                    return
                ids.remove(venue_id)
                result = f"Removed {names[venue_id]}"
            else:
                ids.append(venue_id)
                result = f"Added {names[venue_id]}"
            _settings(st)["venues"] = ids

        self._update_state(apply)
        return result

    def _movies_view(self) -> tuple[str, list[Button]]:
        movies = self._catalog()
        if not movies:
            return "Couldn't load the movie list right now. Try again in a minute.", []
        watched = self._watched_ids()
        now = [m for m in movies if not m.is_coming_soon]
        soon = [m for m in movies if m.is_coming_soon]
        lines = ["🎬 Star Cineplex movies — tap to watch / unwatch", ""]
        if now:
            lines.append("Now showing: " + ", ".join(m.title for m in now))
        if soon:
            lines.append("Coming soon: " + ", ".join(m.title for m in soon))
        buttons = [
            {"text": f"{'✅' if m.movie_id in watched else '➕'} {m.title}", "callback_data": f"w:{m.movie_id}"}
            for m in (soon + now)[:40]
        ]
        return "\n".join(lines), buttons

    def _branch_view(self) -> tuple[str, list[Button]]:
        venues = self.engine.all_venues()
        if not venues:
            return f"This setup watches one cinema: {self.cfg.watch.cinema_name}", []
        selected = set(self.engine.venue_ids(self._state()))
        lines = ["📍 Branches — tap to add / remove", ""]
        lines += [f"{'✅' if v['id'] in selected else '▫️'} {v['name']}" for v in venues]
        buttons = [
            {"text": f"{'✅' if v['id'] in selected else '➕'} {v['name']}", "callback_data": f"b:{v['id']}"}
            for v in venues
        ]
        return "\n".join(lines), buttons

    # --------------------------------------------------------------- commands
    def cmd_start(self, args: list[str]) -> None:
        self.cmd_help(args)

    def cmd_help(self, args: list[str]) -> None:
        lines = ["🎬 Star Cineplex Watcher commands", ""]
        lines += [f"/{c} — {d}" for c, d in COMMANDS]
        self.send("\n".join(lines))

    def cmd_movies(self, args: list[str]) -> None:
        text, buttons = self._movies_view()
        self.send(text, buttons)

    def cmd_watch(self, args: list[str]) -> None:
        if not args:
            self.cmd_movies(args)
            return
        query = " ".join(args).lower()
        hits = [m for m in self._catalog() if query in m.title.lower()]
        if not hits:
            self.send(f"No Star Cineplex movie matches {query!r}. Send /movies to see the list.")
        elif len(hits) == 1:
            m = hits[0]
            if m.movie_id in self._watched_ids():
                self.send(f"Already watching {m.title}.")
                return
            self._watch_movie(m)
            self.send(
                f"👀 Watching {m.title}. I'll alert you when tickets open or new shows/better seats appear "
                f"at your branches. Anything already on sale: /shows"
            )
        else:
            buttons = [{"text": f"➕ {m.title}", "callback_data": f"w:{m.movie_id}"} for m in hits[:MAX_BUTTONS]]
            self.send(f"Several movies match {query!r} — tap one:", buttons)

    def cmd_unwatch(self, args: list[str]) -> None:
        watches = self._watches()
        if not watches:
            self.send("Your watch list is empty.")
            return
        if not args:
            buttons = [
                {"text": f"✖ {w.get('title')}", "callback_data": f"w:{w['movie_id']}"}
                for w in watches
                if w.get("movie_id")
            ]
            self.send("Tap a movie to stop watching it:", buttons)
            return
        query = " ".join(args).lower()
        hits = [w for w in watches if query in str(w.get("title") or "").lower()]
        if not hits:
            self.send(f"Nothing on your watch list matches {query!r}. Send /list.")
            return
        keys = {str(w.get("movie_id") or (w.get("match") or [""])[0]).lower() for w in hits}
        self.send("🗑 " + self._unwatch_ids(keys) + ".")

    def cmd_list(self, args: list[str]) -> None:
        watches = self._watches()
        if not watches:
            self.send("Your watch list is empty. Send /movies to add one.")
            return
        lines = ["👀 Watching", ""]
        for t in self.engine.targets(self._state()):
            lines.append(f"• {t.title} — {self._sale_summary(t.key)}")
        venues = self.engine.last_venues or self.engine.venues(self._state())
        lines += ["", "Branches: " + "; ".join(_short_venue(v.name) for v in venues)]
        self.send("\n".join(lines))

    def cmd_branch(self, args: list[str]) -> None:
        text, buttons = self._branch_view()
        self.send(text, buttons)

    def cmd_status(self, args: list[str]) -> None:
        e = self.engine
        st = self._state()
        settings = st.get("settings") or {}
        now = datetime.now(timezone.utc)

        if e.last_check_at is None:
            check = "not yet"
        else:
            ago = int((now - e.last_check_at).total_seconds())
            check = f"{e.last_check_at.astimezone().strftime('%H:%M:%S')} ({ago}s ago)"
        if e.last_cycle_ok:
            health = "✅ OK"
        else:
            fails = getattr(self.health, "consecutive_failures", 0)
            health = f"❌ failing ({fails} cycle(s)): {e.last_cycle_error[:120]}"

        lines = ["🎬 Star Cineplex Watcher", "", f"Last check: {check} {health}"]
        targets = e.targets(st)
        lines.append("Watching: " + ("; ".join(f"{t.title} ({self._sale_summary(t.key)})" for t in targets) or "nothing"))
        venues = e.last_venues or e.venues(st)
        lines.append("Branches: " + "; ".join(_short_venue(v.name) for v in venues))
        lines += [
            f"Alerts: {'⏸ PAUSED' if settings.get('paused') else '🔔 ON'}",
            f"Seats: {self.cfg.seats.group_size} together, prefer {self.cfg.seats.preference}",
        ]
        until = self.cfg.watch.watch_until
        if until is not None:
            lines.append(f"Watching until: {until.strftime('%d %b %H:%M')}")
        self.send("\n".join(lines))

    def cmd_shows(self, args: list[str]) -> None:
        needle = " ".join(args).lower()
        groups = [
            g
            for g in self.engine.last_groups.values()
            if g.shows and needle in g.target.title.lower()
        ]
        if not groups:
            what = f"matching {needle!r}" if needle else "for your watch list"
            self.send(f"No shows on sale {what} at your branches yet. I'll alert you the minute they appear.")
            return
        groups.sort(key=lambda g: (g.target.title, g.date, g.venue.name))
        lines: list[str] = ["🎟 Open showtimes"]
        buttons: list[Button] = []
        current = None
        for g in groups:
            if g.target.title != current:
                current = g.target.title
                lines += ["", f"🎬 {current}"]
            for s in g.shows:
                seats = f", {s.available_seats} left" if s.available_seats is not None else ""
                label = f"{_short_date(g.date)} {s.time}{' · ' + s.hall if s.hall else ''}"
                lines.append(f"• {label} — {_short_venue(g.venue.name)}{seats}")
                if s.booking_url and len(buttons) < MAX_BUTTONS:
                    buttons.append({"text": f"Book {g.target.title[:18]} {label}", "url": s.booking_url})
        self.send("\n".join(lines), buttons)

    def cmd_seats(self, args: list[str]) -> None:
        known = sorted({g.date for g in self.engine.last_groups.values()})
        date = _resolve_day(args[0], known) if args else None
        if args and date is None and (args[0].isdigit() or args[0][:4].isdigit()):
            self.send(f"No open shows on day {args[0]!r}. Try /seats 18 or /seats 2026-12-18 (or /shows).")
            return
        movie = " ".join(args[1:] if date else args) or None
        if not any(g.shows for g in self.engine.last_groups.values()):
            self.send("Nothing on your watch list is on sale yet, so there are no seat maps to check.")
            return
        self.send("🔎 Checking live seat maps…")
        day, report = self.engine.live_seat_report(date=date, movie=movie, max_shows=MAX_SEAT_CHECKS)
        if not report:
            bits = [f"on {_short_date(date)}" if date else "", f"for {movie!r}" if movie else ""]
            self.send(f"No open shows {' '.join(b for b in bits if b)}.".replace("  ", " "))
            return
        g_size = self.cfg.seats.group_size
        lines = [f"💺 Best {g_size} together — {format_date_human(day or '')}", ""]
        buttons: list[Button] = []
        ranked = sorted(report, key=lambda r: -(r[2].best.score if r[2] else -1))
        for grp, show, rec, status in ranked:
            head = f"{grp.target.title} {show.time}{' · ' + show.hall if show.hall else ''} ({_short_venue(grp.venue.name)})"
            if rec is not None:
                lines.append(f"{head}: {rec.best.label} — {rec.best.score:.0f}/100, {rec.best.reason}")
                if rec.backups:
                    lines.append("   backups: " + " | ".join(b.label for b in rec.backups))
            elif status == "private":
                lines.append(f"{head}: seat map needs login — open it directly")
            elif status == "no_group":
                lines.append(f"{head}: no {g_size} seats together left")
            else:
                lines.append(f"{head}: seat map unavailable")
            if show.booking_url and len(buttons) < MAX_BUTTONS:
                buttons.append({"text": f"Book {grp.target.title[:18]} {show.time}", "url": show.booking_url})
        self.send("\n".join(lines), buttons)

    def cmd_stop(self, args: list[str]) -> None:
        was_ringing = self.dispatcher.acknowledge()
        self.send("🔕 Alarm silenced." if was_ringing else "No alarm is ringing. (Alerts stay on — /pause mutes them.)")

    def cmd_pause(self, args: list[str]) -> None:
        self._update_state(lambda st: _settings(st).__setitem__("paused", True))
        self.dispatcher.acknowledge()
        self.send("⏸ Ticket alerts paused. I'm still watching in the background. /resume to turn them back on.")

    def cmd_resume(self, args: list[str]) -> None:
        self._update_state(lambda st: _settings(st).__setitem__("paused", False))
        self.send("🔔 Ticket alerts are back on.")

    def cmd_group(self, args: list[str]) -> None:
        try:
            n = int(args[0])
            if not 1 <= n <= 10:
                raise ValueError
        except (IndexError, ValueError):
            self.send(f"Usage: /group N (1–10). Currently {self.cfg.seats.group_size}.")
            return
        self._change_seat_setting("group_size", n)
        self.cfg.seats.group_size = n
        self.send(f"👥 Now looking for {n} seats together. Send /seats to see the best right now.")

    def cmd_pref(self, args: list[str]) -> None:
        pref = args[0].lower() if args else ""
        if pref not in PREFERENCES:
            self.send(f"Usage: /pref back | middle | front. Currently {self.cfg.seats.preference}.")
            return
        self._change_seat_setting("preference", pref)
        self.cfg.seats.preference = pref
        self.send(f"🎯 Now preferring {pref} rows. Send /seats to see the best right now.")

    # ---------------------------------------------------------------- helpers
    def _sale_summary(self, target_key: str) -> str:
        groups = [g for g in self.engine.last_groups.values() if g.target.key == target_key and g.shows]
        if not groups:
            return "not on sale yet"
        per_date: dict[str, int] = {}
        for g in groups:
            per_date[g.date] = per_date.get(g.date, 0) + len(g.shows)
        return "on sale: " + ", ".join(f"{_short_date(d)} ({n})" for d, n in sorted(per_date.items()))

    def _change_seat_setting(self, key: str, value: Any) -> None:
        def apply(st: dict[str, Any]) -> None:
            _settings(st)[key] = value
            # Scores under the old rules aren't comparable: start a fresh baseline so the
            # next cycle doesn't fire a bogus "better seats" alert.
            st["best_seat"] = {}
            st["best_block"] = {}

        self._update_state(apply)

    def _update_state(self, fn: Callable[[dict[str, Any]], Any]) -> None:
        st = load_state(self.cfg.watch.state_file)
        fn(st)
        save_state(st, self.cfg.watch.state_file)


def _keyboard(buttons: list[Button]) -> dict[str, Any]:
    return {"inline_keyboard": [[b] for b in buttons]}


def _settings(state: dict[str, Any]) -> dict[str, Any]:
    s = state.get("settings")
    if not isinstance(s, dict):
        s = state["settings"] = {}
    return s


def _forget(state: dict[str, Any], target_key: str) -> None:
    """Drop snapshots / best seats / alert marks of an unwatched movie."""
    prefix = f"{target_key}|"
    for section in ("snapshots", "best_seat", "best_block", "alerted"):
        table = state.get(section)
        if isinstance(table, dict):
            for k in [k for k in table if k.startswith(prefix)]:
                del table[k]


def _short_venue(name: str) -> str:
    return name.replace("Star Cineplex ", "")


def _short_date(iso: Optional[str]) -> str:
    try:
        return datetime.strptime(str(iso), "%Y-%m-%d").strftime("%d %b").lstrip("0")
    except ValueError:
        return str(iso)


def _resolve_day(arg: str, known_dates: list[str]) -> Optional[str]:
    """'18' / '2026-12-18' -> an ISO date (day numbers are matched against known dates)."""
    arg = arg.strip()
    try:
        return datetime.strptime(arg, "%Y-%m-%d").date().isoformat()
    except ValueError:
        pass
    if arg.isdigit():
        day = int(arg)
        for d in sorted(set(known_dates)):
            if d[-2:].isdigit() and int(d[-2:]) == day:
                return d
    return None
