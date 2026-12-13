# Star Cineplex Ticket Watcher

A personal Telegram bot that watches **any movie at any Star Cineplex branch** (Bangladesh) and alerts you the minute tickets go on sale, with the best seats already picked and a one-tap **Book** link.

It looks for new tickets every 30 seconds, runs free on GitHub Actions (no PC needed) and is controlled from Telegram. It started as a watcher for *Avengers: Doomsday* at Bali Arcade, Chattogram, which is still the default watch.

> **One copy per person.** The bot answers only its owner's Telegram chat. Fork the repository and run your own copy instead of sharing one bot. Booking and payment stay manual: the bot never touches your account.

## What It Does

- **Watch list from Telegram:** `/movies` lists every now-showing and coming-soon movie; tap to watch. Pick any of the 9 branches with `/branch`.
- **Three alerts per movie, branch and date:**
  1. `DROP`: tickets open for the first time.
  2. `NEW_SHOWTIME`: a new show or hall is added later.
  3. `SEAT_IMPROVED`: cancellations open a seat block more than 6 points better than the best seen.
- **Best seats picked for you:** scores every block of `group_size` seats side by side (row 50%, centre 35%, aisle/edge 10%, row spacing 5%; the back wall row is avoided) and sends the best block plus 2 backups.
- **Hard-to-miss alerts:** a Telegram message with **Book** and 🔕 buttons, plus an ntfy alarm that can ring through Silent / Do Not Disturb and repeats at 0, 3, 6 and 9 minutes until you silence it.
- **No false alarms:** a movie already on sale when you add it is recorded silently; you're alerted only for new showtimes and better seats.
- **Health notices:** if the site can't be reached for 10 checks in a row (about 5 minutes) you get a "watcher is BLIND" notice, and another when it recovers.

## Telegram Commands

| Command | What it does |
|---|---|
| `/movies` | Every Star Cineplex movie; tap ➕ to watch, ✅ to stop |
| `/watch <name>` / `/unwatch <name>` | e.g. `/watch dune` (part of the name is enough) |
| `/list` | Your watch list, what's on sale, your branches |
| `/branch` | Tap branches to add/remove (default: Bali Arcade, Chattogram) |
| `/shows [movie]` | Open showtimes with **Book** buttons |
| `/seats [day] [movie]` | Live best seats, e.g. `/seats`, `/seats 18`, `/seats 18 dune` |
| `/status` | Last check, health, watch list, branches, settings |
| `/stop` or the 🔕 button | Silence a repeating alarm |
| `/pause` / `/resume` | Mute / unmute alerts (watching continues) |
| `/group N` | Seats needed side by side (1–10) |
| `/pref back\|middle\|front` | Where in the hall you prefer to sit |

Settings and the watch list are saved in `state.json` and survive restarts. Commands sent while no watcher is running are ignored after 10 minutes; resend them.

## Set Up Your Own Copy (GitHub only, no PC)

You need a GitHub account, Telegram and (optionally) the ntfy app.

1. **Create a bot:** in Telegram, message [@BotFather](https://t.me/BotFather), send `/newbot` and copy the **bot token**.
2. **Get your chat ID:** send `/start` to your new bot, then message [@userinfobot](https://t.me/userinfobot); it replies with your numeric ID.
3. **Phone alarm (optional, recommended):** install **ntfy**, subscribe to a long random topic name (e.g. `tickets-9x4m2k7p3q`) and allow it to override Do Not Disturb. Anyone who knows the topic can read it, so keep it random.
4. **Fork** this repository (keep it **public**: public repos get free Actions minutes).
5. In your fork: **Settings → Secrets and variables → Actions → New repository secret**. Add:
   - `TELEGRAM_BOT_TOKEN`
   - `TELEGRAM_CHAT_ID`
   - `NTFY_TOPIC` (optional)
6. **Actions** tab → enable workflows → **Star Cineplex Watcher** (left sidebar) → **Run workflow**.
7. After about a minute, send `/movies` to your bot.

Each run looks for new tickets every 30 seconds for about 5.5 hours; ten minutes in, it queues the next run, which starts when the current one ends. The hourly schedule is only a backup, because GitHub often skips scheduled runs. To stop for good: **Actions → Star Cineplex Watcher → ⋯ → Disable workflow**, then cancel the running and queued runs. Cancelling alone just starts the queued run.

### Updating the code

After you push changes, the running job keeps its old code. To switch now, **cancel** the running run, then start a new one from **Star Cineplex Watcher → Run workflow**. Don't use **Re-run jobs**: it re-runs the old code.

Run only **one** copy per bot (GitHub *or* PC, not both): two copies split your Telegram messages and alert twice.

## Run on a PC Instead

```powershell
pip install -r requirements.txt
Copy-Item .env.example .env   # fill in TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, NTFY_TOPIC
python watcher.py --test-alert   # phone should ring; Telegram gets a test message
python watcher.py                # watch until Ctrl+C
```

Useful flags:

| Flag | Effect |
|---|---|
| `--once` | One check, then exit (exit code 1 if nothing could be fetched) |
| `--dry-run` | Print alerts instead of sending (uses `state.dryrun.json`) |
| `--mock` | Use built-in fake data (uses `state.mock.json`) |
| `--max-runtime-minutes N` | Stop after N minutes (used by GitHub Actions) |

## Configuration (`config.yaml`)

- `movie`: the default watch (title, match words, `site_movie_id`). More movies are added from Telegram.
- `watch`: `poll_seconds` (look for new tickets), `seat_recheck_seconds` (re-read seat maps of shows already on sale), optional fixed dates, `wildcard_first_available` (alert on any date), `watch_until`.
- `seats`: `group_size`, `preference`, score weights, `alert_if_better_by` (default 6 points).
- `alerts`: channels, escalation timing, `telegram_commands` (turn the bot's commands off with `false`).
- `endpoints.kichole`: API base, organisation and default branch (Bali Arcade).

## How It Works

starcineplex.com is backed by a JSON API at `api.kichole.com`; no browser is needed.

| Purpose | Endpoint |
|---|---|
| Movie catalogue | `catalog/api/movies?listing=active&orgId=…` |
| Branches | `catalog/api/venues` |
| All shows of a movie (every branch) | `inventory/api/shows?movieId=…` (filtered to your branches) |
| Live seat status | `inventory/api/shows/{show_id}/availability` |
| Booking link in alerts | `https://starcineplex.com/shows/{show_id}/seats` |

Each cycle makes one request per watched movie, plus seat maps: new shows right away, shows already on sale about every 5 minutes (a few per cycle, so it can take longer if you watch many movies). This is an unofficial use of Star Cineplex's site API: don't go below the 30-second interval, and expect to update the client if the site changes.

*Legacy:* `endpoints.provider: "generic"` with `python watcher.py --sniff` and Playwright (`playwright install chromium`) is kept for other sites.

## Running Tests

```powershell
python -m unittest discover -s tests -v
```
