# Sonos Talk Radio

A self-hosted podcast DJ for your Sonos system. Add your science, history, and
philosophy shows plus 2–3 news feeds, press **On air**, and it programs the
speakers like a personal talk-radio station — forever.

![The On air page — the program clock, what's playing, and Up Next as a program guide](docs/screenshots/on-air.jpg)

## The three DJ rules

1. **Random show rotation.** The DJ picks a random *show*, not a random
   episode, and won't repeat a show while another has unplayed episodes.
   Switch a whole category's rotation off — the *In rotation* switch on its
   shelf on *Stations* — without pausing or removing its stations. Force-play (*Play next*, *Play now*) ignores
   rotation settings, and an episode already queued when you switch a
   category off still plays out.
2. **Every show plays in order.** Within a show, the DJ plays the oldest
   unplayed episode in rotation, so a multi-part story arrives 1 → 2 → 3.
3. **News always plays first.** Feeds flagged "news" jump to the front of
   Up Next as they arrive, oldest first, and wait there until you play them,
   drop them, or move them down. While an audiobook (*Book*) is on air,
   nothing is staged behind it; news waits until the Book ends or is released.

## What you need

- A Sonos speaker on the same LAN broadcast domain as the server. Discovery is
  SSDP multicast, so a VLAN or guest network between them breaks it; `SONOS_IP`
  is the escape hatch.
- Docker, or Python 3.12+.

## Quickstart — Docker (recommended)

    git clone https://github.com/jacquardlabs/talk-radio.git && cd talk-radio
    TZ=America/Chicago docker compose up -d --build

Open http://<server>:8080.

## Quickstart — plain venv

    python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt
    .venv/bin/python main.py

## First run

Three pages: **On air** (now-playing deck, transport, Up Next, wake alarms,
recently played), **Stations** (the library — categories, episodes, back
catalog), and **Review** (deciding what stays in rotation; its count in
the nav is how many new arrivals still wait).

![The Stations page — category shelves of artwork tiles with unplayed counts](docs/screenshots/stations.jpg)

On air opens on a **program clock**: a working 12-hour clock, on air or off,
with a red seconds hand. On air, its rim carries the running order — each
episode an arc where it will actually air, the playing one solid, news in
red — and pins mark the wake alarms and when a sleep timer ends. Up Next
below reads like a program guide: the time each episode starts, then the
episode and its show.

Controls: **Play/Pause**, **Skip**, volume, and **Off air**, with back 15
and forward 30 seconds either side of the seek bar. *Skip* marks the episode heard in one tap, and its
confirmation offers *Undo* for 8 seconds: that plays the episode again and
returns it to where it stopped within one tick (15 seconds by default), and
sends whatever started in its place back to rotation. The caret beside
*Skip* skips and keeps the episode: *Back to Up next* parks it and resumes
it where it stopped, *Back to rotation* returns it to the pool, and
*Archive* takes it out of rotation. *Off air* opens one menu: *Now*, at the
*End of episode*, or in 15, 30, or 60 minutes with a fade. While a timer
runs the control counts down, and the menu offers *Stay on air*.
**Refresh all** re-rolls the DJ's picks: rows you kept and the track on air
stay, everything else goes back in the pool. Up Next rows act too: drag the
handle to reorder — arrow keys move a focused handle, so it works without a
pointer — and each row's menu offers *Play now* (interrupts immediately),
*Keep in Up next* (spares the row from that re-roll; kept rows show a pin),
*Back to rotation*, *Archive*, and *Mark heard*. A chevron on the episode playing and on each Up
Next row opens that episode's notes when the feed publishes them. On a phone
every menu rises from the bottom, above the controls.

**Play on this device.** The *Rooms* menu offers *Play on this device*, for a
laptop on the tailnet or a phone's browser. The station goes off air the
ordinary way, and the browser plays Up Next itself — news first, then the
saved order, each from where it was left — through `/stream/<id>.mp3`. When
the list runs out it asks the rotation for the next pick. It reports its
place every 15 seconds, on pause, and when an episode ends, so the speakers
pick up from there. Play/Pause, the seek bar, back 15 and forward 30 act on
the browser, and so does Skip (marked heard, with Undo); a phone's lock
screen gets the same controls. The speakers win: press Play anywhere else,
or let a wake alarm fire, and the browser pauses and hands back. *Play on the
speakers* in the same menu hands back on purpose. A wake schedule skips its
firing for the day if any Device reported a listen in the last 5 minutes;
otherwise alarms ring on the speakers. It plays only while the On air page is open: close the tab, or
follow a link to Stations or Review, and it stops, with its place saved. There
is no offline mode.

**Light and dark.** The page follows the device's setting; the button in the
header steps through *match this device*, light and dark, and the choice is
stored per device, so the wall tablet and the bedside phone can differ. The
two fonts, Radio Canada Big and its sibling Radio Canada for times and
counts, are self-hosted: the appliance never calls out to a font CDN.

![The On air page in dark mode](docs/screenshots/on-air-dark.jpg)

The dashboard is an installable PWA — on a phone, *Add to Home Screen* opens it
standalone like a remote control. Under 760px the clock shrinks beside the
minutes left, and the transport docks to the bottom of the screen in one row,
thumb-height; volume and *Off air* open as sheets above it:

<img src="docs/screenshots/on-air-narrow.jpg" alt="The On air page at phone width, transport docked to the bottom" width="420">

1. **Pick a speaker** — on *On air*, open the rooms button beside what's
   playing and choose *Scan for speakers*. Tap a room's name to make it
   the one the DJ plays through. Each room's checkbox adds it to the group or
   drops it out; the room holding the queue is fixed on — switch rooms rather
   than unticking it. *Group all* adds every speaker.
2. **Add stations** — on *Stations*, press *Add station* and search by
   podcast name; *Add* on a result adds it with its latest episode in
   rotation. For a feed the directory won't find, switch to *Paste a link*
   (an Apple Podcasts show link works too), check *news* for a news feed,
   and pick which episodes join rotation:
   - *New episodes only* — nothing until the next episode drops
   - *Latest episode* (default) — start from the newest
   - *Last few episodes* — the newest N
   - *Every episode* — starts the show at episode 1

   The rest is *Archived*: the DJ won't pick it unless you add it. A
   station's *Settings* can make the same cut again later (*Re-cut what's in
   rotation*) or mark it as news.
3. **Set wake times** — alarm-style rows (time + day chips), e.g. 08:00
   Mon–Fri and 10:00 Sat–Sun.
4. Press **Play**.
5. **Manage episodes** — *Stations* is a record crate: category shelves of
   artwork tiles in full color so a show is recognisable at a glance, badges
   counting what's left to hear, each shelf's *In rotation* switch, and a
   menu beside it to rename or remove the category. Turned-off stations stay
   hidden until you switch on *Turned off* above the shelves, or search for
   one. *Select* turns the tiles into a selection: tap the stations you
   mean, then *Turn off*, *Turn on*, *Move to* a category, or *Remove* them
   together. Tap a tile for its
   station sheet: the show's description, then its episodes newest first
   under three tabs. *Unheard* (the default) is what's left to hear,
   including *Missed* ones that failed to play; *Heard* lists what you've
   heard, struck through, each one tap from playing again; *Archived* lists
   what the DJ won't pick unless you add it, dimmed. The tab you pick holds
   for every station. Station settings
   (category, order, news, skipped titles, a re-cut of what's in rotation,
   off, remove) sit behind *Settings*.
   A title you skip, such as a show's reruns, is archived on arrival, so you
   can still add one by hand. A caret on an
   episode row opens that episode's notes; descriptions come from the feed,
   so a show that publishes none shows none. An archived row's button is
   *Add to rotation*; to add many at once, *Open the archive in Review*
   lists that show's archive there, even for news or a turned-off show.
   *Archive*, in an unplayed episode's menu, takes one out of
   rotation; *Mark heard*, there or on a *Missed* one, counts it as a listen;
   *Start over* clears a saved place. *Play next* queues an
   episode after the current track, *Play now* interrupts, and *Play last*
   queues it at the end of Up Next; all three work on any ordinary episode
   regardless of status, and turn the station on air if it is off (while a
   Book is on air or held, *Play next* and *Play last* edit the saved Up Next
   without disturbing the speaker). Fresh news
   still outranks them: within 15 seconds it takes the slot after the current
   track, ahead of anything you placed there. A station marked as a **Series**
   (set automatically for serial feeds on a trusted origin, or toggled in
   *Settings*) stays out of rotation, Review, and Up Next: its **Books** list
   first to last, play only by *Play now* alone on the speaker, keep their
   place across pauses, reboots, Skip, Archive, and Mark heard, and clear it
   only on finishing or *Start over*. An episode
   whose title carries a part marker also offers *Queue story* — every
   unheard part of that story, appended in order. The search box above the
   shelves narrows the stations and lists matching episodes from every
   station; when nothing in the library matches, it hands the words to the
   podcast directory. Each station sheet has its own episode filter too. A
   show's name anywhere on *On air* opens its station sheet. On a phone the
   sheet is a layer over the page, with its name, *Settings*, and *Close*
   held at the top; Back closes it, since an open sheet is in the address
   (`/stations#feed-<id>`).
6. **Review episodes** — *Review* counts and lists, newest first,
   everything *In rotation*: what the DJ can still pick, Up next included.
   *Recently added* holds new arrivals until you decide: *Keep*, *Archive*,
   or *Mark heard*, on one row or on a selection across pages. Archiving or
   marking heard an episode in Up next takes it off the speaker and refills
   the slot; the one playing stays on. Each row shows two lines of the
   episode's notes, and its caret opens the rest. Turned-off shows and news
   aren't listed across the library; one reached from its own station sheet
   lists its archive. *Archived* lists every episode out of rotation,
   filterable by show and title; *Select all* covers the whole filtered list.
   The view, show, and filter ride in the address. *Marked heard*
   lists what you dismissed without hearing, so a decision can be taken back.
   *Shows* ranks each show by how much you pass over and flags one *Mostly
   skipped* once at least 5 skips outnumber what you heard or kept; clearing
   out archived episodes doesn't count as skipping. A batch *Mark heard*
   doesn't reach a synced phone unless the episode is newer than its last sync.

## Configuration

| Env var | Default | Meaning |
|---|---|---|
| `DATA_DIR` | `./data` | SQLite + downloaded media live here |
| `DB_PATH` | `$DATA_DIR/radio.db` | SQLite file |
| `MEDIA_DIR` | `$DATA_DIR/media` | download-mode storage |
| `HOST` / `PORT` | `0.0.0.0` / `8080` | web bind |
| `SONOS_SPEAKER` | — | speaker name to prefer at discovery |
| `SONOS_IP` | — | skip discovery, use this IP |
| `TICK_SECONDS` | `15` | reconcile loop interval |
| `REFRESH_MINUTES` | `30` | feed refresh interval |
| `QUEUE_AHEAD` | `10` | tracks kept queued ahead of the needle |
| `DOWNLOAD_MODE` | `0` | `1` = download & serve locally (see below) |
| `BASE_URL` | auto | how the speaker reaches this server |
| `GRACE_MINUTES` | `10` | wake-alarm catch-up window after downtime |
| `WARM_MINUTES` | `5` | how far ahead of an alarm its URLs are resolved |
| `TZ` | — | timezone wake alarms fire in (**set this in Docker**) |
| `USER_AGENT` | `SonosTalkRadio/1.0` | for feed/audio requests |
| `TRUSTED_ORIGINS` | — | comma-separated origins (`https://books.example.lan`) that may resolve to a private address; scheme, host, and port must all match. Never downloaded under `DOWNLOAD_MODE` |
| `GPODDER_USER` / `GPODDER_PASSWORD` | — | phone sync credential (see below); both unset = feature off |

## Phone sync

A phone can carry its own played/in-progress state to and from the station,
independent of Sonos — good for a commute or a walk, with nothing configured
on the phone's end beyond a podcast app. The app is
[AntennaPod](https://antennapod.org/) (Android): install it from the Play
Store, nothing else to build. It speaks the
[gpodder sync API](https://gpoddernet.readthedocs.io/en/latest/api/reference/),
which this appliance now speaks too.

Set both `GPODDER_USER` and `GPODDER_PASSWORD` — unset, `/api/2/*` doesn't
exist at all, and nothing else about the app changes. Compose reads them from
`.env`; if they live in Doppler, `make sync-secrets DEPLOY_HOST=...` copies them
into the server's `.env` (then `make deploy`). Then in AntennaPod:
Settings → Synchronization → gpodder.net server, and enter the server address
**with the scheme spelled out** — `http://192.168.1.222:8005`, not just the
host — because omitting it makes AntennaPod assume HTTPS on port 443. Despite
what most third-party gpodder guides say, AntennaPod does not require HTTPS:
its `HostnameParser` honors an explicit `http://` scheme, and its manifest
sets `usesCleartextTraffic="true"`. Enter the credentials above, and the
station list arrives as subscriptions.

What syncs: played/unplayed and playback position, both directions, for
every enabled non-news feed. An episode you take out of rotation here —
Never play, or sent to the back catalog — reaches the phone as played, so it
leaves the phone's queue too; putting it back in rotation later can't
un-play it there. Re-cutting a station or adding a skipped title sends what
it takes out of rotation the same way; the cut made when a station is added
is not sent, since the phone never had those episodes. Off air, an episode you were last playing on the
phone moves to the head of Up Next, pinned, at the phone's place, so *Play on
this device* or the speakers pick it up there; on air, only its place is
kept. Subscriptions are one-way, station → phone — the
phone can't add or remove stations here, since it knows nothing about a
feed's category, rotation, or news flag. The phone mirrors the radio: turning
a station off, deleting it, or flagging it as news unsubscribes the phone at
its next sync — and AntennaPod deletes that podcast's downloads and progress
when it does. Turning it back on re-subscribes. Unsubscribing on the phone
sticks; the radio doesn't push it back.

Each station reaches the phone as a feed this server builds,
`/gpodder/feeds/<id>.xml`, not the show's own RSS. It holds only what the
station would play — episodes in rotation and in Up Next — so a show with
900 archived episodes and 11 in rotation shows those 11. Add
more from *Stations* and they appear at AntennaPod's next feed refresh (or
pull to refresh); heard ones drop off. Audio still comes from the show's own
servers. The feed URLs are unauthenticated like the rest of the app, since
AntennaPod fetches feeds without the sync credential.

**Do not port-forward this app to sync from off the LAN** — every route
outside `/api/2/*` is unauthenticated by design (see Security). If you run
[Tailscale](https://tailscale.com/), `tailscale serve --bg --https=443
http://127.0.0.1:8005` gives a real cert and reaches the app from anywhere on
your tailnet, with the gpodder server address becoming
`https://<host>.<tailnet>.ts.net` — no code or config here changes.

## Security

There is no authentication, with one exception. The app binds `0.0.0.0` and
every control is an unauthenticated HTTP endpoint, so anyone who can reach the
port owns your speakers. That is the intended trade for a LAN appliance:
**do not port-forward it or expose it to the internet.** For access from
outside, put it behind a VPN (Tailscale, WireGuard) rather than opening the
port. The one exception is `/api/2/*` (see Phone sync above), gated on a
credential because the gpodder protocol requires one — it protects nothing
else, and only exists when `GPODDER_USER`/`GPODDER_PASSWORD` are set.

It also runs Flask's development server — fine for a few LAN clients and one
speaker, not for real traffic. `DOWNLOAD_MODE`, the automatic proxy below,
and *Play on this device* all make that server the audio path, so whole
episodes move through it while you listen.

## Audio delivery

Episodes stream straight from the podcast CDN by default. Some CDNs
(token-guarded URLs, long redirect chains) won't play on Sonos. Set
`DOWNLOAD_MODE=1` and the app downloads each episode, serves it from `/media/`
with HTTP Range support — which is what makes Sonos seeking work on local
files — and deletes it once played. `BASE_URL` is auto-detected from the
server's LAN address as the speaker sees it; set it explicitly if detection
guesses wrong.

A third path engages on its own, without download mode and without a setting.
Sonos keeps only the first 1024 bytes of a queue item's URI, and some hosts
sign their URLs past that (the BBC's run over 2000 characters), so the speaker
would fetch a truncated link and get a 403. Any resolved URL over the limit is
handed to Sonos as `/stream/<id>.mp3` instead, and the app fetches the CDN and
pumps the body through, Range headers both ways so seeking still works. It
needs `BASE_URL` to be right for the same reason download mode does, and it
puts whole episodes through the development server — see Security.

## Wake schedule (and why TZ matters)

Alarms fire on **local time inside the container**, and containers default to
UTC. Pass `TZ` in compose or your 08:00 alarm rings at 08:00 UTC.

`WARM_MINUTES` before an alarm, the app resolves the URLs it is about to need,
cutting the wait at 08:00 from roughly 30 seconds of redirect chains to 2–3
seconds. That pass downloads and queues nothing.

Firing refreshes feeds first, so headlines published 20 minutes earlier are
included. If a Device reported `progress`, `ended`, or `skip` stamped within
the 5 minutes before a due schedule (`heard` and `start_over` do not count),
the firing is skipped without touching the speakers or releasing a paused Book,
and is spent for the day. Otherwise, if the station was paused mid-episode the night before, the morning
runs fresh news → the interrupted episode at its saved position → normal
rotation; a paused or held Book is released with its place intact so Up Next
starts instead. If you were **already listening** (to a show or a Book) when
the alarm came due, it gathers
the speakers and leaves playback where it is, queueing the headlines as the
next track for ordinary episodes instead of restarting what you are in the
middle of. `GRACE_MINUTES`
means a reboot at 08:03 still catches the 08:00 start, while a server down all
morning stays quiet at 3 pm.

## Transport API

Plain HTTP, so external automation works:

    curl -X POST http://server:8080/player/play

Actions: `play` `pause` `restart` `back_15` `fwd_30` `defer` `skip_later`
`skip_done` `stop` `sleep_cancel` `group_all`.

Arming the sleep timer takes a body — `{"mode": "episode"}` goes off air when
the current episode ends, `{"mode": "fade", "minutes": 30}` fades the volume
down over that long and stops at the bottom, restoring the volume it started
from:

    curl -X POST http://server:8080/player/sleep \
      -H 'Content-Type: application/json' -d '{"mode":"fade","minutes":30}'

## Device API

Unauthenticated JSON endpoints for a Device (native app or browser player)
sharing the same Up Next, Places, and Series. Every `/device/*` response
carries `{"ok": bool, "error": str|null}`; malformed bodies return HTTP 400
and unknown Episode ids return HTTP 404. Timestamps are UTC ISO 8601 (`Z` or
numeric offset, normalized to `YYYY-MM-DDTHH:MM:SSZ` and clamped to server
now). Audio is fetched straight from each Episode's `audio_url`.

Every Episode object across `/device/*` and `/api/*` carries `id`, `feed_id`,
`show`, `title`, `kind`, `is_news`, `status`, `published_at`, `duration`,
`description`, `image`, `chapters`, `pinned`, `story`, `failures`,
`audio_url`, `place`, and `place_at`.

| Route | Request | Response |
|---|---|---|
| `GET /device/snapshot` | optional `If-None-Match` | DB-only `speakers` (`{state, episode_id}`), `up_next`, `in_progress`, `series` (`[{feed_id, title, books}]`); strong `ETag` (`304` when unchanged) |
| `GET /api/feeds` | — | DB-only `{"stations": [...]}` matching `GET /api/status` without polling Sonos |
| `POST /device/report` | single `{episode_id, position, event, at?, duration?}` or batch `{"reports": [...]}`; `event` is `progress`, `ended`, `skip`, `heard`, or `start_over` | single `{"ok", "error"}`; batch adds `"failed": [{"index", "error"}]`; applied oldest first, newest wins |
| `POST /device/next` | optional `{"count": N}` (default 1, capped at `QUEUE_AHEAD`) | `{"ok", "error", "episodes": [...]}`; appends Rotation picks off air, returns remaining Up Next when speakers are paused, refuses while playing |
| `POST /device/unskip` | `{"episode_id", "position"}` | `{"ok", "error"}`; undoes an off-air skip |
| `POST /device/up_next` | `{"action": "next"\|"last"\|"move", "episode_id", "playing_id"?, "to"?}` | `{"ok", "error"}`; edits saved Up Next silently off air or delegates on air; refuses Books |
| `POST /device/to_speakers` | `{"episode_id", "position", "at"?}` | `{"ok", "error"}`; banks carried Place (newest wins) and moves playback to the speakers |
| `POST /device/take_over` | — | `{"ok", "error", "episode", "position", "now"}`; pauses on-air speakers or returns off-air Up Next head |

## Usage log

Every action, search, and page view is counted in the database (polling is
not, nor are a browser's playback reports under *Play on this device*), with the page it came from and whether it worked. Dropping an Up next
row and a review decision are counted by what they did. So are a menu
opening, an appearance change, and the layout each page loaded in: narrow
(760px and under), medium, or wide (1024px and up). Scripted calls like the
ones above have no page. To see the last 30 days, most frequent first:

    curl http://server:8080/api/usage?days=30

## Troubleshooting

- **Discovery finds nothing** — the container must share the LAN
  (`network_mode: host`), or set `SONOS_IP` to skip discovery.
- **An episode won't play, or instantly skips** — that CDN doesn't stream to
  Sonos; try `DOWNLOAD_MODE=1`.
- **Alarms fire at odd hours** — `TZ` isn't set in the container.
- **Someone started Spotify** — the DJ notices its queue is gone and stands
  down; press ON AIR to take back over.

## Development

    python3.12 -m venv .venv
    .venv/bin/pip install -r requirements-dev.txt
    .venv/bin/python -m pytest

891 tests, no network and no speaker required: Sonos is faked at the
`sonos_ctl` seam (`tests/fake_player.py`) and feeds come from fixtures.

`python tools/check_contrast.py` holds light and dark to the contrast the
page needs — text that is meant to be read clears 4.5:1 on its own ground.
It reads the palettes out of `templates/base.html`, so a token change is
checked by making it, not by remembering to.

`uv run tools/screenshot.py http://<server>:8080/api/status` recaptures the
images in `docs/screenshots/`: this checkout's templates, one status snapshot
from a live instance, nothing clicked. First run on a new machine needs
`uv run --with playwright playwright install chromium`.

`main.py` starts two threads — the DJ tick loop and the feed refresher — plus
Flask. `dj.py` holds the programming rules, `db.py` all SQLite access,
`feeds.py` RSS ingest, `audio.py` URL resolution, `sonos_ctl.py` the speaker
adapter, `device.py` the device sync routes, `web.py` the dashboard routes. Design notes for each feature live in
`docs/design/`.

The look is one token set: the `:root` block in `templates/base.html` is
light, and dark restates every token, once for the system setting and once
for the header button's choice.

`make deploy DEPLOY_HOST=you@server` ships the committed tree to a home server
over SSH and rebuilds the container there.

## License

MIT — see [LICENSE](LICENSE).
