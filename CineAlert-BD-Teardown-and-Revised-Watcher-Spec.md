# CineAlert BD Teardown and Revised Watcher Spec

A working competitor already exists for the exact problem you described. Reading it changes four decisions in your build: scope to Star Cineplex only, watch at the (movie + cinema + date) level instead of "is the movie listed", keep watching after the first drop, and add an alert channel that can wake you through silent mode. Their one missing feature, seat recommendation, is the only part worth building from scratch.

**Confirmed from their own Group Watch page:** Avengers: Doomsday, Friday 18 December 2026, Star Cineplex. That validates the release date already baked into your countdown. [4]

---

## 1. What CineAlert BD actually is

An independent, unaffiliated alert service for Star Cineplex ticket drops in Bangladesh, plus two side businesses bolted on.

| Element | What they do |
|---|---|
| Core product | Watch Star Cineplex, alert you within a minute of your movie becoming bookable [1][5] |
| Coverage | Star Cineplex only. All branches: Bashundhara, SKS Mohakhali, Shimanto Dhanmondi, Sony Square Mirpur, Uttara Centrepoint, **Chattogram**, Narayanganj [6] |
| Watch unit | One movie + one cinema + one date, or "notify me on the first available date" [5] |
| Pre-release watching | Yes. You can set an alert on a coming-soon title before tickets exist [6] |
| Poll frequency | "Roughly every minute", alert sent "within about a minute" [5][6] |
| Channels | Email, SMS, and a phone call that "keeps ringing until you answer" [1][5] |
| Second-chance alerts | Keeps watching after the first drop for newly added halls and showtimes [3][7] |
| Seat recommendation | **None.** Nowhere on the site [1][2][5][6] |
| Auto-booking | None. You buy on the official Star Cineplex platform [9] |
| Payments | bKash Send Money; they see only your bKash number and transaction ID [8] |
| Accounts | Required, email/password or Google [6] |
| Side revenue | Group Watch pairing at ৳149, and a merch shop [4][12] |

Pricing as listed: Email ৳20 per movie, SMS + Email ৳49 per movie, one-time, no subscription. Passes covering multiple movies are referenced in the comparison table. [3]

**Two things to treat with caution.** Their homepage and FAQ both say email alerts are free, while the pricing page lists Email at ৳20 described as a "platform fee" [1][3][6]. Check the real number at checkout before paying. Separately, their poster images are served from a CDN path containing `/mock/` [11][12], which suggests at least part of the movie catalogue is seeded demo data rather than a live Star Cineplex sync. Do not assume their listings are authoritative.

---

## 2. The architecture you can infer from their behaviour

Their public claims only work one way. A once-per-minute check across all branches and dates, with sub-minute alert delivery and per-alert delivery logs kept for refunds [10], is not a headless browser loading pages. That would be far too slow and fragile at that cadence.

The almost certain shape:

```text
                 ┌──────────────────────────────┐
   every ~60s →  │ poller: hits Star Cineplex's │
                 │ booking JSON endpoints       │
                 └──────────────┬───────────────┘
                                ▼
                   normalise into records:
                   (movie_id, cinema_id, date) → [showtime_ids]
                                ▼
                 ┌──────────────────────────────┐
                 │ diff vs last snapshot in DB  │
                 │  empty → non-empty = DROP    │
                 │  grew   = NEW SHOWTIME       │
                 └──────────────┬───────────────┘
                                ▼
                match against user alert rows
                (movie, cinema, date or wildcard)
                                ▼
            ┌───────────┬────────────┬────────────┐
            ▼           ▼            ▼            ▼
          email        SMS      voice call    delivery log
                                (retry loop)   (for refunds)
```

Three design choices of theirs worth stealing outright:

1. **The watch key is (movie, cinema, date), not the movie.** "Doomsday is listed somewhere" is a useless signal. "Doomsday at Chattogram on 18 Dec is now bookable" is the one you act on.
2. **A wildcard date option.** "First available date" catches the drop even when you guessed the date wrong. Your current config hardcodes three dates and would miss a 17 December preview show.
3. **The watch does not stop at the first alert.** Cinemas add halls and showtimes hours or days later. That second wave is where good seats reappear after the initial rush, which matters enormously for your back-row requirement [3][7].

Their phone-call-until-you-answer channel exists for one reason: a drop at 3 a.m. on a silent phone is a missed drop. Your Telegram-only plan has exactly that hole.

---

## 3. What this changes in your build

| Decision | Previous plan | Revised | Why |
|---|---|---|---|
| Cinemas | Star Cineplex CTG + Silver Screen + 4 others | **Star Cineplex Chattogram only**, Silver Screen as a manual Facebook check | A commercial operator serving this market covers only Star Cineplex. Strong evidence no other BD chain has a workable public booking system [6] |
| Fetch method | Playwright DOM scraping with guessed CSS selectors | **JSON endpoint first**, Playwright only as fallback | Survives redesigns, runs in ~1s instead of ~25s, enables 60s polling |
| Watch key | "Is Doomsday in the page text" | (movie, cinema, date) with wildcard date | Precision, and no false positives from trailers or coming-soon banners |
| Poll cadence | 5 min on GitHub Actions | **60s on an always-on box** | GitHub cron drifts 5-15 min. Matching their 1-minute cadence is table stakes |
| Stop condition | Alert once, 45-min cooldown | Keep watching, alert again on new showtimes **and on better seats** | Second-wave showtimes are your best shot at 3 together at the back |
| Notification | Telegram only | **Telegram + ntfy at urgent priority** | Needs to break through silent mode, same job their phone call does |
| Seat scoring | Build it | **Build it, it is the entire edge** | They do not do this at any price |

---

## 4. Finding the real endpoint (20 minutes, do this first)

Everything else depends on this step. Both cineplexbd.com and a direct scrape of their pages failed to return readable content from my side, which is itself a hint that the site is JavaScript-rendered and loads its data from an API behind the scenes.

1. Open Star Cineplex's booking site in Chrome on a desktop.
2. Press F12, go to the **Network** tab, filter to **Fetch/XHR**, tick **Preserve log**.
3. Click through: a movie, then a cinema, then a date, then a showtime.
4. Watch for responses that are JSON and contain movie titles, showtime IDs or seat arrays. Typical names: `/api/movies`, `/api/shows?date=`, `/api/seat-plan?showId=`.
5. Right-click the useful request → **Copy as cURL**. That gives you the URL, headers and any token.
6. Paste it into your terminal and confirm it returns the same JSON outside the browser.

Record three endpoints if they exist: movie list, showtimes for (cinema, date), and seat plan for a showtime. If the seat plan requires a logged-in session, note that and set `seat_map_public: false`; you still get the drop alert, which is the time-critical half.

If there genuinely is no JSON API, keep your existing Playwright `watcher.py` but drop the cadence to 2 minutes and accept the slower loop.

---

## 5. Revised config.yaml

```yaml
movie:
  title_match: ["doomsday", "avengers"]
  tmdb_or_site_id: null          # fill in once you see the real movie id in the API

watch:
  cinema_id: "chattogram"        # replace with the site's real id for CTG
  dates: ["2026-12-17", "2026-12-18", "2026-12-19", "2026-12-20"]
  wildcard_first_available: true # alert on ANY date if it drops outside the list
  poll_seconds: 60
  keep_watching_after_drop: true
  watch_until: "2026-12-20T23:59:00+06:00"

seats:
  group_size: 3
  preference: "back"
  weights: {row: 0.50, center: 0.35, edge_penalty: 0.10, row_space: 0.05}
  avoid_last_row: true
  alert_if_better_by: 6          # re-alert when a block beats the best seen by 6+ pts

alerts:
  telegram: true
  ntfy_topic: "doomsday-ctg-7f3k9q2x"   # random string = your private channel
  escalate_after_minutes: 3      # no tap on the first alert? send urgent repeat
  max_escalations: 4
  quiet_hours: null              # deliberately null: a 3am drop must wake you

endpoints:
  movies:    "REPLACE_FROM_DEVTOOLS"
  showtimes: "REPLACE_FROM_DEVTOOLS"   # supports {cinema} and {date}
  seatplan:  "REPLACE_FROM_DEVTOOLS"   # supports {show_id}
  seat_map_public: true
```

---

## 6. New module: api_client.py

Replaces the slow browser path when an API exists.

```python
import requests

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/131.0.0.0 Safari/537.36"),
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://www.cineplexbd.com/",
}


class CineplexAPI:
    def __init__(self, endpoints, timeout=12):
        self.ep = endpoints
        self.s = requests.Session()
        self.s.headers.update(HEADERS)
        self.timeout = timeout

    def _get(self, url):
        r = self.s.get(url, timeout=self.timeout)
        r.raise_for_status()
        return r.json()

    def showtimes(self, cinema_id, date):
        url = self.ep["showtimes"].format(cinema=cinema_id, date=date)
        data = self._get(url)
        return _normalise_shows(data)

    def seat_plan(self, show_id):
        url = self.ep["seatplan"].format(show_id=show_id)
        return _normalise_seats(self._get(url))


def _normalise_shows(data):
    """Flatten whatever shape the API returns into a flat list.
    Adjust the key names once you've seen one real response."""
    items = data.get("data", data) if isinstance(data, dict) else data
    out = []
    for it in items or []:
        title = (it.get("movieName") or it.get("title") or "")
        for s in (it.get("shows") or it.get("showtimes") or [it]):
            sid = s.get("showId") or s.get("id")
            if not sid:
                continue
            out.append({
                "show_id": str(sid),
                "title": title,
                "time": s.get("showTime") or s.get("time") or "",
                "hall": s.get("hallName") or s.get("screen") or "",
                "available": s.get("availableSeats"),
            })
    return out


def _normalise_seats(data):
    """Return [{'row':'H','col':7,'id':'H7'}] of AVAILABLE seats only."""
    rows = data.get("seatPlan") or data.get("rows") or data.get("data") or []
    free = []
    for r in rows:
        row_label = str(r.get("rowName") or r.get("row") or "").upper()
        for s in (r.get("seats") or []):
            status = str(s.get("status") or s.get("state") or "").lower()
            if status in ("booked", "sold", "blocked", "unavailable", "1"):
                continue
            try:
                col = int(s.get("seatNo") or s.get("col") or s.get("number"))
            except (TypeError, ValueError):
                continue
            free.append({"row": row_label, "col": col,
                         "id": f"{row_label}{col}"})
    return free
```

---

## 7. New module: differ.py

This is the piece CineAlert clearly has and your first version lacked.

```python
import json
import time

STATE = "state.json"


def load():
    try:
        return json.load(open(STATE))
    except Exception:
        return {"snapshots": {}, "best_seat": {}, "alerted": {}}


def save(s):
    json.dump(s, open(STATE, "w"), indent=2)


def diff_showtimes(state, key, current_show_ids):
    """key = 'chattogram|2026-12-18'. Returns (event, new_ids)."""
    prev = set(state["snapshots"].get(key, []))
    curr = set(current_show_ids)
    state["snapshots"][key] = sorted(curr)

    if not prev and curr:
        return "DROP", sorted(curr)
    added = curr - prev
    if added:
        return "NEW_SHOWTIME", sorted(added)
    return None, []


def seat_improved(state, key, score, threshold):
    best = state["best_seat"].get(key, 0)
    if score > best + threshold:
        state["best_seat"][key] = score
        return True
    if score > best:
        state["best_seat"][key] = score
    return False


def mark(state, key):
    state["alerted"][key] = time.time()
```

Three alert triggers now exist instead of one: **DROP** (tickets just became bookable), **NEW_SHOWTIME** (a hall was added, fresh seats), and **SEAT_IMPROVED** (someone cancelled and a better back-row block of 3 opened up). The third one is worth more than the first on a sold-out opening weekend.

---

## 8. Waking you up: ntfy alongside Telegram

Telegram respects your phone's silent mode. Their paid phone call exists precisely to defeat that. The free equivalent is **ntfy**, which supports an urgent priority that plays a long alarm sound and can be set to bypass Do Not Disturb.

Setup, about 4 minutes:

1. Install the **ntfy** app from Play Store or App Store.
2. Subscribe to a topic with a long random name, for example `doomsday-ctg-7f3k9q2x`. Anyone who guesses the name can post to it, so make it unguessable.
3. In the app, open that topic's settings and set its priority handling to override silent and Do Not Disturb.

```python
import requests

def ntfy_alert(topic, title, body, url=None, urgent=True):
    headers = {
        "Title": title,
        "Priority": "urgent" if urgent else "default",
        "Tags": "rotating_light,ticket",
    }
    if url:
        headers["Click"] = url
        headers["Actions"] = f"view, Book now, {url}, clear=true"
    requests.post(f"https://ntfy.sh/{topic}",
                  data=body.encode("utf-8"),
                  headers=headers, timeout=10)
```

Escalation loop, mirroring their ringing-until-answered behaviour:

```text
t+0s    Telegram message with seat recommendation + Book now button
t+0s    ntfy urgent alarm
t+3min  if no tap registered → ntfy urgent again
t+6min  → again
t+9min  → again, then stop (max_escalations: 4)
```

Tap detection is the one fiddly bit. Simplest version that works: put a link in the Telegram message to a tiny local endpoint, or just accept blind escalation for 4 rounds. For a single release night, blind escalation is fine and takes zero extra code.

---

## 9. Message format, with the seat data they do not have

```text
🚨 DOOMSDAY TICKETS LIVE — STAR CINEPLEX CHATTOGRAM

Date: Fri 18 Dec 2026
Showtime: 7:30 PM, Hall 2

Best 3 together: H9, H10, H11
Quality: 91/100 — deep back row, dead centre
Backups: G9, G10, G11 | H12, H13, H14

Other showtimes open: 1:30 PM, 4:30 PM, 10:30 PM

[ Book now ]
```

Compare that against what CineAlert sends, which by their own description is "your movie's tickets are bookable" and nothing more [5][6]. You will be selecting seats while their subscribers are still reading the seat map.

---

## 10. Revised deployment

Drop GitHub Actions for the critical window. Its 5-minute cron floor and 5-15 minute drift cannot match a 60-second competitor.

| Option | Cost | Cadence | Verdict |
|---|---|---|---|
| Your own PC, left on | ৳0 | 60s | Best for a single release. Use this |
| Oracle Cloud free ARM tier | ৳0 | 60s | Best if you want it permanent |
| Local VPS, 1GB | ~300-500 BDT/mo | 60s | Fine, unnecessary for one film |
| GitHub Actions | ৳0 | 5min + drift | Backup only |

Run it as a simple loop rather than cron, so the interval is honest:

```python
import time, traceback

while True:
    try:
        run_once()
    except Exception:
        traceback.print_exc()
    time.sleep(60)
```

Keep the politeness discipline: one request per endpoint per minute, seat plans only for showtimes matching your movie, real user agent, and a short delay between calls. That is one keen customer's worth of traffic, which is what it is.

---

## 11. The honest cost comparison

Your watcher is free to run but costs you an evening of setup and carries real risk: the endpoint discovery might fail, the seat plan might be behind a login, and a silent bug at 2 a.m. loses you the tickets.

CineAlert charges ৳49 for SMS + email on one movie [3]. That is roughly the price of a samosa and a tea, and it is a completely independent system with its own infrastructure.

**Run both.** Set a ৳49 SMS alert on CineAlert BD for Avengers: Doomsday at Star Cineplex Chattogram as your safety net, and run your own watcher for the thing they cannot do, which is telling you exactly which three back-row seats to take. If your code breaks, their SMS still fires. If their SMS lands in a delayed queue, your ntfy alarm still screams. Two independent systems on a once-a-decade release is proportionate.

---

## 12. What they built that you should ignore

Group Watch at ৳149 and the merch shop are revenue experiments for a business with users, not features of a ticket watcher [4][12]. Their "alerts created / fans signed up" counters are social proof for conversion [1]. None of that belongs in a personal tool. Resist the urge to rebuild their homepage.

The one non-obvious thing worth copying from their marketing: they let you set an alert on a film **months** before tickets exist [6]. Set your watcher running now against the coming-soon listing, not on 11 December when you think booking opens. Advance booking for a title this size can open with no warning.

---

## Next steps

1. **Tonight:** open Star Cineplex's booking site with DevTools on the Network tab, click through to a seat map, and copy the three endpoint URLs into `config.yaml`. Everything depends on this.
2. **Tonight:** install ntfy, subscribe to your random topic, set it to override Do Not Disturb, and fire one test urgent alert to confirm it wakes a locked, silenced phone.
3. **Tomorrow:** drop Silver Screen and the four unverified theatres from the config. Keep a note to check Silver Screen's Facebook page manually every couple of days.
4. **Tomorrow:** wire `differ.py` in and run the full loop at 60s against today's live listings. A clean 24 hours with zero false alerts is your green light.
5. **10 December:** pay the ৳49 on CineAlert BD for Doomsday at Star Cineplex Chattogram as the independent backup, checking the actual price at checkout given the free-versus-৳20 inconsistency on their site.
6. **From 11 December:** leave both running until the three tickets are in your hand, then kill the loop so you are not polling a cinema's servers for nothing.