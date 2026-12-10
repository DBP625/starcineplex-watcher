# Doomsday Watcher — Star Cineplex Chattogram

60-second ticket drop watcher + weighted **3-seat back-row recommendation engine** for Star Cineplex Chattogram (Bali Arcade), built from `CineAlert-BD-Teardown-and-Revised-Watcher-Spec.md`.

## What It Does

- **JSON-first + Playwright Fallback:** Hits Star Cineplex JSON endpoints (~1s/cycle) when configured; automatically falls back to headless Chromium (`PlaywrightCineplexClient`) with XHR JSON interception and DOM extraction if endpoints aren't set or break.
- **Precision Watch Key:** Tracks `(movie, cinema_id, date)` with `wildcard_first_available: true` so a surprise early preview date isn't missed.
- **Three Alert Triggers (`state.json`):**
  1. `DROP` — Tickets first become bookable for a date.
  2. `NEW_SHOWTIME` — Second-wave hall/showtime added later.
  3. `SEAT_IMPROVED` — A cancellation or fresh hall opens a 3-seat contiguous block scoring `6+` points higher than the previous best.
- **Seat Scoring Edge:** Scores all contiguous `group_size` (3) blocks using `row (0.50)`, `center (0.35)`, `edge_penalty (0.10)`, `row_space (0.05)`, and `avoid_last_row: true`, returning the best block + 2 non-overlapping backups.
- **Wake-Through-Silent Alerts:** Sends rich Telegram alert (`[ Book now ]` button) + `ntfy` urgent DND-bypass alarm with a 4-round non-blocking escalation loop (`t+0, +3m, +6m, +9m`).

## Quickstart

### 1. Configure Secrets

Copy `.env.example` to `.env` and fill in your Telegram bot credentials and private `ntfy` topic:

```powershell
Copy-Item .env.example .env
```

On your phone:
1. Install **ntfy** (Play Store / App Store).
2. Subscribe to your long random `NTFY_TOPIC` (e.g., `doomsday-ctg-9x4m2k7p`).
3. Set that topic's notification channel to **override Silent / Do Not Disturb**.

### 2. Test Alerts Immediately

Verify that your locked, silenced phone rings:

```powershell
python watcher.py --test-alert
```

Verify the full pipeline & seat scorer with mock data (no real alerts sent):

```powershell
python watcher.py --mock --once --dry-run
```

Mock and dry-run modes write `state.mock.json` / `state.dryrun.json`, never the real `state.json`.

### 3. Data Source (no setup needed)

Star Cineplex moved to **starcineplex.com** (the old `ticket.cineplexbd.com` redirects there). It is backed by a public JSON API at `api.kichole.com`, which `endpoints.provider: "kichole"` uses out of the box:

| Purpose | Endpoint |
|---|---|
| Movie catalogue | `catalog/api/movies?listing=active&orgId=…` |
| Shows for Bali Arcade on a date | `inventory/api/shows?venueId=…&date=YYYY-MM-DD` |
| All shows of Doomsday (wildcard dates) | `inventory/api/shows?movieId=…` (filtered to Bali Arcade client-side) |
| Live seat status | `inventory/api/shows/{show_id}/availability` |
| Booking deep link in alerts | `https://starcineplex.com/shows/{show_id}/seats` |

Avengers: Doomsday is already in the catalogue (`site_movie_id` in `config.yaml`), listed for release **16 Dec 2026**. One cycle makes ~8 small requests.

Verify against live data (prints, sends nothing, uses `state.dryrun.json`):

```powershell
python watcher.py --once --dry-run
```

It exits with code 1 if no data could be fetched. In loop mode, `watch.health_alert_after_failures` (default 5) sends a phone notice when the watcher goes blind, and another when it recovers.

*Legacy:* `provider: "generic"` + `python watcher.py --sniff` still works for capturing endpoints by hand (needs `playwright install chromium`).

### 4. Run the 60-Second Watcher

```powershell
python watcher.py
```

Press `Ctrl+C` at any time for clean shutdown.

## Telegram Commands

While the watcher runs, the bot answers **your** chat (other chats are ignored), usually within a few seconds:

| Command | What it does |
|---|---|
| `/movies` | Every Star Cineplex movie, tap ➕/✅ to watch or unwatch |
| `/watch <name>` / `/unwatch <name>` | e.g. `/watch dune` |
| `/list` | Your watch list and what's on sale |
| `/branch` | Pick cinemas (all 9 branches; default Bali Arcade, Chattogram) |
| `/status` | Last check, health, watch list, branches, settings |
| `/shows [movie]` | Open showtimes with **Book** buttons |
| `/seats [day] [movie]` | Live best-seat check, e.g. `/seats 18` or `/seats dune` |
| `/stop` or the 🔕 button on an alert | Silence a repeating alarm |
| `/pause` / `/resume` | Mute or unmute ticket alerts (watching continues) |
| `/group N` | Number of seats together (1–10) |
| `/pref back\|middle\|front` | Seat-zone preference |

A movie you add that is **already on sale** doesn't ring the alarm: what's on sale becomes its baseline, and you're alerted only for new showtimes and better seats (`/shows` lists the current ones). Coming-soon movies alert the moment tickets open.

The watch list, branches, `/pause`, `/group` and `/pref` are saved in `state.json`, so they survive restarts and GitHub runs. Run only **one** watcher at a time (PC or GitHub, not both): two copies would split your Telegram messages between them and alert you twice. Turn the bot off with `alerts.telegram_commands: false`.

## Run 24/7 on GitHub Actions (no PC needed)

`.github/workflows/watcher.yml` runs the watcher on GitHub's servers. Each run polls every 60s for about 5.5 hours. A new run is queued every hour and starts as soon as the previous one ends. `state.json` carries over between runs, so each drop is alerted only once.

1. Create a **public** repository on github.com (public repos get unlimited free Actions minutes). Don't add a README.
2. Push this folder (`.env` and `state*.json` are git-ignored, so your secrets stay local):
   ```powershell
   git init -b main
   git add .
   git commit -m "Doomsday watcher"
   git remote add origin https://github.com/<you>/<repo>.git
   git push -u origin main
   ```
3. Repo → **Settings → Secrets and variables → Actions → New repository secret**. Add `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` and `NTFY_TOPIC` (the same values as in your `.env`).
4. Repo → **Actions** tab → enable workflows → **Doomsday Watcher → Run workflow**. Later runs start automatically every hour.
5. Once you have your tickets: **Actions → Doomsday Watcher → ⋯ → Disable workflow**.

Logs for each check are under the Actions tab. If the watcher can't reach the site for 5 cycles in a row, you get a "watcher is BLIND" notice on your phone.

## Running Tests

```powershell
python -m unittest discover -s tests -v
```
