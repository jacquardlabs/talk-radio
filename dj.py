"""The DJ engine: show rotation, news-first, queue reconciliation."""
from __future__ import annotations

import json
import logging
import os
import random
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time as dtime, timedelta, timezone
from typing import Callable, Literal

import audio
import feeds
from config import Config
from db import Database, skip_titles_of, utcnow_iso

logger = logging.getLogger(__name__)


def retry_cutoff_iso(minutes: int) -> str:
    """Episodes that failed to play more recently than this are left alone."""
    return (datetime.now(timezone.utc)
            - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


def pick_next(db: Database, retry_after_iso: str | None = None) -> sqlite3.Row | None:
    """Random enabled non-news feed with unplayed episodes, avoiding
    last_feed_id when an alternative exists; within the show, its oldest
    new episode.

    retry_after_iso holds back episodes that just failed to play, so a dead
    link doesn't get re-picked on the next top-up and spend its whole retry
    budget in under a minute."""
    candidates = db.rotation_feeds_with_new(retry_after_iso)
    if not candidates:
        return None
    last = db.kv_get("last_feed_id")
    others = [f for f in candidates if str(f["id"]) != last]
    feed = random.choice(others or candidates)
    db.kv_set("last_feed_id", str(feed["id"]))
    return db.oldest_new_for_feed(feed["id"], retry_after_iso)


def current_index(queue: list[str], matches: list, cur) -> int:
    """Where the needle sits in THIS queue snapshot.

    Sonos's own playlist position is not trustworthy in the moment right
    after a transport command, and that is exactly the moment we read it:
    the dashboard polls /api/status the instant a skip or play-now returns.
    Mid-transition the speaker reports no track at all, and removing the
    outgoing track renumbers every slot behind it, so the position we get
    back can address a different queue than the one we just read.

    Falling back to index 0 there is the worst available guess. Finished
    tracks stay on the Sonos queue — tick() only strips their `queued`
    status — so the head of the queue is a dead slot, and landing on it
    blanks the deck and leaves the episode that just started playing
    listed under Up Next.

    A URI survives renumbering, so match on that first — but only onto a
    slot still holding a `queued` episode. The two stale reads can also
    arrive the other way round, with the removal not yet propagated: then
    the URI still resolves, onto the outgoing track we just reconciled to
    played. A hit on a dead slot is by definition a stale reference, never
    the needle.

    With no live URI to go on, take the first slot still holding a `queued`
    episode: the needle has passed everything before it and tick()
    reconciles what it passes, so the first unreconciled slot is at worst
    one track behind — the safe direction, since a needle that runs ahead
    makes tick() mark unheard episodes played."""
    if cur is not None and cur.uri:
        hits = [i for i, uri in enumerate(queue)
                if audio.uris_match(uri, cur.uri) and matches[i] is not None]
        if hits:  # an episode can legitimately sit on the queue twice —
            # break the tie on Sonos's own claim rather than always taking the first
            return min(hits, key=lambda i: abs(i - cur.queue_index))
    unreconciled = next((i for i, m in enumerate(matches) if m is not None), None)
    if unreconciled is not None:
        return unreconciled
    reported = cur.queue_index if cur is not None else 0
    return min(max(reported, 0), max(len(queue) - 1, 0))


def ids_of(matches) -> set[int]:
    """Episode ids currently on the speaker, from a _match_queue result."""
    return {m["id"] for m in matches if m is not None}


def parse_days(days: str) -> set[int]:
    return {int(d) for d in days.split(",") if d != ""}


def schedule_due(schedule, now: datetime, grace_minutes: int) -> bool:
    """Fire when the time has passed today, it hasn't fired today, and we're
    within the grace window — a reboot at 8:03 still catches the 8:00 start,
    but a server down all morning doesn't blast podcasts at 3 pm."""
    if not schedule["enabled"] or now.weekday() not in parse_days(schedule["days"]):
        return False
    if schedule["last_fired_date"] == now.date().isoformat():
        return False
    hh, mm = (int(p) for p in schedule["time"].split(":"))
    target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    return target <= now <= target + timedelta(minutes=grace_minutes)


def next_start(schedules, now: datetime) -> datetime | None:
    upcoming = []
    for s in schedules:
        if not s["enabled"]:
            continue
        hh, mm = (int(p) for p in s["time"].split(":"))
        for offset in range(8):
            day = now.date() + timedelta(days=offset)
            if day.weekday() not in parse_days(s["days"]):
                continue
            candidate = datetime.combine(day, dtime(hh, mm), tzinfo=now.tzinfo)
            if candidate > now:
                upcoming.append(candidate)
                break
    return min(upcoming) if upcoming else None


class DJ:
    """Owns the Sonos queue while on air. The web thread and the DJ loop
    both call in, so every public method takes the lock."""

    def __init__(self, db: Database, cfg: Config,
                 get_player: Callable[[], "SonosPlayer | None"]) -> None:
        self.db = db
        self.cfg = cfg
        self.get_player = get_player
        self._lock = threading.RLock()
        # Which episode id tick() is currently tracking playback position for.
        # Distinguishes "first tick this episode is current" (apply the
        # one-shot resume seek) from "still current" (keep tracking position)
        # — without this the two behaviors alias onto the same DB column and
        # oscillate every other tick (see tick()).
        self._resume_tracking_episode_id: str | None = None
        # The upcoming start whose URLs have already been warmed, so the
        # ticks through the rest of the warm window don't re-resolve them.
        self._warmed_for: datetime | None = None
        # Set whenever we tell Sonos to start a new track; cleared by tick()
        # once transport actually reaches PLAYING. Lets tick() warn when the
        # speaker itself is slow to start audio (CDN/ad-insertion buffering
        # on Sonos's own fetch) — invisible to our request timing, since our
        # side of the command (resolve URL, enqueue, play_from_queue) returns
        # long before Sonos has actually buffered anything.
        self._pending_start_at: float | None = None

    # ── staging ───────────────────────────────────────────────────────
    def _stage_uri(self, episode, player) -> tuple[str, str | None]:
        """Resolve (stream mode) or download (download mode) one episode.
        Returns (playable uri, local_path or None). A trusted origin is never
        downloaded from: it is already in the house, and a book runs to hours."""
        if (self.cfg.download_mode
                and not audio.is_trusted_origin(episode["audio_url"])):
            filename = audio.download_episode(
                episode["audio_url"], self.cfg.media_dir, episode["id"],
                self.cfg.user_agent)
            base = self.cfg.base_url or audio.detect_base_url(player.ip, self.cfg.port)
            return audio.media_url(base, filename), os.path.join(self.cfg.media_dir, filename)
        uri = audio.resolve_audio_url(episode["audio_url"], self.cfg.user_agent)
        if len(uri) > audio.SONOS_URI_LIMIT:
            # Too long for Sonos to hold; hand it our own /stream/ URL and let
            # the app fetch the CDN. Decided here, where the URL enters the
            # system, so nothing downstream has to know which hosts are long.
            base = self.cfg.base_url or audio.detect_base_url(player.ip, self.cfg.port)
            return audio.stream_url(base, episode["id"]), None
        return uri, None

    def _enqueue(self, player, episode, index0: int | None = None,
                 staged: tuple[str, str | None] | None = None) -> bool:
        """Stage one episode on the Sonos queue. On any failure the episode
        is marked skipped — a dead CDN link must never stall the station.

        `staged` passes in an already-resolved (uri, local_path) instead of
        resolving again. play_episode needs the URI *before* it enqueues, to
        purge the episode's stale queue copies; resolving a second time would
        hand back a different expiry token and defeat that purge."""
        try:
            uri, local_path = (staged if staged is not None
                               else self._stage_uri(episode, player))
            feed = self.db.get_feed(episode["feed_id"])
            player.add_to_queue(uri, episode["title"],
                                feed["title"] if feed else "", index0)
        except Exception:
            logger.exception("failed to stage episode %s", episode["id"])
            self.db.mark_skipped(episode["id"])
            return False
        self.db.mark_queued(episode["id"], uri, local_path)
        return True

    _STAGE_WORKERS = 8

    def _claim_batch(self, count: int, already: set[int] | None = None) -> list:
        """Reserve up to `count` episodes so the whole batch can be staged at
        once. Each pick is claimed the instant it's made — `mark_queued` with
        no play_uri — because `pick_next` only ever considers `new`, and a
        feed's oldest unplayed episode doesn't change until something marks
        it. Without the claim, picking ten before enqueueing any would hand
        back the same episode ten times.

        The saved Up Next is drawn down first and only then the rotation. The
        speaker holds a rolling window of the next few, so the rest of a long
        list lives here and comes forward as the needle advances — which is
        also what keeps its signed URLs from expiring before they play."""
        already = already or set()
        claimed: list = []
        for episode in self.db.episodes_by_ids(self.db.up_next_order()):
            if len(claimed) >= count:
                break
            if episode["id"] in already or episode["status"] not in ("new", "queued"):
                continue
            self.db.mark_queued(episode["id"], None)
            claimed.append(episode)
            already.add(episode["id"])
        cutoff = retry_cutoff_iso(self._RETRY_COOLDOWN_MINUTES)
        while len(claimed) < count:
            episode = pick_next(self.db, cutoff)
            if episode is None:
                break
            self.db.mark_queued(episode["id"], None)
            claimed.append(episode)
        return claimed

    def _stage_batch(self, episodes: list, player) -> tuple[list, list]:
        """Resolve (or download) every episode at once instead of one after
        another — staging is a network round trip apiece, and serially it is
        the entire cost of a deep queue. Returns (staged, failed), staged as
        (episode, uri, local_path) in pick order."""
        if not episodes:
            return [], []
        staged, failed = [], []
        with ThreadPoolExecutor(max_workers=min(self._STAGE_WORKERS, len(episodes))) as pool:
            futures = [pool.submit(self._stage_uri, ep, player) for ep in episodes]
            for episode, future in zip(episodes, futures):
                try:
                    uri, local_path = future.result()
                except Exception:
                    logger.exception("failed to stage episode %s", episode["id"])
                    failed.append(episode)
                else:
                    staged.append((episode, uri, local_path))
        return staged, failed

    def _top_up(self, player, current_index: int,
                staged_ids: set[int] | None = None) -> None:
        """Refill the queue to queue_ahead: claim a batch, stage it
        concurrently, then enqueue in pick order.

        staged_ids names what is already on the speaker. The saved Up Next
        still lists those until the needle passes them, so without it the
        top-up would pull the very episodes it can already see forward a
        second time. Callers all hold a fresh `matches`, so it is passed in
        rather than re-read — one Sonos round trip a tick is worth avoiding."""
        needed = self.cfg.queue_ahead - (player.queue_length() - current_index - 1)
        if needed <= 0:
            return
        episodes = self._claim_batch(needed, set(staged_ids or ()))
        if not episodes:
            return
        staged, failed = self._stage_batch(episodes, player)
        if not staged:
            # Nothing at all resolved. That reads as the network being down
            # (WAN out while Sonos control on the LAN still answers), not as a
            # batch of dead links — so put them back rather than burning a
            # whole batch out of the catalog on one bad tick. There is no
            # un-skip, so a wrong call here starves the station permanently.
            for episode in failed:
                self.db.revert_to_new(episode["id"])
            logger.warning("top_up: all %d staging attempts failed — leaving them "
                           "in rotation and stopping for this tick", len(failed))
            return
        for episode in failed:  # a dead link among working ones really is dead
            self.db.mark_skipped(episode["id"])
        for episode, uri, local_path in staged:
            feed = self.db.get_feed(episode["feed_id"])
            try:
                player.add_to_queue(uri, episode["title"],
                                    feed["title"] if feed else "", None)
            except Exception:
                logger.exception("failed to enqueue episode %s", episode["id"])
                self.db.mark_skipped(episode["id"])
                continue
            self.db.mark_queued(episode["id"], uri, local_path)

    # ── queue reconciliation ──────────────────────────────────────────
    def _match_queue(self, player):
        """(queue uris, per-slot matched queued episode or None, current
        index, current track info). Queries player.current() exactly once
        and hands that single snapshot back to the caller — querying it
        again separately would risk a second, later live read racing a
        track change and pairing this snapshot's episode identity with a
        different track's position/duration."""
        queue = player.queue_uris()
        queued = self.db.episodes_with_status("queued")

        # Match right-to-left so each episode maps to its rightmost queue
        # slot. Stale copies of a replayed episode share the same normalized
        # URI (same path, different expiry tokens) and would otherwise match
        # at positions before the needle, causing tick() to _finish() an
        # episode that just started playing.
        matched_ids: set[int] = set()
        matches: list = [None] * len(queue)
        for i in range(len(queue) - 1, -1, -1):
            for ep in queued:
                if (ep["play_uri"] and ep["id"] not in matched_ids
                        and audio.uris_match(queue[i], ep["play_uri"])):
                    matches[i] = ep
                    matched_ids.add(ep["id"])
                    break

        cur = player.current()
        return queue, matches, current_index(queue, matches, cur), cur

    # An episode is given up on as permanently broken after this many
    # consecutive failures. Three rides out a CDN outage without letting a
    # genuinely dead link reappear in the rotation forever — but only because
    # the cooldown below spaces the attempts across hours rather than ticks.
    _MAX_PLAYBACK_FAILURES = 3
    _RETRY_COOLDOWN_MINUTES = 90

    def _finish(self, episode, never: bool = False,
                keep_place: bool = False, at: str | None = None) -> None:
        """Record an episode as heard. Unconditional — callers that aren't
        certain go through _retire(). `never` says the listener dismissed it
        rather than heard it. Mark heard and Skip on a Book keep its Place."""
        keep_place = keep_place or (never and self._is_book(episode))
        local_path = self.db.mark_played(
            episode["id"], at or utcnow_iso(), never, keep_place=keep_place)
        self.db.clear_failures(episode["id"])
        # Heard, so the pin has nothing left to protect. Only here, never in
        # mark_played(): the reconcile paths can retire an episode that never
        # made a sound, and clearing the pin on one of those would expose a
        # row you chose to the next refresh.
        if episode["pinned"]:
            self.db.set_pinned(episode["id"], False)
        if self.db.kv_get("resume_episode_id") == str(episode["id"]):
            self.db.kv_del("resume_episode_id")
        book = self._book_on_air()
        if book is not None and book["id"] == episode["id"]:
            self.db.kv_del(self._BOOK_KEY)
        if local_path:
            audio.delete_local(local_path)

    # Dead rows behind the needle are swept once there are this many. A
    # threshold rather than every tick because each removal is its own UPnP
    # round trip, and they are inert until they pile up.
    _MAX_DEAD_ROWS = 10

    def _prune_dead_rows(self, player, matches, cur_idx: int) -> int:
        """Drop finished tracks off the Sonos queue.

        Sonos keeps every track it has played until the queue is cleared, so
        tick() only ever strips their 'queued' status and the slots stay. Over
        a long session they accumulate without bound, and they are exactly
        what current_index has to step over when it cannot match the live URI.

        Behind the needle only. A dead slot ahead of it is either about to be
        played or a stale copy, and removing rows the speaker is about to
        reach is the operation that caused the P v NP incident — not worth it
        for slots that no longer accumulate now that play_episode purges by
        URI. Returns how many were dropped."""
        # An empty match means the read was bad, not that the queue is dead.
        # Without this a momentary miss would sweep the whole history — and,
        # with no queued episodes at all, every slot looks dead.
        if not any(m is not None for m in matches):
            return 0
        dead = [i for i in range(min(cur_idx, len(matches))) if matches[i] is None]
        if len(dead) < self._MAX_DEAD_ROWS:
            return 0
        for idx in reversed(dead):  # high to low, so each index stays valid
            player.remove_from_queue(idx)
        logger.info("pruned %d finished tracks from the queue", len(dead))
        return len(dead)

    # What every verb that would put a Book in Up Next answers instead.
    _BOOK_ONLY_PLAYS_NOW = "A Book plays by Play now only"

    def _is_book(self, episode) -> bool:
        """An Episode of a Series. It plays only when asked for, and is
        never a row in Up Next."""
        feed = self.db.get_feed(episode["feed_id"])
        return bool(feed and feed["kind"] == "series")

    # The Book on air: its id, and the status it had before it was staged,
    # which its row cannot hold because 'queued' is what matches it to the
    # speaker's queue. In kv, like the pause, so it outlives the process.
    _BOOK_KEY = "book_on_air"

    def _book_on_air(self) -> sqlite3.Row | None:
        """The Book on air, or held: the speakers lost its session, and Play
        resumes it. None once its Station stops being a Series, which makes
        it an ordinary Episode."""
        raw = self.db.kv_get(self._BOOK_KEY)
        episode = self.db.get_episode(json.loads(raw)["id"]) if raw else None
        return episode if episode is not None and self._is_book(episode) else None

    def _mark_book(self, episode_id: int, status: str) -> None:
        self.db.kv_set(self._BOOK_KEY, json.dumps({"id": episode_id, "status": status}))

    def _restore_book_status(self) -> None:
        """Undo the 'queued' a Book needs while it is on the speaker."""
        if self._book_on_air() is not None:
            marker = json.loads(self.db.kv_get(self._BOOK_KEY))
            self.db.restore_status(marker["id"], marker["status"])

    def _release_book(self) -> None:
        """The Book is no longer on air, nor what Play resumes. Its Place
        stands; a caller with the speaker still on it banks that first."""
        book = self._book_on_air()
        self._restore_book_status()
        self.db.kv_del(self._BOOK_KEY)
        if (book is not None
                and self.db.kv_get("resume_episode_id") == str(book["id"])):
            self.db.kv_del("resume_episode_id")

    def _adopt_book(self, player, matches, cur_idx: int) -> None:
        """Make the Episode on air the Book on air, when its Station became a
        Series under it: Up Next, still staged behind it, comes off the
        speaker and waits in the saved order."""
        current = matches[cur_idx] if cur_idx < len(matches) else None
        if (current is None or not self._is_book(current)
                or self._book_on_air() is not None):
            return
        self._bank_order(matches, cur_idx)
        self._mark_book(current["id"], "new")
        for idx in range(len(matches) - 1, cur_idx, -1):
            player.remove_from_queue(idx)

    def _waiting(self) -> list:
        """The saved Up Next, less any row no longer waiting."""
        return [ep for ep in self.db.episodes_by_ids(self.db.up_next_order())
                if ep["status"] in ("new", "queued")]

    def _save_in_up_next(self, episodes: list, lead: bool) -> None:
        """Put these at the head or the end of the saved Up Next and leave the
        speaker alone. Claimed as queue_rotation_pick claims a pick, so
        rotation cannot add one a second time."""
        for episode in episodes:
            if episode["status"] != "queued":
                self.db.mark_queued(episode["id"], None)
        ids = [ep["id"] for ep in episodes]
        rest = [i for i in self.db.up_next_order() if i not in ids]
        self.db.set_up_next(ids + rest if lead else rest + ids)

    def _bank_order(self, matches, cur_idx: int) -> None:
        """Write down Up Next as it stands, from the current track onward.

        Anything behind the needle has been heard and is not part of the list;
        the current track leads it, which is what lets a restored session
        resume exactly where it stopped without the queue carrying a separate
        note about where that was.

        The speaker only ever holds a window, so what it shows is the head of
        the list, not the whole of it. Everything still waiting its turn keeps
        its place behind — writing down only the staged part would quietly
        truncate a long queue to ten every time this ran.

        A Book on the speaker is left out: it is on air, never in Up Next."""
        staged = [m["id"] for m in matches[cur_idx:]
                  if m is not None and not self._is_book(m)]
        seen = set(staged)
        waiting = [ep["id"] for ep in self._waiting() if ep["id"] not in seen]
        self.db.set_up_next(staged + waiting)

    def _book_finished(self, episode) -> bool:
        """A Book is finished on the speakers only when its last known
        position is within the done slack of a known length, after producing
        audio. A Book of unknown length is never finished automatically."""
        row = self.db.get_episode(episode["id"]) or episode
        duration = row["duration_seconds"]
        if not duration or not row["observed_seconds"]:
            return False
        pos = row["resume_seconds"]
        if pos is None:
            pos = row["observed_seconds"]
        return int(duration) - int(pos) <= self._REMOTE_DONE_SLACK

    def _retire(self, episode) -> None:
        """Retire a track the needle has moved past — but only call it heard
        if there is evidence it made a sound.

        The needle moving past an episode is not proof it played. When Sonos
        cannot fetch a track it advances immediately, and the old reconcile
        loop booked that as a completed listen: the episode left the backlog
        having produced silence, and out of a five-figure library it would
        never be seen again. tick() banks the speaker's reported position
        while a track is current, so an episode retired with none recorded is
        one Sonos never played.

        A Book is stricter: only a position inside the done slack of a known
        length finishes it; any other pass releases it with its Place and no
        failure strike."""
        if self._is_book(episode):
            if self._book_finished(episode):
                self._finish(episode)
            else:
                self._release_book()
            return
        if episode["observed_seconds"]:
            self._finish(episode)
            return
        spent = self.db.mark_failed(episode["id"], utcnow_iso(),
                                    self._MAX_PLAYBACK_FAILURES)
        # Out of the list, or the next top-up re-stages it straight away: the
        # list is drawn ahead of pick_next, which is the only thing that
        # applies the retry cooldown. All three strikes would go in a minute.
        self.db.remove_from_up_next(episode["id"])
        if self.db.kv_get("resume_episode_id") == str(episode["id"]):
            self.db.kv_del("resume_episode_id")
        logger.warning(
            "playback produced no audio for %r (%s) — %s",
            episode["title"], episode["id"],
            "giving up, marked skipped" if spent else "back in rotation to retry")

    def _save_resume(self, player) -> int | None:
        """Bank where the listener is, so a later start() can put them back.
        Returns the episode banked, or None when there was nothing to bank —
        which callers log, because a silent None means a lost place.

        Only on air, or off air while the speaker is really playing. Off air
        a stopped speaker still holds the last session's tracks and the place
        they stopped at, but the listener may have moved on since — in a
        browser (Play on this device) or on the phone — and reading it would
        put them back where Sonos left off. stop_off_air() banked that place
        on its way out, while still on air; anything newer came from
        somewhere else. A speaker someone set playing again from the Sonos
        app is the exception: its place is the newest there is."""
        if (self.db.kv_get("dj_state") != "playing"
                and not self._transport_live(player)):
            return None
        try:
            _, matches, cur_idx, cur = self._match_queue(player)
            episode = matches[cur_idx] if cur_idx < len(matches) else None
            if episode is not None and cur is not None:
                self._bank_place(player, episode, cur)
                return int(episode["id"])
        except Exception:
            logger.exception("could not save resume position")
            self._invalidate_player()
        return None

    def _bank_place(self, player, episode, cur) -> None:
        """Bank the place `cur` reports for the current track."""
        # On air but not yet seeked to its saved place (Sonos still
        # buffering, or paused within seconds of going on air): the
        # speaker's own position is where it started, not where the
        # listener is, and banking it would lose the real place.
        if (self.db.kv_get("dj_state") == "playing"
                and episode["resume_seconds"] is not None
                and self._resume_tracking_episode_id != str(episode["id"])):
            return
        # A speaker back from a reboot can still hold its queue, stopped at
        # 0:00. A Book is held across that, so its banked Place stands.
        if self._is_book(episode) and player.transport_state() == "STOPPED":
            return
        self.db.set_resume(episode["id"], cur.position)
        self.db.kv_set("resume_episode_id", str(episode["id"]))

    _LIVE_TRANSPORT = ("PLAYING", "TRANSITIONING")

    def _transport_live(self, player) -> bool:
        """Is the speaker on its way to making sound? TRANSITIONING counts:
        Sonos sits there while a track loads, and it is headed for PLAYING."""
        try:
            return player.transport_state() in self._LIVE_TRANSPORT
        except Exception:
            logger.exception("could not read transport state")
            self._invalidate_player()
            return False

    def _invalidate_player(self) -> None:
        """Tell the (possibly cached) player provider to forget its cached
        player after a call to it just failed, so the next lookup re-runs
        discovery instead of returning the same dead player forever. Not
        every get_player callable (e.g. a bare lambda in tests) exposes
        invalidate(), so this is a no-op guard, not a hard dependency."""
        invalidate = getattr(self.get_player, "invalidate", None)
        if invalidate:
            invalidate()

    # ── on air ────────────────────────────────────────────────────────
    _SLOW_START_WARN_SECONDS = 20

    def _mark_transport_cmd(self) -> None:
        self._pending_start_at = time.monotonic()

    def _set_paused(self, paused: bool) -> None:
        """Remember whether the silence is deliberate.

        A paused session stays dj_state='playing' on purpose — Up Next
        survives, and tick() has to keep banking position, inserting news and
        topping up. So dj_state cannot tell tick()'s end-of-queue recovery
        that the listener asked for quiet, and a speaker that comes back from
        a reboot reporting STOPPED reads exactly like one that ran off the
        end of its queue. It played the house awake at 03:49 (2026-08-05).

        In kv rather than on self: the process outlives most sessions but not
        all of them, and a restart that forgot a pause would leave tick()
        free to make the same noise on the next STOPPED it saw. Stored as the
        moment of the pause, which play() reads to tell a short break from an
        overnight one."""
        if paused:
            self.db.kv_set("paused", utcnow_iso())
        else:
            self.db.kv_del("paused")

    def _is_paused(self) -> bool:
        return self.db.kv_get("paused") is not None

    # Past this, play() rebuilds the session rather than resuming the speaker.
    # The Sonos queue holds the CDN links as they were resolved at staging,
    # and signed ones die: acast's last about 3h15m from the resolve. Resumed
    # after that, Sonos cannot fetch the paused track and skips it — how the
    # 17 Nov PBS News Hour, paused overnight, went unheard at 06:55 on
    # 18 Nov. Well under the link's life because the link was minted at
    # staging, which can be long before the pause.
    _STALE_PAUSE_SECONDS = 30 * 60

    def _pause_is_stale(self) -> bool:
        """Whether the pause is old enough that the queue's links may have
        expired. A pause without a readable time (the old "1" flag) counts as
        stale: rebuilding costs a few seconds, a dead link costs the episode."""
        value = self.db.kv_get("paused")
        if value is None:
            return False
        try:
            since = datetime.fromisoformat(value)
        except ValueError:
            return True
        age = datetime.now(timezone.utc) - since
        return age.total_seconds() > self._STALE_PAUSE_SECONDS

    def _queue_plan(self) -> tuple[list, list]:
        """(fresh news, the saved Up Next behind it) — what going on air
        right now would stage, in order.

        Only the window's worth goes to the speaker; _top_up draws the rest
        of the list down as the needle advances. Room is counted off the news
        list rather than the live queue because at the moment start() asks,
        nothing is on the queue yet — a news item that fails to stage just
        leaves its slot to _top_up, which draws from this same saved order
        first. Shared with the warm-up so it resolves the URLs the alarm is
        actually going to ask for.

        The two lists never overlap. An episode is normally in one or the
        other — the saved order holds staged episodes, and fresh_news only
        offers unstaged ones — but a news episode put back to 'new' by a
        failed playback can be in both, and staging it twice would play it
        twice."""
        news = self.db.fresh_news()
        room = max(0, self.cfg.queue_ahead - len(news))
        leading = {ep["id"] for ep in news}
        restored = [ep for ep in self._waiting() if ep["id"] not in leading][:room]
        return news, restored

    def start(self) -> str | None:
        """On air with Up Next, which releases a Book on air or held.
        Returns an error message, or None on success."""
        with self._lock:
            player = self.get_player()
            if player is None:
                return self._NO_SPEAKER
            # A sleep timer belongs to the session that set it. Going on air
            # is a new one, and inheriting last night's countdown would put
            # this morning off air minutes after the alarm.
            self._sleep_clear()
            return self._stage_session(player)

    def _stage_session(self, player) -> str | None:
        """start(), less the sleep timer: a session rebuilt because its Book
        ended is still the night the timer was set for."""
        with self._lock:
            self._release_book()
            # Restore, not rebuild. Up Next survives going off air, so going
            # back on picks up the same list — including the episode that was
            # playing, which sits at its head and gets its resume seek from
            # tick() as usual. The Sonos queue itself still has to be thrown
            # away and re-staged: it may have had Spotify played through it,
            # and its signed URLs expire within hours.
            saved = self.db.up_next_order()
            orphaned = self.db.revert_queued_except(saved)
            player.clear_queue()
            news, restored = self._queue_plan()
            # Resolve every URL at once — the pool _top_up has always used.
            # Staging is a network round trip apiece, a redirect chain at a
            # 20s timeout, and taken one at a time it is the entire cost of
            # going on air: ten episodes spent 26 seconds of dead air at an
            # 08:00 alarm before the first sound.
            resolved, failed = self._stage_batch(news + restored, player)
            for episode in failed:  # dead link: _enqueue's own verdict, batched
                self.db.mark_skipped(episode["id"])
            news_ids = {ep["id"] for ep in news}
            enqueued = [ep for ep, uri, local_path in resolved
                        if self._enqueue(player, ep, staged=(uri, local_path))]
            staged = sum(1 for ep in enqueued if ep["id"] not in news_ids)
            # The queue this builds is the whole product — news first, then
            # the list the listener left behind, then rotation. When any of
            # that goes missing there is nothing else to reconstruct it from,
            # so say what was laid down.
            logger.info("start: %d news, %d/%d restored of %d saved, %d orphans "
                        "released, queue=%d", len(news), staged, len(restored),
                        len(saved), orphaned, player.queue_length())
            self._top_up(player, 0,
                         {ep["id"] for ep in news} | {ep["id"] for ep in restored})
            if player.queue_length() == 0:
                if self.db.kv_get("dj_state") == "playing":
                    player.stop()
                    self.db.kv_set("dj_state", "stopped")
                    self._set_paused(False)
                    self._sleep_clear()
                return "Nothing to play — add a station first"
            self._mark_transport_cmd()
            player.play_from_queue(0)
            self.db.kv_set("dj_state", "playing")
            self._set_paused(False)
            # Bank what was just laid down rather than waiting for the first
            # tick: the list the restore was read from is now out of date by
            # everything the top-up added, and a crash before that tick would
            # otherwise lose the difference.
            try:
                _q, matches, cur_idx, _cur = self._match_queue(player)
                self._bank_order(matches, cur_idx)
            except Exception:
                logger.exception("start: could not bank Up Next")
            # a fresh on-air session must treat whatever is current as
            # "just became current" so a pending resume_seconds (e.g. from
            # an overnight stop_off_air on this same long-lived instance)
            # gets its one-shot seek instead of being silently overwritten
            # by tick()'s position-tracking branch.
            self._resume_tracking_episode_id = None
            self._seek_to_pending_resume(player)
            return None

    # How long start() waits for Sonos to begin playing before it seeks to the
    # saved place itself. Past this, the first tick does it, as it always has.
    _START_SEEK_WAIT_SECONDS = 5.0

    def _seek_to_pending_resume(self, player) -> None:
        """Put the speaker at the saved place as soon as it plays, rather than
        on the next tick: until then it plays from 0:00, which is what going
        back to the speakers from a browser sounded like. Sonos ignores a seek
        while it is still buffering, so this waits for PLAYING. The same
        one-shot the tick applies, so the tick then just tracks the place.
        Caller holds the lock."""
        deadline = time.monotonic() + self._START_SEEK_WAIT_SECONDS
        try:
            while player.transport_state() != "PLAYING":
                if time.monotonic() >= deadline:
                    return
                time.sleep(0.25)
            _q, matches, cur_idx, _cur = self._match_queue(player)
            episode = matches[cur_idx] if cur_idx < len(matches) else None
            if episode is None or episode["resume_seconds"] is None:
                return
            player.seek_seconds(max(0, int(episode["resume_seconds"]) - 10))
            if not self._is_book(episode):
                self.db.set_resume(episode["id"], None)
            self._resume_tracking_episode_id = str(episode["id"])
            self.db.kv_set("resume_episode_id", str(episode["id"]))
        except Exception:
            logger.exception("start: could not seek to the saved place")
            self._invalidate_player()

    # ── the reconcile loop ────────────────────────────────────────────
    def tick(self) -> None:
        with self._lock:
            if self.db.kv_get("dj_state") != "playing":
                return
            player = self.get_player()
            if player is None:
                return
            try:
                queue, matches, cur_idx, cur = self._match_queue(player)
                transport = player.transport_state()
            except Exception:
                logger.exception("tick: cannot read player state")
                self._invalidate_player()
                return
            if self._pending_start_at is not None and transport == "PLAYING":
                elapsed = time.monotonic() - self._pending_start_at
                self._pending_start_at = None
                if elapsed > self._SLOW_START_WARN_SECONDS:
                    episode = matches[cur_idx] if cur_idx < len(matches) else None
                    title = episode["title"] if episode is not None else "unknown episode"
                    logger.warning(
                        "slow playback start: %.0fs from transport command to "
                        "PLAYING for %r — Sonos was buffering/transitioning "
                        "that whole time, not our own request handling",
                        elapsed, title)
            queued = self.db.episodes_with_status("queued")
            # hijack detection: none of our staged items remain on the queue
            if queued and not any(m is not None for m in matches):
                logger.info("queue no longer ours — standing down")
                # A Book is held, not released: Play brings it back.
                self._restore_book_status()
                self.db.revert_all_queued()
                self.db.kv_set("dj_state", "stopped")
                return
            # Bank the speaker's position for the current track BEFORE
            # retiring anything. A track can be current and already past the
            # needle in the same tick when Sonos advances mid-read, and the
            # evidence has to exist by the time _retire() asks for it.
            if cur is not None and cur.position:
                here = matches[cur_idx] if cur_idx < len(matches) else None
                if here is not None:
                    # Only while PLAYING: a paused or loading speaker still
                    # reports a position, and that is no proof of sound. The
                    # 17 Nov PBS News Hour was paused 3s after a skip, before
                    # it ever played, and the position read overnight booked
                    # it as heard when Sonos later refused its link.
                    if transport == "PLAYING":
                        self.db.record_observed(here["id"], cur.position)
                    # A show with no itunes:duration can never produce a
                    # valid gpodder `total` for a paused position, so
                    # backfill it from the one place a length can still
                    # come from: Sonos's own read.
                    if cur.duration:
                        self.db.set_duration_if_unknown(here["id"], cur.duration)
            # everything before the current position has been listened past —
            # if it actually played; _retire() is what tells those apart
            for i in range(min(cur_idx, len(matches))):
                if matches[i] is not None:
                    self._retire(matches[i])
            # current episode: one-shot resume seek, then position tracking.
            # is_new_current distinguishes "this episode just became current"
            # (apply the pending seek once) from "still current" (keep
            # tracking position) — without it both branches fire in
            # alternating ticks and the episode never progresses.
            episode = matches[cur_idx] if cur_idx < len(matches) else None
            if episode is not None and cur is not None:
                is_new_current = self._resume_tracking_episode_id != str(episode["id"])
                if is_new_current and episode["resume_seconds"] is not None:
                    player.seek_seconds(max(0, int(episode["resume_seconds"]) - 10))
                    if not self._is_book(episode):
                        self.db.set_resume(episode["id"], None)
                elif not is_new_current and transport == "PLAYING":
                    self.db.set_resume(episode["id"], cur.position)
                self._resume_tracking_episode_id = str(episode["id"])
                self.db.kv_set("resume_episode_id", str(episode["id"]))
            # The sleep timer, after position tracking so it reads a fresh
            # place in the track, and before everything below it: once it has
            # gone off air there is no session left to insert news into or
            # top up, and stop_off_air() has already banked the order.
            if self._sleep_step(player, matches, cur_idx, cur, transport):
                return
            # Bank the running order, current track first. This is what makes
            # Up Next durable: the Sonos queue is thrown away at the next
            # start(), so if the order is not written down here there is
            # nothing to restore it from. Written every tick because a
            # reorder, a drop or a play-now can land between any two of them.
            self._bank_order(matches, cur_idx)
            # Nothing is staged behind a Book: hours on, those links would
            # have expired. Up Next waits in the saved order just banked.
            if episode is not None and self._is_book(episode):
                self._adopt_book(player, matches, cur_idx)
                if transport == "STOPPED" and not self._is_paused():
                    if self._book_finished(episode):
                        self._finish(episode)
                        self._stage_session(player)
                    else:
                        # Stopped mid-Book without being asked: hold it so
                        # Play resumes at its Place.
                        self._restore_book_status()
                        self.db.kv_set("dj_state", "stopped")
                return
            # news insertion: fresh news exists and the next track isn't news
            news = self.db.fresh_news()
            if news:
                nxt = matches[cur_idx + 1] if cur_idx + 1 < len(matches) else None
                next_is_news = False
                if nxt is not None:
                    feed = self.db.get_feed(nxt["feed_id"])
                    next_is_news = bool(feed and feed["is_news"])
                if not next_is_news:
                    insert_at = cur_idx + 1
                    for ep in news:
                        if self._enqueue(player, ep, insert_at):
                            insert_at += 1
            # keep QUEUE_AHEAD tracks ahead of the needle
            self._top_up(player, cur_idx, ids_of(matches))
            # survive hitting the end of the queue between ticks — but never
            # against a pause. STOPPED is not only what Sonos reports at the
            # end of a queue; it is also what a speaker reports for the first
            # ticks after it reboots, and a firmware update at 03:47 is how
            # this branch turned a session paused the previous morning back on
            # in the middle of the night.
            if (transport == "STOPPED" and not self._is_paused()
                    and player.queue_length() - cur_idx - 1 > 0):
                self._mark_transport_cmd()
                player.play_from_queue(cur_idx)
                # play_from_queue restarts the track at its top, and the
                # position tracking above would then bank that as the
                # listener's place — overwriting the real one within a tick.
                # Forgetting what was current hands the next tick the one-shot
                # resume seek instead, so a recovery mid-episode picks the
                # listener up where they stopped.
                self._resume_tracking_episode_id = None
            # Last, because it renumbers every slot behind the needle and
            # nothing after it may use cur_idx or matches again.
            self._prune_dead_rows(player, matches, cur_idx)

    # ── transport controls ────────────────────────────────────────────
    _NO_SPEAKER = "No Sonos speaker available — pick one first"

    def play(self) -> str | None:
        """The dashboard's single play/pause toggle calls play or pause
        based on transport state; play = start or resume. A Book on air or
        held is what it resumes, however long ago it was paused."""
        with self._lock:
            player = self.get_player()
            if player is None:
                return self._NO_SPEAKER
            # TRANSITIONING counts as already on air: a Play arriving in the
            # split second after a skip — from a client that polled before we
            # re-rendered — must not fall through to start(), which clears the
            # queue and rebuilds the session out from under the track Sonos is
            # in the middle of starting.
            transport = player.transport_state()
            if (self.db.kv_get("dj_state") == "playing"
                    and transport in ("PAUSED_PLAYBACK", "TRANSITIONING")):
                if transport == "TRANSITIONING" or not self._pause_is_stale():
                    player.play()
                    self._set_paused(False)
                    return None
                # Paused long enough for the queue's links to have died:
                # re-stage instead. Up Next and the place survive start() —
                # the place banked here first, as stop_off_air() does, so it
                # does not hang on what pause() banked hours ago.
                self._save_resume(player)
            book = self._book_on_air()
            if book is not None:
                self._sleep_clear()  # as start() does
                return self._play_book(player, book)
            return self.start()

    def pause(self) -> str | None:
        with self._lock:
            player = self.get_player()
            if player is None:
                return self._NO_SPEAKER
            self._save_resume(player)
            player.pause()
            self._set_paused(True)
            return None

    def stop_off_air(self) -> None:
        """Off air. Up Next is left standing — going off air is a pause on the
        station, not a decision to throw away the queue. Banked here as well
        as on the tick so a Stop right after a reorder keeps it."""
        with self._lock:
            # First, so the volume a fade borrowed is handed back even if the
            # stop below fails. Also covers the timer firing this itself.
            self._sleep_clear()
            player = self.get_player()
            if player is not None:
                self._save_resume(player)
                try:
                    _q, matches, cur_idx, _cur = self._match_queue(player)
                    self._bank_order(matches, cur_idx)
                except Exception:
                    logger.exception("stop: could not bank Up Next")
                try:
                    player.stop()
                except Exception:
                    logger.exception("stop failed")
                    self._invalidate_player()
            self._release_book()
            self.db.kv_set("dj_state", "stopped")
            # Off air is its own answer to "should tick() play?" — dj_state
            # alone stops it. Cleared so a pause left standing from before
            # can't outlive the session that made it.
            self._set_paused(False)

    # ── seeking ───────────────────────────────────────────────────────
    # ── sleep timer ───────────────────────────────────────────────────
    # One station, two ways to end the night: stop when the current episode
    # finishes, or fade out over a set number of minutes and stop then.
    #
    # State lives in kv rather than on self, for the reason the pause flag
    # does: the process outlives most sessions but not all of them, and a
    # restart at 23:05 must neither silently disarm a timer set at 23:00 nor
    # leave a half-faded volume behind for the 08:00 alarm to play into.
    _SLEEP_MAX_MINUTES = 240
    _SLEEP_KEYS = ("sleep_mode", "sleep_remaining", "sleep_total", "sleep_volume")

    def _episode_remaining(self, matches, cur_idx: int, cur) -> int | None:
        """Seconds left in the current track, or None when nothing knows its
        length. Takes the caller's queue snapshot rather than reading the
        player again, so the identity and the position come from the same
        moment. Sonos's own duration wins and the feed's itunes:duration is
        the fallback — the same pair the deck shows, because streams that
        report duration 0 are exactly the ones the DB can still answer for."""
        if cur is None:
            return None
        duration = cur.duration
        if not duration:
            episode = matches[cur_idx] if cur_idx < len(matches) else None
            duration = episode["duration_seconds"] if episode is not None else None
        if not duration:
            return None
        return max(0, int(duration) - int(cur.position))

    def set_sleep_timer(self, mode: str, minutes: int | None = None) -> str | None:
        """Arm the timer. 'episode' stops when the current episode ends;
        'fade' steps the volume down over `minutes` and stops at the bottom.

        Re-arming replaces whatever was set, handing back a fade's volume
        first so the two never compound."""
        with self._lock:
            if self.db.kv_get("dj_state") != "playing":
                return "Not on air — press Play first"
            player = self.get_player()
            if player is None:
                return self._NO_SPEAKER
            if mode == "episode":
                try:
                    _q, matches, cur_idx, cur = self._match_queue(player)
                except Exception:
                    logger.exception("sleep: cannot read the current track")
                    self._invalidate_player()
                    return "Speaker unreachable"
                if self._episode_remaining(matches, cur_idx, cur) is None:
                    # Refused rather than guessed: without a length there is
                    # no end to stop at, and a timer that never fires is
                    # worse than one that was never set.
                    return "This episode has no length — set a fade instead"
                self._sleep_clear()
                self.db.kv_set("sleep_mode", "episode")
                return None
            if mode == "fade":
                if minutes is None or minutes < 1 or minutes > self._SLEEP_MAX_MINUTES:
                    return f"minutes must be 1–{self._SLEEP_MAX_MINUTES}"
                # Clear before reading the volume, never after: re-arming
                # part-way through a fade would otherwise bank the faded-down
                # level as the new full volume, and each re-arm would ratchet
                # the station quieter for good.
                self._sleep_clear()
                try:
                    volume = player.get_volume()
                except Exception:
                    logger.exception("sleep: cannot read the volume to fade from")
                    self._invalidate_player()
                    return "Speaker unreachable"
                self.db.kv_set("sleep_mode", "fade")
                self.db.kv_set("sleep_remaining", str(minutes * 60))
                self.db.kv_set("sleep_total", str(minutes * 60))
                self.db.kv_set("sleep_volume", str(int(volume)))
                return None
            return f"unknown sleep mode: {mode}"

    def cancel_sleep_timer(self) -> str | None:
        with self._lock:
            self._sleep_clear()
            return None

    def _sleep_clear(self) -> None:
        """Disarm, and hand back the volume a fade borrowed. Every path that
        ends a session calls this, because the timer only means anything
        inside the one that set it."""
        volume = self.db.kv_get("sleep_volume")
        for key in self._SLEEP_KEYS:
            self.db.kv_del(key)
        if volume is None:
            return
        player = self.get_player()
        if player is None:
            return
        try:
            player.set_volume(int(volume))
        except Exception:
            logger.exception("sleep: could not restore the volume")
            self._invalidate_player()

    def _sleep_step(self, player, matches, cur_idx: int, cur,
                    transport: str) -> bool:
        """One tick of the armed timer. Returns True once it has taken the
        station off air, which is the caller's cue to stop reconciling a
        session that no longer exists.

        Nothing advances unless audio is actually playing: a station paused
        at 23:40 is already quiet, and running the countdown down through
        the pause would put it off air the moment someone pressed Play."""
        mode = self.db.kv_get("sleep_mode")
        if mode is None or transport not in self._LIVE_TRANSPORT:
            return False
        if mode == "episode":
            remaining = self._episode_remaining(matches, cur_idx, cur)
            # A skip can land on a track whose length nothing knows, which
            # the arm-time check could not have refused. Hold armed rather
            # than guess an ending: the next track that has a length gets it.
            if remaining is None or remaining > self.cfg.tick_seconds:
                return False
            logger.info("sleep timer: episode ending — going off air")
            episode = matches[cur_idx] if cur_idx < len(matches) else None
            finished_book = (episode is not None
                             and self._is_book(episode)
                             and self._book_finished(episode))
            self.stop_off_air()
            if finished_book:
                self._finish(episode)
            return True
        remaining = int(self.db.kv_get("sleep_remaining") or 0) - self.cfg.tick_seconds
        if remaining <= 0:
            logger.info("sleep timer: fade complete — going off air")
            self.stop_off_air()     # hands the borrowed volume back
            return True
        self.db.kv_set("sleep_remaining", str(remaining))
        total = int(self.db.kv_get("sleep_total") or 0)
        start = int(self.db.kv_get("sleep_volume") or 0)
        if total > 0:
            # Recomputed from the starting volume each tick rather than
            # stepped down from wherever the dial is now, so a manual nudge
            # mid-fade doesn't permanently rescale the ramp.
            try:
                player.set_volume(max(0, round(start * remaining / total)))
            except Exception:
                logger.exception("sleep: could not step the volume down")
                self._invalidate_player()
        return False

    def seek_abs(self, seconds: int) -> str | None:
        with self._lock:
            player = self.get_player()
            if player is None:
                return self._NO_SPEAKER
            cur = player.current()
            if cur is None:
                return "Nothing is playing"
            upper = cur.duration - 1 if cur.duration > 0 else int(seconds)
            player.seek_seconds(max(0, min(int(seconds), max(0, upper))))
            return None

    def seek_rel(self, delta: int) -> str | None:
        with self._lock:
            player = self.get_player()
            if player is None:
                return self._NO_SPEAKER
            cur = player.current()
            if cur is None:
                return "Nothing is playing"
            return self.seek_abs(cur.position + delta)

    # ── the dispositions ──────────────────────────────────────────────
    def _skip(self, disposition: Literal["later", "archive", "done", "defer"]) -> str | None:
        """Take the current episode off the air. Every disposition shares
        this prologue — fill first when this is the last track so there is
        something to advance to, advance or stop, then drop the outgoing slot —
        and differ only in what becomes of the episode afterwards."""
        with self._lock:
            player = self.get_player()
            if player is None:
                return self._NO_SPEAKER
            queue, matches, cur_idx, cur = self._match_queue(player)
            episode = matches[cur_idx] if cur_idx < len(matches) else None
            if episode is None:
                return "Current track isn't a station episode"
            if disposition == "defer" and self._is_book(episode):
                return self._BOOK_ONLY_PLAYS_NOW
            book = self._is_book(episode)
            if book:
                if cur is not None:
                    self._bank_place(player, episode, cur)
                self._release_book()  # nothing is staged behind it to advance to
                if disposition == "done":
                    self._finish(episode, never=True, keep_place=True)
                elif disposition == "archive":
                    self.db.archive_episode(episode["id"])
                # "later" keeps prior status and Place, both left by _release_book.
                # An empty library is no reason to call the skip a failure.
                self._stage_session(player)
                return None
            if player.queue_length() - cur_idx - 1 == 0:
                self._top_up(player, cur_idx, ids_of(matches))  # last one: fill first
            if player.queue_length() - cur_idx - 1 > 0:
                self._mark_transport_cmd()
                player.play_from_queue(cur_idx + 1)  # advance
                self._set_paused(False)
            else:
                player.stop()
            player.remove_from_queue(cur_idx)  # then drop the skipped item
            if disposition == "done":
                self._finish(episode, never=True)
            elif disposition in ("later", "archive"):
                self.db.revert_to_new(episode["id"])
                self.db.remove_from_up_next(episode["id"])  # let go, not waiting
                self.db.set_resume(episode["id"], None)  # replays fresh another day
                if self.db.kv_get("resume_episode_id") == str(episode["id"]):
                    self.db.kv_del("resume_episode_id")
                if disposition == "archive":
                    self.db.unrelease_episode(episode["id"])
            else:
                self._hold_in_up_next(player, episode, cur, matches, cur_idx)
            return None

    def skip_later(self) -> str | None:
        return self._skip("later")

    def skip_done(self) -> str | None:
        return self._skip("done")

    def skip_archive(self) -> str | None:
        return self._skip("archive")

    def defer_current(self) -> str | None:
        """Hold the playing episode in Up Next rather than sending it back to
        rotation: the news goes on now, and this picks up where it stopped."""
        return self._skip("defer")

    def _news_run(self, matches, cur_idx: int) -> int:
        """How many news episodes sit in an unbroken run directly after the
        needle. Read off the feed, the way tick()'s own insertion reads it, not
        off the episode row.

        The run stops at the first slot that is not a matched news episode — an
        unmatched slot ends it rather than being stepped over, because a slot
        we cannot identify is not one we can claim to have counted past."""
        n = 0
        for i in range(cur_idx + 1, len(matches)):
            episode = matches[i]
            if episode is None:
                break
            feed = self.db.get_feed(episode["feed_id"])
            if not (feed and feed["is_news"]):
                break
            n += 1
        return n

    def _hold_in_up_next(self, player, episode, cur, matches,
                         cur_idx: int) -> None:
        """Put the outgoing episode back into Up Next behind the news, holding
        its place. The inverse of the "later" tail: status, saved order and
        position all stay exactly as they were, and the row is pinned for the
        same reason a hand-queued one is — an episode you were listening to a
        second ago is one you chose.

        The offset floors at one item. Taken literally, "after the news block"
        with no news ahead lands the episode at the head of Up Next — next
        again — so advancing would replay it on the spot and the whole control
        would amount to nothing.

        The stored `play_uri` is re-added as-is rather than re-resolved: the row
        is already staged and correct, and a second resolve would hand back a
        different expiry token."""
        if cur is not None:
            self.db.set_resume(episode["id"], cur.position)
        dest = cur_idx + max(1, self._news_run(matches, cur_idx))
        feed = self.db.get_feed(episode["feed_id"])
        # `dest` needs no adjustment for the removal that just happened: taking
        # the outgoing row out shifts the block down one, so inserting at the
        # original index lands just after it — the same arithmetic move_in_queue
        # documents for moving a row down. Past the end, append.
        player.add_to_queue(episode["play_uri"], episode["title"],
                            feed["title"] if feed else "",
                            dest if dest < player.queue_length() else None)
        self.db.set_pinned(episode["id"], True)

    def drop_from_queue(self, episode_id: int,
                        disposition: str = "later",
                        at: str | None = None) -> str | None:
        """Remove an upcoming episode from Up Next. "later" recycles it to
        the new pool — the DJ will pick it again another day; "archive" sends
        it to the back catalog; "done" marks it played so it never comes
        back; "heard" is "done" for a listen made elsewhere (the phone), so
        it counts as heard rather than dismissed. Same dispositions as Skip, minus
        "defer": a queued episode is already waiting its turn. The current
        track isn't droppable (that's what Skip is for). Off air, a saved row
        the stopped speaker doesn't hold only has to leave the saved order
        (_drop_off_air), speaker or no speaker; so does every row while a
        Book is on air or held."""
        with self._lock:
            if self._book_on_air() is not None:
                return (self._drop_off_air(episode_id, disposition, at=at)
                        if episode_id in self.db.up_next_order()
                        else "That episode isn't in Up Next")
            off_air_row = (self.db.kv_get("dj_state") != "playing"
                           and episode_id in self.db.up_next_order())
            player = self.get_player()
            if player is None:
                return (self._drop_off_air(episode_id, disposition, at=at)
                        if off_air_row else self._NO_SPEAKER)
            _, matches, cur_idx, _cur = self._match_queue(player)
            for idx in range(cur_idx + 1, len(matches)):
                ep = matches[idx]
                if ep is not None and ep["id"] == episode_id:
                    player.remove_from_queue(idx)
                    # refill BEFORE reverting: the target is still 'queued'
                    # here, so the top-up can't immediately re-pick it
                    self._top_up(player, cur_idx, ids_of(matches))
                    if disposition in ("done", "heard"):
                        self._finish(ep, never=disposition == "done", at=at)
                    else:
                        self.db.revert_to_new(ep["id"])
                        if disposition == "archive":
                            self.db.unrelease_episode(ep["id"])
                    self.db.remove_from_up_next(ep["id"])
                    return None
            if off_air_row:
                return self._drop_off_air(episode_id, disposition, at=at)
            if disposition == "done":  # news listed off air, not yet staged
                return self.drop_for_good(episode_id)
            return "That episode isn't in Up Next"

    def _drop_off_air(self, episode_id: int, disposition: str,
                      at: str | None = None) -> str | None:
        """drop_from_queue for a saved row the stopped speaker doesn't hold:
        one past its window, a pick a browser asked for (queue_rotation_pick),
        or the one the speaker stopped on. Off air nothing is on air, and
        behind a Book nothing is staged, so the saved order is the whole of
        Up Next and the row only has to leave it."""
        episode = self.db.get_episode(episode_id)
        if episode is None or episode["status"] not in ("new", "queued"):
            return "That episode isn't in Up Next"
        if disposition in ("done", "heard"):
            self._finish(episode, never=disposition == "done", at=at)
        else:
            self.db.revert_to_new(episode_id)
            if disposition == "archive":
                self.db.unrelease_episode(episode_id)
        self.db.remove_from_up_next(episode_id)
        if self.db.kv_get("resume_episode_id") == str(episode_id):
            self.db.kv_del("resume_episode_id")
        return None

    def drop_for_good(self, episode_id: int) -> str | None:
        """Mark an episode heard without it being on the speaker: one added
        to rotation by mistake, missed news, or news waiting off air. One on
        the speaker goes through drop_from_queue, which also unqueues it."""
        with self._lock:
            episode = self.db.get_episode(episode_id)
            if episode is None or episode["status"] not in ("new", "skipped"):
                return "Only an unplayed or missed episode can be dropped here"
            self._finish(episode, never=True, keep_place=self._is_book(episode))
            self.db.remove_from_up_next(episode_id)
            return None

    def start_over(self, episode_id: int) -> str | None:
        """Clear an Episode's Place. If it is on air right now, seek the
        speaker back to the top too."""
        with self._lock:
            episode = self.db.get_episode(episode_id)
            if episode is None:
                return "no such episode"
            self.db.set_resume(episode_id, None)
            if self.db.kv_get("dj_state") == "playing":
                player = self.get_player()
                if player is not None and self._at_needle(player, episode_id):
                    player.seek_seconds(0)
                    self._resume_tracking_episode_id = str(episode_id)
                    return None
            if self.db.kv_get("resume_episode_id") == str(episode_id):
                self.db.kv_del("resume_episode_id")
            return None

    def review_episodes(self, episode_ids: list[int],
                        decision: str) -> tuple[int, int]:
        """Apply a review decision (db.REVIEW_WRITES). Returns how many rows
        moved and how many were held back. An episode on the speaker leaves
        it before it leaves rotation, so the one on air, and every one while
        the speaker can't be reached, stays put. Off air nothing is on air:
        what the stopped speaker doesn't give up (the one it stopped on, a
        pick a browser asked for, anything past its window) is released
        anyway, as drop_from_queue releases it. The lock covers the queue
        state an episode leaving rotation must leave."""
        with self._lock:
            queued = (set() if decision == "keep"
                      else {e["id"] for e in self.db.episodes_with_status("queued")}
                      & set(episode_ids))
            player, cur_idx, staged, unqueued = self._unqueue(queued)
            held = queued - unqueued
            book = self._book_on_air()
            if book is not None or self.db.kv_get("dj_state") != "playing":
                # behind a Book, as off air, only the Book itself is on air
                on_air = {book["id"]} if book is not None else set()
                for i in held - on_air:
                    self.db.revert_to_new(i)
                held &= on_air
            moved, local_paths = self.db.review_episodes(
                [i for i in episode_ids if i not in held], decision)
            if decision != "keep":
                gone = set(moved)
                order = self.db.up_next_order()
                if gone.intersection(order):
                    self.db.set_up_next([i for i in order if i not in gone])
                if self.db.kv_get("resume_episode_id") in {str(i) for i in gone}:
                    self.db.kv_del("resume_episode_id")
            for path in local_paths:
                audio.delete_local(path)
            if player is not None and unqueued:  # after the decision: no re-pick
                try:
                    self._top_up(player, cur_idx, staged)
                except Exception:  # the decision stands; the next tick refills
                    logger.exception("review: refill after unqueue failed")
                    self._invalidate_player()
            return len(moved), len(held)

    def _unqueue(self, episode_ids: set[int]
                 ) -> tuple["SonosPlayer | None", int, set[int], set[int]]:
        """Take these episodes off the speaker's queue, back to 'new', leaving
        the one on air alone. Returns (player, needle index, ids still staged,
        ids taken off) for the refill that follows."""
        if not episode_ids:
            return None, 0, set(), set()
        unqueued: set[int] = set()
        try:
            player = self.get_player()
            if player is None:
                return None, 0, set(), unqueued
            _, matches, cur_idx, _cur = self._match_queue(player)
            slots = [i for i in range(cur_idx + 1, len(matches))
                     if matches[i] is not None and matches[i]["id"] in episode_ids]
            for i in reversed(slots):  # back to front, so earlier slots keep their index
                player.remove_from_queue(i)
                unqueued.add(matches[i]["id"])
                self.db.revert_to_new(matches[i]["id"])
        except Exception:
            logger.exception("review: could not take episodes off the speaker")
            self._invalidate_player()
            return None, 0, set(), unqueued
        return player, cur_idx, ids_of(matches) - unqueued, unqueued

    def set_station_kind(self, feed_id: int, kind: str) -> str | None:
        """Make a Station a Series, or an ordinary Station again. Becoming a
        Series takes its Episodes out of Up Next at once, as a review decision
        takes them out (review_episodes): off the speaker, out of the saved
        order, unpinned, each keeping its Place. The one on air plays on, a
        Book from here. Ceasing to be one only writes the kind: its unheard
        Books are Rotation's to pick again. The kind is written before the
        refill, so the refill cannot pick the Series back."""
        with self._lock:
            if kind != "series":
                book = self._book_on_air()
                if book is not None and book["feed_id"] == feed_id:
                    self.db.kv_del(self._BOOK_KEY)
                self.db.set_feed_kind(feed_id, kind)
                return None
            ours = {e["id"] for e in self.db.episodes_for_feed(feed_id)}
            queued = {e["id"] for e in self.db.episodes_with_status("queued")} & ours
            player, cur_idx, staged, unqueued = self._unqueue(queued)
            # Claimed rows the speaker did not give up. Off air all of them
            # go back; on air the staged ones stay (the one on air, and every
            # one while the speaker can't be reached).
            loose = queued - unqueued
            if self.db.kv_get("dj_state") == "playing":
                loose = loose - staged if player is not None else set()
            elif self.db.kv_get("resume_episode_id") in {str(i) for i in ours}:
                self.db.kv_del("resume_episode_id")
            for i in loose:
                self.db.revert_to_new(i)
            order = self.db.up_next_order()
            if ours.intersection(order):
                self.db.set_up_next([i for i in order if i not in ours])
            self.db.clear_pins(feed_id)
            self.db.set_feed_kind(feed_id, kind)
            if player is not None:
                try:
                    if self.db.kv_get("dj_state") == "playing":
                        _q, matches, cur_idx, _cur = self._match_queue(player)
                        self._adopt_book(player, matches, cur_idx)
                    if unqueued and self._book_on_air() is None:
                        self._top_up(player, cur_idx, staged)
                except Exception:  # the kind stands; the next tick catches up
                    logger.exception("kind change: could not restage the queue")
                    self._invalidate_player()
            return None

    # How close to the end a remote 'play' action must land to count as
    # finished. Matches the slack AntennaPod itself applies (its default
    # "smart mark as played" is 30s) with room either side.
    _REMOTE_DONE_SLACK = 60
    _RECENT_LISTEN_KEY = "last_device_listen_at"
    _RECENT_LISTEN_WINDOW = timedelta(minutes=5)

    def _record_device_listen(self, at: str | None) -> None:
        """Remember the newest listen timestamp reported by a Device (progress,
        ended, or skip) so wake schedules can stay quiet while the listener is
        actively listening on a Device."""
        ts = at or utcnow_iso()
        if (self.db.kv_get(self._RECENT_LISTEN_KEY) or "") < ts:
            self.db.kv_set(self._RECENT_LISTEN_KEY, ts)

    def _recent_device_listen(self, now: datetime) -> bool:
        """Whether a Device reported a listen whose own timestamp falls within
        the 5 minutes before `now`. A listen stamped after `now` is not recent."""
        raw = self.db.kv_get(self._RECENT_LISTEN_KEY)
        if not raw:
            return False
        try:
            listened_at = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return False
        if listened_at.tzinfo is None:
            listened_at = listened_at.replace(tzinfo=timezone.utc)
        now_utc = (now.astimezone(timezone.utc) if now.tzinfo is not None
                   else now.astimezone().astimezone(timezone.utc))
        delta = now_utc - listened_at
        return timedelta() <= delta <= self._RECENT_LISTEN_WINDOW

    def apply_remote_action(self, episode_id: int, position: int,
                            total: int | None, at: str | None = None) -> None:
        """Apply a playback report from an external client (the gpodder sync
        API) through the same functions the DJ itself uses for a Sonos
        listen, so rotation's no-repeat guard and the in_order/story logic
        honor it exactly as if it had played here.

        Only a 'play' action reaches this — see gpodder.py, which maps
        'new'/'download'/'delete' to nothing before calling in. The phone
        says nothing about finishing, so it is read off how close to the end
        the position landed. `at` is when the phone says it got there
        ('...Z'); a late upload must not beat a place banked since."""
        finished = total is not None and total - position <= self._REMOTE_DONE_SLACK
        self._apply_listen(episode_id, position,
                           "ended" if finished else "progress", at=at)

    def report_from_device(
        self, episode_id: int, position: int,
        event: Literal["progress", "ended", "skip", "heard", "start_over"],
        at: str | None = None, duration: int | None = None,
    ) -> None:
        """A playback report from a Device (browser or phone app). Unlike
        gpodder, a Device names the event explicitly, may carry a duration to
        fill an unknown length, and records a recent-listen timestamp for
        progress, ended, and skip."""
        self._apply_listen(episode_id, position, event, at=at,
                           duration=duration, from_device=True)

    @staticmethod
    def _is_stale(episode, at: str | None) -> bool:
        """Whether a remote report stamped `at` predates what this Episode
        already has banked: older than `resume_at`, or not newer than
        `played_at`. Absent `at` means server now and is never stale."""
        if at is None:
            return False
        if (episode["resume_at"] or "") > at:
            return True
        return bool(episode["played_at"] and episode["played_at"] >= at)

    def _retire_paused_current(self, player, episode, matches, cur_idx: int,
                               never: bool, at: str | None) -> None:
        """The speakers are paused on this Episode and a Device finished or
        skipped it: settle it, remove its queue slot without issuing a play,
        and keep the pause flag so tick() stays quiet. When nothing follows it
        on the speaker (including any Book), the session stands down."""
        book = self._is_book(episode)
        self._finish(episode, never=never, at=at)
        self.db.remove_from_up_next(episode["id"])
        try:
            player.remove_from_queue(cur_idx)
        except Exception:
            logger.exception("could not remove retired track from paused speaker")
            self._invalidate_player()
        has_next = not book and any(m is not None for m in matches[cur_idx + 1:])
        if has_next:
            self._bank_order(matches, cur_idx + 1)
            self._resume_tracking_episode_id = None
        else:
            self.db.kv_set("dj_state", "stopped")
            self._set_paused(False)
            self._sleep_clear()

    def _apply_listen(
        self, episode_id: int, position: int,
        event: Literal["progress", "ended", "skip", "heard", "start_over"],
        at: str | None = None, duration: int | None = None,
        from_device: bool = False,
    ) -> None:
        """Bank a listen that happened somewhere other than the speaker:
        a resume position, start over, or the episode heard/skipped and out
        of Up Next.

        Off air, a progress listen to an ordinary unheard Episode also puts
        it at the head of the saved Up Next, pinned. A Book, or a Heard or
        Archived Episode, banks its Place without changing status or leading
        Up Next; `ended` on an Archived Episode marks it Heard.

        A report older than what the episode has banked since (`at` older than
        resume_at, or not newer than played_at) is stale and dropped before
        every branch, including the paused-speaker settle."""
        with self._lock:
            episode = self.db.get_episode(episode_id)
            if episode is None:
                return
            if duration is not None and duration > 0:
                self.db.set_duration_if_unknown(episode_id, int(duration))
            if from_device and event in ("progress", "ended", "skip"):
                self._record_device_listen(at)
            on_air = self.db.kv_get("dj_state") == "playing"
            if on_air:
                player = self.get_player()
                at_needle = False
                matches: list = []
                cur_idx = 0
                transport = None
                if player is not None:
                    try:
                        _, matches, cur_idx, _cur = self._match_queue(player)
                        current = matches[cur_idx] if cur_idx < len(matches) else None
                        at_needle = current is not None and current["id"] == episode_id
                        if at_needle:
                            transport = player.transport_state()
                    except Exception:
                        logger.exception("could not read the speaker's queue")
                        self._invalidate_player()
                        player = None
                if at_needle and player is not None:
                    if transport in self._LIVE_TRANSPORT:
                        logger.info("ignoring remote report for the episode playing (%s)",
                                    episode_id)
                        return
                    if self._is_stale(episode, at):
                        logger.info("ignoring a stale remote report for %s", episode_id)
                        return
                    if event == "progress":
                        try:
                            player.seek_seconds(max(0, position))
                        except Exception:
                            logger.exception("could not move the paused speaker")
                            self._invalidate_player()
                            return
                        self.db.set_resume(episode["id"], max(0, position), at)
                        logger.info("moved the paused speaker to a remote place (%s at %ss)",
                                    episode["id"], position)
                        return
                    if event == "start_over":
                        try:
                            player.seek_seconds(0)
                        except Exception:
                            logger.exception("could not reset the paused speaker")
                            self._invalidate_player()
                            return
                        self.db.set_resume(episode["id"], None)
                        self._resume_tracking_episode_id = str(episode["id"])
                        return
                    self._retire_paused_current(
                        player, episode, matches, cur_idx,
                        never=event in ("skip", "heard"), at=at)
                    return
                if player is None and self.db.kv_get("resume_episode_id") == str(episode_id):
                    logger.info("ignoring remote report for the episode on air (%s)",
                                episode_id)
                    return
            if self._is_stale(episode, at):
                logger.info("ignoring a stale remote report for %s", episode_id)
                return
            if event == "start_over":
                self.db.set_resume(episode_id, None)
                if not on_air and self.db.kv_get("resume_episode_id") == str(episode_id):
                    self.db.kv_del("resume_episode_id")
                return
            if event == "progress":
                self.db.set_resume(episode_id, max(0, position), at)
                if (not on_air and position > 0 and self._newer_than_head(at)
                        and not self._is_book(episode)
                        and episode["status"] not in ("played", "archived")):
                    self._lead_up_next(episode)
                return
            never = event in ("skip", "heard")
            # Only on air is a queued episode really on the speaker. Off air
            # the speaker still holds the last session's tracks, but start()
            # throws them away, and dropping one there would top up a stopped
            # speaker with episodes nobody is going to hear from it.
            if episode["status"] == "queued" and on_air:
                if (self.get_player() is not None
                        and self.drop_from_queue(
                            episode_id, "done" if never else "heard", at=at) is None):
                    return
            self._finish(episode, never=never, at=at)
            # Out of the saved order explicitly, as every removal is: status
            # alone would put it back the moment Undo or Keep made it 'new'.
            self.db.remove_from_up_next(episode_id)

    def _newer_than_head(self, at: str | None) -> bool:
        """Whether a place reached at `at` (None: now) is later than the one
        the head of the saved Up Next carries. A head with no place yields."""
        if at is None:
            return True
        order = self.db.up_next_order()
        head = self.db.get_episode(order[0]) if order else None
        return head is None or (head["resume_at"] or "") <= at

    def _lead_up_next(self, episode) -> None:
        """Put an episode at the head of the saved Up Next, pinned so Refresh
        all keeps it. A 'new' one is claimed as queue_rotation_pick claims a
        pick, so rotation cannot add it a second time. Caller holds the lock."""
        order = self.db.up_next_order()
        if episode["status"] == "new":
            self.db.mark_queued(episode["id"], None)
        if not episode["pinned"]:
            self.db.set_pinned(episode["id"], True)
        if order[:1] != [episode["id"]]:
            self.db.set_up_next([episode["id"]] + [i for i in order if i != episode["id"]])

    def _at_needle(self, player, episode_id: int) -> bool:
        """Is this the episode the speaker is on? An unreadable speaker says
        no, which lets the finish through as it did before this check."""
        try:
            _, matches, cur_idx, _cur = self._match_queue(player)
        except Exception:
            logger.exception("could not read the speaker's queue")
            self._invalidate_player()
            return False
        current = matches[cur_idx] if cur_idx < len(matches) else None
        return current is not None and current["id"] == episode_id

    def next_for_device(self, count: int = 1) -> tuple[list, str | None]:
        """Hand a Device more Episodes to play, capped at queue_ahead.

        Off air: appends up to `count` Rotation picks (never a Book) to the
        saved Up Next and returns them.
        Speakers paused: picks nothing new; returns the Episodes behind the
        paused needle (or the saved Up Next when paused on a Book).
        Speakers playing: refused."""
        limit = max(1, min(int(count), self.cfg.queue_ahead))
        with self._lock:
            if self.db.kv_get("dj_state") == "playing":
                player = self.get_player()
                playing = (not self._is_paused()
                           or (player is not None and self._transport_live(player)))
                if playing:
                    return [], "The speakers have the station"
                if self._book_on_air() is not None:
                    return [ep for ep in self._waiting() if not self._is_book(ep)], None
                if player is not None:
                    try:
                        _, matches, cur_idx, _cur = self._match_queue(player)
                        current_id = (matches[cur_idx]["id"]
                                      if cur_idx < len(matches) and matches[cur_idx] is not None
                                      else None)
                        behind = [m for m in matches[cur_idx + 1:]
                                  if m is not None and not self._is_book(m)]
                        seen = {ep["id"] for ep in behind}
                        tail = [ep for ep in self._waiting()
                                if ep["id"] not in seen
                                and ep["id"] != current_id
                                and not self._is_book(ep)]
                        return behind + tail, None
                    except Exception:
                        logger.exception("device next: cannot read paused speaker")
                        self._invalidate_player()
                rid = self.db.kv_get("resume_episode_id")
                return [ep for ep in self._waiting()
                        if not self._is_book(ep) and str(ep["id"]) != rid], None
            cutoff = retry_cutoff_iso(self._RETRY_COOLDOWN_MINUTES)
            picked_ids: list[int] = []
            for _ in range(limit):
                episode = pick_next(self.db, cutoff)
                if episode is None:
                    break
                self.db.mark_queued(episode["id"], None)
                picked_ids.append(int(episode["id"]))
            if not picked_ids:
                return [], "Nothing to play — add a station first"
            self.db.set_up_next(self.db.up_next_order() + picked_ids)
            return self.db.episodes_by_ids(picked_ids), None

    def queue_rotation_pick(self) -> str | None:
        """Add the rotation's next pick to the end of the saved Up Next."""
        _, error = self.next_for_device(1)
        return error

    def edit_up_next_from_device(
        self, action: Literal["next", "last", "move"], episode_id: int,
        *, playing_id: int | None = None, to: int | None = None,
    ) -> str | None:
        """Edit Up Next from a Device. Off air (and behind a Book) this writes
        the saved order only and never wakes or touches the speakers. On air
        without a Book it delegates to the existing speaker verbs."""
        with self._lock:
            episode = self.db.get_episode(episode_id)
            if episode is None:
                return "no such episode"
            if self._is_book(episode):
                return self._BOOK_ONLY_PLAYS_NOW
            if self.db.kv_get("dj_state") == "playing" and self._book_on_air() is None:
                if action == "next":
                    return self.play_episode(episode_id, "next")
                if action == "last":
                    return self.play_episode(episode_id, "last")
                return self.move_in_queue(episode_id, int(to or 0))
            if action == "move":
                order = [ep["id"] for ep in self._waiting()]
                if episode_id not in order:
                    return "That episode isn't in Up Next"
                order.remove(episode_id)
                order.insert(max(0, int(to or 0)), episode_id)
                self.db.set_up_next(order)
                return None
            if action == "last":
                self._save_in_up_next([episode], lead=False)
                self.db.set_pinned(episode_id, True)
                return None
            if episode["status"] != "queued":
                self.db.mark_queued(episode_id, None)
            rest = [ep["id"] for ep in self._waiting() if ep["id"] != episode_id]
            if (playing_id is not None and rest[:1] == [playing_id]
                    and episode_id != playing_id):
                self.db.set_up_next([playing_id, episode_id] + rest[1:])
            else:
                self.db.set_up_next([episode_id] + rest)
            self.db.set_pinned(episode_id, True)
            return None

    def _restage_paused_episode(self, player, episode) -> str | None:
        """Re-stage an ordinary Episode that was paused past the stale limit
        without inserting news ahead of it or overwriting its banked Place."""
        self._sleep_clear()
        waiting = [ep for ep in self._waiting() if not self._is_book(ep)]
        ordered = [episode] + [ep for ep in waiting if ep["id"] != episode["id"]]
        window = ordered[:self.cfg.queue_ahead]
        player.clear_queue()
        resolved, failed = self._stage_batch(window, player)
        for ep in failed:
            self.db.mark_skipped(ep["id"])
        for ep, uri, local_path in resolved:
            self._enqueue(player, ep, staged=(uri, local_path))
        self._top_up(player, 0, {ep["id"] for ep in window})
        if player.queue_length() == 0:
            self.db.kv_set("dj_state", "stopped")
            self._set_paused(False)
            return "Nothing to play — add a station first"
        self._mark_transport_cmd()
        player.play_from_queue(0)
        self.db.kv_set("dj_state", "playing")
        self._set_paused(False)
        try:
            _q, matches, cur_idx, _cur = self._match_queue(player)
            self._bank_order(matches, cur_idx)
        except Exception:
            logger.exception("to_speakers: could not bank Up Next")
        self._resume_tracking_episode_id = None
        self._seek_to_pending_resume(player)
        return None

    def to_speakers(self, episode_id: int, position: int,
                    at: str | None = None) -> str | None:
        """Play on speakers: move listening from a Device to the speakers in
        one request, carrying its Place under the newest-wins rule."""
        with self._lock:
            episode = self.db.get_episode(episode_id)
            if episode is None:
                return "no such episode"
            player = self.get_player()
            if player is None:
                return self._NO_SPEAKER
            if at is None or (episode["resume_at"] or "") <= at:
                self.db.set_resume(episode_id, max(0, position), at)
                episode = self.db.get_episode(episode_id)
            place = episode["resume_seconds"]
            on_air = self.db.kv_get("dj_state") == "playing"
            if on_air and self._at_needle(player, episode_id):
                transport = player.transport_state()
                if transport not in self._LIVE_TRANSPORT:
                    if transport == "PAUSED_PLAYBACK" and not self._pause_is_stale():
                        if place is not None:
                            player.seek_seconds(max(0, int(place)))
                        player.play()
                        self._set_paused(False)
                        self._resume_tracking_episode_id = str(episode_id)
                        self.db.kv_set("resume_episode_id", str(episode_id))
                        return None
                    if self._is_book(episode):
                        self._sleep_clear()
                        return self._play_book(player, episode)
                    return self._restage_paused_episode(player, episode)
            if self._is_book(episode):
                return self.play_episode(episode_id, "now")
            if episode["status"] in ("archived", "played"):
                error = self.play_episode(episode_id, "now", resume=place)
                if error is None:
                    self._seek_to_pending_resume(player)
                return error
            if not on_air:
                self._save_in_up_next([episode], lead=True)
                self.db.set_pinned(episode_id, True)
                return self.start()
            error = self.play_episode(episode_id, "now", resume=place)
            if error is None:
                self._seek_to_pending_resume(player)
            return error

    def take_over(self) -> tuple[sqlite3.Row | None, int, str, str | None]:
        """Continue here: pause the speakers when on air and return the
        Episode with its banked Place and server clock; off air, pause nothing
        and return the head of Up Next."""
        with self._lock:
            if self.db.kv_get("dj_state") == "playing":
                player = self.get_player()
                if player is None:
                    return None, 0, utcnow_iso(), self._NO_SPEAKER
                try:
                    _, matches, cur_idx, cur = self._match_queue(player)
                except Exception:
                    logger.exception("take_over: cannot read player state")
                    self._invalidate_player()
                    return None, 0, utcnow_iso(), "Speaker unreachable"
                episode = matches[cur_idx] if cur_idx < len(matches) else None
                if episode is None:
                    return None, 0, utcnow_iso(), "Current track isn't a station episode"
                err = self.pause()
                if err is not None:
                    return None, 0, utcnow_iso(), err
                now_iso = utcnow_iso()
                fresh = self.db.get_episode(episode["id"]) or episode
                position = (int(fresh["resume_seconds"])
                            if fresh["resume_seconds"] is not None
                            else (int(cur.position) if cur is not None else 0))
                return fresh, position, now_iso, None
            now_iso = utcnow_iso()
            news = self.db.fresh_news()
            leading = {ep["id"] for ep in news}
            up_next = news + [
                ep for ep in self._waiting()
                if ep["id"] not in leading and not self._is_book(ep)
            ]
            if not up_next:
                return None, 0, now_iso, None
            head = up_next[0]
            return head, int(head["resume_seconds"] or 0), now_iso, None

    def unskip_on_device(self, episode_id: int, position: int) -> str | None:
        """Undo a Skip a browser made off air: back in rotation, at its place,
        and at the head of the saved Up Next, where the browser plays it again
        and the speakers would resume it. The off-air counterpart of the Play
        now that Undo sends on air. Keep alone would leave it out of Up Next,
        which the skip left for good (_apply_listen). Claimed as
        queue_rotation_pick claims a pick: 'new' again, it is its show's oldest,
        and the next pick would add it a second time. On air the speakers own
        the list, so this declines."""
        with self._lock:
            if self.db.kv_get("dj_state") == "playing":
                return "The speakers have the station"
            episode = self.db.get_episode(episode_id)
            if episode is not None and self._is_book(episode):
                return self._BOOK_ONLY_PLAYS_NOW
            moved, _paths = self.db.review_episodes([episode_id], "keep")
            if not moved:
                return "That episode can't go back in Up Next"
            self.db.mark_queued(episode_id, None)
            self.db.set_resume(episode_id, max(0, position))
            self.db.set_up_next(
                [episode_id] + [i for i in self.db.up_next_order() if i != episode_id])
            return None

    def move_in_queue(self, episode_id: int, to_position: int) -> str | None:
        """Move an episode to `to_position` within Up Next.

        Positions are expressed in Up Next terms, not raw Sonos queue
        indices, because the two drift apart: tick() strips a finished
        episode's `queued` status but never removes the track, so the head
        of the Sonos queue fills with slots the listener can't see.

        SoCo has no reorder for the playback queue — reorder_sonos_playlist
        works on saved playlists, not Q:0 — so a move is a remove and a
        re-add at the target. It re-adds the URI already staged rather than
        re-resolving, which keeps a drag free of network round trips.
        Behind a Book the rows are only in the saved order, and move there."""
        with self._lock:
            if self._book_on_air() is not None:
                order = [ep["id"] for ep in self._waiting()]
                if episode_id not in order:
                    return "That episode isn't in Up Next"
                order.remove(episode_id)
                order.insert(max(0, to_position), episode_id)
                self.db.set_up_next(order)
                return None
            player = self.get_player()
            if player is None:
                return self._NO_SPEAKER
            _, matches, cur_idx, _cur = self._match_queue(player)
            up_next = [i for i in range(cur_idx + 1, len(matches))
                       if matches[i] is not None]
            from_idx = next((i for i in up_next
                             if matches[i]["id"] == episode_id), None)
            if from_idx is None:
                return "That episode isn't in Up Next"
            to_idx = up_next[max(0, min(to_position, len(up_next) - 1))]
            if to_idx == from_idx:
                return None
            episode = matches[from_idx]
            feed = self.db.get_feed(episode["feed_id"])
            player.remove_from_queue(from_idx)
            # to_idx works unadjusted in both directions. Moving down, taking
            # the row out first shifts the target up one, so inserting at the
            # original index lands just after it; moving up, nothing below
            # from_idx shifts, so the row lands exactly where asked.
            player.add_to_queue(episode["play_uri"], episode["title"],
                                feed["title"] if feed else "", to_idx)
            return None

    def group_all(self) -> str | None:
        with self._lock:
            player = self.get_player()
            if player is None:
                return self._NO_SPEAKER
            try:
                player.group_all()
                return None
            except Exception:
                logger.exception("partymode failed")
                self._invalidate_player()
                return "Grouping failed"

    def set_group_member(self, ip: str, member: bool) -> str | None:
        """Add or remove one room from the group hearing this station.

        Dropping the coordinator is refused rather than obeyed. The Sonos
        queue, the needle and the resume position all live on that device,
        and _match_queue reads the station's whole state from it — removing
        it would strand playback, and honouring the request properly would
        mean transferring the queue mid-episode, which is the most delicate
        operation in this file and not worth building to service a checkbox.

        The guard lives here rather than in the template because the
        transport API is documented and plain HTTP: a UI-only guard is one
        curl away from being bypassed."""
        if not ip:
            return "missing ip"
        with self._lock:
            player = self.get_player()
            if player is None:
                return self._NO_SPEAKER
            try:
                if not member and ip == player.coordinator_ip():
                    return "That room is holding the queue — switch rooms instead."
                if member:
                    player.join(ip)
                else:
                    player.unjoin(ip)
                return None
            except Exception:
                logger.exception("group change failed for %s", ip)
                self._invalidate_player()
                return "Speaker unreachable"

    def _play_book(self, player, book, resume: int | None = None) -> str | None:
        """Put a Book on the speaker, alone, at its Place (or at `resume`).
        Off air Up Next stays as it was saved. On air what is playing goes to
        the head of it, pinned, at the place the speaker reached, with the
        rows staged behind it following; a Book playing is released instead.
        Caller holds the lock."""
        try:
            uri, local_path = self._stage_uri(book, player)
        except Exception:
            logger.exception("failed to stage book %s", book["id"])
            return "Could not queue that episode"
        if self.db.kv_get("dj_state") == "playing":
            _q, matches, cur_idx, cur = self._match_queue(player)
            current = matches[cur_idx] if cur_idx < len(matches) else None
            self._bank_order(matches, cur_idx)
            if current is not None and cur is not None:
                self._bank_place(player, current, cur)
            if current is not None and not self._is_book(current):
                self.db.set_pinned(current["id"], True)
        else:
            self._sleep_clear()
        marked = self._book_on_air()
        if marked is None or marked["id"] != book["id"]:
            self._release_book()
        # Staged again off its own session it is still 'queued', and the
        # marker already holds the status to give back.
        if book["status"] != "queued":
            self._mark_book(book["id"], book["status"])
        if resume is not None:
            self.db.set_resume(book["id"], max(0, int(resume)))
        feed = self.db.get_feed(book["feed_id"])
        player.clear_queue()
        player.add_to_queue(uri, book["title"], feed["title"] if feed else "")
        self.db.mark_queued(book["id"], uri, local_path)
        self._mark_transport_cmd()
        player.play_from_queue(0)
        self.db.kv_set("dj_state", "playing")
        self._set_paused(False)
        self.db.kv_set("resume_episode_id", str(book["id"]))
        self._resume_tracking_episode_id = None
        self._seek_to_pending_resume(player)
        return None

    def play_episode(self, episode_id: int,
                     mode: Literal["next", "now", "last"],
                     resume: int | None = None) -> str | None:
        """Force-play a specific episode, any status. mode="next" queues it
        right after the current track; mode="now" interrupts immediately;
        mode="last" appends it to the end of Up Next. `resume` is where to
        pick it up, in seconds: the way back from a skip, which cleared the
        position the episode had reached.
        For the on-air bootstrap we reuse start(); for the actual interrupt
        we inline the skip logic rather than delegating to _skip(), because
        _skip() re-reads _match_queue and can race with Sonos naturally
        advancing to the next track between our _enqueue() call and _skip()'s
        read — causing _skip() to see that shifted track as "current" and
        accidentally remove it from the queue.

        A Book plays by mode="now" alone, and by itself (_play_book). While
        one is on air or held, "next" and "last" only write the saved order."""
        with self._lock:
            episode = self.db.get_episode(episode_id)
            if episode is None:
                return "no such episode"
            book = self._book_on_air()
            if self._is_book(episode):
                if mode != "now":
                    return self._BOOK_ONLY_PLAYS_NOW
                player = self.get_player()
                if player is None:
                    return self._NO_SPEAKER
                if (resume is None and book is not None and book["id"] == episode_id
                        and self.db.kv_get("dj_state") == "playing"):
                    # On air already, and its Place is where it is.
                    if (self._transport_live(player)
                            and self._at_needle(player, episode_id)):
                        return None
                    return self.play()
                return self._play_book(player, episode, resume)
            if mode != "now" and book is not None:
                self._save_in_up_next([episode], lead=mode == "next")
                self.db.set_pinned(episode_id, True)
                return None
            if self.db.kv_get("dj_state") != "playing":
                error = self.start()
                if error == self._NO_SPEAKER:
                    return error
                # error may be "Nothing to play" if start()'s own rotation/
                # news/resume bootstrap found nothing -- irrelevant here,
                # we have an explicit episode to play regardless.
                self.db.kv_set("dj_state", "playing")
            player = self.get_player()
            if player is None:
                return self._NO_SPEAKER
            queue, matches, cur_idx, cur = self._match_queue(player)
            current = matches[cur_idx] if cur_idx < len(matches) else None
            # current_index() falls back to a positional guess when it can't
            # pin the needle by URI. Restarting in place on a guess is how an
            # expired copy got seek(0) while the fresh one was never staged,
            # so only take the shortcut when a real URI hit found the needle.
            needle_found = bool(cur is not None and cur.uri
                                and cur_idx < len(queue)
                                and audio.uris_match(queue[cur_idx], cur.uri))
            if (mode == "now" and needle_found
                    and current is not None and current["id"] == episode_id):
                return self.seek_abs(resume or 0)  # already playing it -- just restart
            # Resolve before enqueueing: the purge below needs the URI, and
            # _enqueue would otherwise resolve a second time and hand back a
            # different expiry token.
            try:
                staged = self._stage_uri(episode, player)
            except Exception:
                logger.exception("failed to stage episode %s", episode_id)
                self.db.mark_skipped(episode_id)
                return "Could not queue that episode"
            # Take the episode off the queue wherever it already sits before
            # staging it again. Play now is almost always pressed on a row in
            # Up Next, and staging a second copy leaves the first one there —
            # the episode then reads as playing AND upcoming, because both
            # slots resolve to the same episode row. Move it, don't copy it.
            #
            # Match on the raw queue URI, not through `matches`: once an
            # episode is marked played its play_uri is cleared, so its leftover
            # queue rows are invisible to the match and every replay adds one
            # more. Enough of them pile up behind the needle that tick() finds
            # one before cur_idx and finishes the episode on the spot. Every
            # copy normalizes to the same URI, so one comparison catches them
            # all. Walk high to low so each index stays valid as we remove, and
            # follow the needle down if a copy sat behind it. The needle's own
            # slot is left to the transport code below, which retires it.
            for idx in range(len(queue) - 1, -1, -1):
                if idx == cur_idx or not audio.uris_match(queue[idx], staged[0]):
                    continue
                player.remove_from_queue(idx)
                if idx < cur_idx:
                    cur_idx -= 1
            if current is None:
                insert_at = 0  # nothing playing: it becomes the whole session
            elif mode == "last":
                insert_at = None  # append — the end of Up Next
            else:
                insert_at = cur_idx + 1
            if not self._enqueue(player, episode, insert_at, staged):
                return "Could not queue that episode"
            # Queued by hand, so it arrives pinned: losing an episode you
            # chose because you did not also think to pin it is the same
            # silent loss the playback check exists to prevent. Unpin it from
            # the row if you would rather a refresh re-rolled it.
            self.db.set_pinned(episode_id, True)
            self.db.kv_set("last_feed_id", str(episode["feed_id"]))
            if resume is not None:
                # tick() seeks an episode to its banked position once, when it
                # becomes current. One skipped and brought back between two
                # ticks is still the episode tick() last tracked: it would read
                # as "still current" and have this position overwritten rather
                # than sought. So forget it was tracked.
                self.db.set_resume(episode_id, max(0, int(resume)))
                if self._resume_tracking_episode_id == str(episode_id):
                    self._resume_tracking_episode_id = None
            if book is not None:
                if current is not None and current["id"] == book["id"] and cur is not None:
                    self._bank_place(player, current, cur)
                self._release_book()
            if current is None:
                self._mark_transport_cmd()
                player.play_from_queue(insert_at)
                self._set_paused(False)
            elif mode == "now":
                # _enqueue just placed the episode at cur_idx+1, so there is
                # always a track to advance to — no top-up needed here.
                # Use cur_idx from the snapshot above; re-reading via _skip()
                # would open a race window where Sonos can advance between
                # the two reads and cause the wrong episode to be removed.
                self._mark_transport_cmd()
                player.play_from_queue(cur_idx + 1)
                self._set_paused(False)
                player.remove_from_queue(cur_idx)
                # The outgoing track can BE this episode when the needle sat on
                # a stale copy of it — recycling it then would revert the row we
                # just queued and drop it straight back out of Up Next.
                if current["id"] != episode_id and not self._is_book(current):
                    self.db.revert_to_new(current["id"])
                    self.db.remove_from_up_next(current["id"])
                    self.db.set_resume(current["id"], None)
                    if self.db.kv_get("resume_episode_id") == str(current["id"]):
                        self.db.kv_del("resume_episode_id")
            return None

    def pin_episode(self, episode_id: int, pinned: bool) -> str | None:
        """Mark an Up Next row to survive "Refresh all", or stop it doing so.

        A property of the row, not a list of its own: pinning changes nothing
        about where an episode sits or when it plays, only whether a refresh
        is allowed to re-roll it."""
        episode = self.db.get_episode(episode_id)
        if episode is None:
            return "no such episode"
        if self._is_book(episode):
            return self._BOOK_ONLY_PLAYS_NOW
        self.db.set_pinned(episode_id, bool(pinned))
        return None

    def refresh_queue(self) -> str | None:
        """Re-roll the DJ's picks. Pinned rows and the track on air stay put;
        everything else goes back in the pool and the queue fills again from
        rotation.

        The escape hatch a durable queue needs — without it a list you have
        stopped wanting is one you have to dismantle by hand."""
        with self._lock:
            # Behind a Book, as off air, only the saved order is re-rolled.
            staged = (self.db.kv_get("dj_state") == "playing"
                      and self._book_on_air() is None)
            player = self.get_player()
            saved = self.db.up_next_order()
            on_air = None
            cur_idx = 0
            matches: list = []
            if player is not None and staged:
                try:
                    _q, matches, cur_idx, _cur = self._match_queue(player)
                    here = matches[cur_idx] if cur_idx < len(matches) else None
                    on_air = here["id"] if here is not None else None
                except Exception:
                    logger.exception("refresh: cannot read the queue")
                    self._invalidate_player()
                    return "Speaker unreachable"
            drop = {i for i in self.db.unpinned_in(saved) if i != on_air}
            if not drop:
                return None
            self.db.set_up_next([i for i in saved if i not in drop])
            for episode_id in drop:
                self.db.revert_to_new(episode_id)
            if player is None or not staged:
                return None
            try:
                # Take the dropped rows off the speaker, high to low so each
                # index stays valid, then let the top-up refill from rotation.
                for idx in range(len(matches) - 1, cur_idx, -1):
                    ep = matches[idx]
                    if ep is not None and ep["id"] in drop:
                        player.remove_from_queue(idx)
                self._top_up(player, cur_idx, ids_of(matches))
            except Exception:
                logger.exception("refresh: could not restage the queue")
                self._invalidate_player()
                return "Speaker unreachable"
            logger.info("refresh: re-rolled %d of %d", len(drop), len(saved))
            return None

    def story_parts(self, episode) -> list:
        """Every still-unheard part of the multi-part story this episode
        belongs to, oldest first. Empty when the title carries no part marker.

        Unheard means 'new' or 'queued' — a part already sitting in Up Next
        still belongs to the story, and queueing the story just moves it into
        line. Includes the given episode whatever its status, since asking for
        the story off a part you have already heard should still queue the
        rest, but no other played part, so replaying part 3 doesn't drag parts
        1 and 2 back out of the archive.

        Grouped by story_key, which keeps the whole title: truncating at the
        first separator would collapse every "SYMHC Classics: …" episode into
        one sixteen-part story."""
        key = feeds.story_key(episode["title"])
        if key is None:
            return []
        parts = [ep for ep in self.db.episodes_for_feed(episode["feed_id"])
                 if feeds.story_key(ep["title"]) == key
                 and (ep["status"] in ("new", "queued")
                      or ep["id"] == episode["id"])]
        return sorted(parts, key=lambda ep: (ep["published_at"], ep["id"]))

    def queue_story(self, episode_id: int) -> str | None:
        """Append a whole multi-part story to Up Next, in order.

        The rotation's story guard offered as a deliberate action. Resolving is
        done off the lock and all at once: every part costs a network round
        trip with a 20-second timeout, and the lock serialises tick() along
        with every transport control the dashboard can send, so five parts
        against a dead CDN would freeze the board for a minute and a half.
        The wake alarm moved its refresh off the lock for the same reason."""
        with self._lock:
            episode = self.db.get_episode(episode_id)
            if episode is None:
                return "no such episode"
            if self._is_book(episode):
                return self._BOOK_ONLY_PLAYS_NOW
            parts = self.story_parts(episode)
            if not parts:
                return "That episode isn't part of a story"
            if self._book_on_air() is not None:
                self._save_in_up_next(parts, lead=False)
                return None
            if self.db.kv_get("dj_state") != "playing":
                error = self.start()
                if error == self._NO_SPEAKER:
                    return error
                self.db.kv_set("dj_state", "playing")
            player = self.get_player()
            if player is None:
                return self._NO_SPEAKER
            try:
                _, matches, cur_idx, _cur = self._match_queue(player)
            except Exception:
                logger.exception("queue_story: cannot read the queue")
                self._invalidate_player()
                return "Speaker unreachable"
            # A part on air right now is already where it should be. Appending
            # it would leave two queue rows for one episode — the ambiguity
            # that makes a queue impossible to reconcile — because "last" has
            # no transport step to retire the needle's own slot the way "now"
            # does.
            on_air = matches[cur_idx] if cur_idx < len(matches) else None
            pending = [p for p in parts
                       if on_air is None or p["id"] != on_air["id"]]

        staged, failed = self._stage_batch(pending, player)
        for ep in failed:
            self.db.mark_skipped(ep["id"])

        with self._lock:
            if self._book_on_air() is not None:  # put on while these resolved
                self._save_in_up_next([ep for ep, _uri, _lp in staged], lead=False)
                return None
            try:
                queue, _matches, cur_idx, _cur = self._match_queue(player)
                # Drop any copy already sitting in Up Next before appending, so
                # queueing a story a listener half-queued moves those parts
                # into line rather than doubling them.
                for idx in range(len(queue) - 1, -1, -1):
                    if idx != cur_idx and any(audio.uris_match(queue[idx], uri)
                                              for _ep, uri, _lp in staged):
                        player.remove_from_queue(idx)
                for ep, uri, local_path in staged:
                    self._enqueue(player, ep, None, (uri, local_path))
            except Exception:
                logger.exception("queue_story: could not stage the story")
                self._invalidate_player()
                return "Could not queue that story"
        logger.info("queued %d of a %d-part story from episode %s",
                    len(staged), len(parts), episode_id)
        return None

    def set_volume(self, value: int) -> str | None:
        with self._lock:
            player = self.get_player()
            if player is None:
                return self._NO_SPEAKER
            try:
                player.set_volume(value)
                return None
            except Exception:
                logger.exception("set volume failed")
                self._invalidate_player()
                return "Speaker unreachable"

    # ── wake schedules ────────────────────────────────────────────────
    def warm_next_start(self, now: datetime | None = None) -> None:
        """A few minutes before an alarm is due, resolve the URLs it will
        need — so the listener isn't waiting on redirect chains at 08:00.

        Nothing is stored and nothing is staged. The whole value is the DNS
        and redirect-chain caches the resolution leaves behind: the same ten
        episodes measured 25.2s to resolve cold on the deployed library and
        5.5s warm. It writes nothing, takes no lock and never marks an
        episode, so the worst a bad warm can cost is the round trips it made.

        Resolution only, never a download: under DOWNLOAD_MODE staging pulls
        whole episodes, and doing that here would double the transfer for an
        alarm that is about to do it properly."""
        now = now or datetime.now().astimezone()
        upcoming = next_start(self.db.list_schedules(), now)
        if upcoming is None or self._warmed_for == upcoming:
            return
        if not timedelta() < upcoming - now <= timedelta(minutes=self.cfg.warm_minutes):
            return
        # Claimed before the work, not after: warming takes seconds and the
        # loop ticks throughout, so a flag set at the end would let every
        # tick in the window start a warm of its own.
        self._warmed_for = upcoming
        feeds.refresh_news(self.db, self.cfg)
        news, restored = self._queue_plan()
        episodes = news + restored
        if not episodes:
            return
        logger.info("warming %d URLs for the %s start", len(episodes),
                    upcoming.strftime("%a %H:%M"))
        started = time.monotonic()
        with ThreadPoolExecutor(
                max_workers=min(self._STAGE_WORKERS, len(episodes))) as pool:
            list(pool.map(self._warm_one, episodes))
        logger.info("warmed %d URLs in %.1fs", len(episodes),
                    time.monotonic() - started)

    def _warm_one(self, episode) -> None:
        """One URL resolved and thrown away. A failure here is a non-event:
        the episode is not marked, because the alarm's own staging is what
        decides whether a link is dead, and a warm-up that skipped episodes
        on a transient error would empty the queue it exists to speed up."""
        try:
            audio.resolve_audio_url(episode["audio_url"], self.cfg.user_agent)
        except Exception as exc:
            logger.info("warm-up: %s did not resolve (%s)",
                        episode["id"], type(exc).__name__)

    def check_schedules(self, now: datetime | None = None) -> None:
        now = now or datetime.now().astimezone()  # LOCAL time — TZ matters in Docker
        due = [s for s in self.db.list_schedules()
               if schedule_due(s, now, self.cfg.grace_minutes)]
        if not due:
            return
        # Fetch the headlines BEFORE taking the lock, and fetch only the news
        # feeds. This is network I/O, and the lock serializes tick() and every
        # transport control the dashboard can send — holding it across a full
        # library refresh froze the UI for minutes at alarm time. Refreshing
        # here rather than per-schedule also means two alarms due in the same
        # window fetch once between them, not once each.
        feeds.refresh_news(self.db, self.cfg)
        with self._lock:
            for schedule in due:
                logger.info("wake schedule %s (%s) firing", schedule["id"], schedule["time"])
                # Only burn the once-per-day token once we know the fire attempt
                # was resolved (succeeded, was a no-op, or hit a terminal error).
                # A transient failure — e.g. the speaker isn't discoverable yet
                # right after a reboot — must NOT mark the schedule fired, so the
                # remaining grace-window ticks get a chance to retry.
                if self._fire_wake(now):
                    self.db.set_last_fired(schedule["id"], now.date().isoformat())

    # ── status for the dashboard poll ─────────────────────────────────
    def stations_list(self) -> list[dict]:
        """Every Station and Series with counts and failure tallies, read from
        the database alone. Shared by GET /api/feeds and GET /api/status."""
        counts = self.db.counts_by_feed()
        failures = self.db.failure_counts_by_feed()
        return [
            {
                "id": f["id"], "title": f["title"], "url": f["url"],
                "image_url": f["image_url"],
                "description": f["description"],
                "is_news": bool(f["is_news"]), "enabled": bool(f["enabled"]),
                "kind": f["kind"],
                "category_id": f["category_id"],
                "skip_titles": skip_titles_of(f),
                "counts": {s: counts.get(f["id"], {}).get(s, 0)
                           for s in ("new", "queued", "played", "skipped", "archived")},
                "failures": failures.get(f["id"], 0),
            }
            for f in self.db.list_feeds()
        ]

    def snapshot_rows(self) -> tuple[dict, list, list, list, dict]:
        """Everything GET /device/snapshot shows, read from the database alone
        under the lock so it never contacts a speaker."""
        with self._lock:
            feeds_list = self.db.list_feeds()
            feeds_by_id = {f["id"]: f for f in feeds_list}
            dj_state = self.db.kv_get("dj_state")
            book = self._book_on_air()
            if dj_state == "playing":
                state = "paused" if self._is_paused() else "playing"
                if book is not None:
                    ep_id: int | None = int(book["id"])
                else:
                    raw_rid = self.db.kv_get("resume_episode_id")
                    if (raw_rid and raw_rid.isdigit()
                            and self.db.get_episode(int(raw_rid)) is not None):
                        ep_id = int(raw_rid)
                    else:
                        waiting = [ep for ep in self._waiting() if not self._is_book(ep)]
                        ep_id = int(waiting[0]["id"]) if waiting else None
            else:
                state = "off"
                ep_id = int(book["id"]) if book is not None else None
            speakers = {"state": state, "episode_id": ep_id}
            if dj_state != "playing" and book is None:
                news = self.db.fresh_news()
                leading = {ep["id"] for ep in news}
                up_next = news + [
                    ep for ep in self._waiting()
                    if ep["id"] not in leading and not self._is_book(ep)
                ]
            else:
                up_next = [ep for ep in self._waiting() if not self._is_book(ep)]
            in_progress = self.db.episodes_with_place()
            series = [
                (f, self.db.books_for_series(f["id"]))
                for f in feeds_list if f["kind"] == "series"
            ]
            return speakers, up_next, in_progress, series, feeds_by_id

    def status(self) -> dict:
        now = datetime.now().astimezone()
        schedules = self.db.list_schedules()
        data: dict = {
            "dj_state": self.db.kv_get("dj_state") or "stopped",
            "transport": None,
            "speaker": None,
            "now_playing": None,
            "up_next": [],
            "stations": self.stations_list(),
            "schedules": [
                {"id": s["id"], "time": s["time"],
                 "days": sorted(parse_days(s["days"])), "enabled": bool(s["enabled"])}
                for s in schedules
            ],
            "categories": [
                {"id": cat["id"], "name": cat["name"],
                 "rotation_enabled": bool(cat["rotation_enabled"]),
                 "station_count": cat["station_count"]}
                for cat in self.db.list_categories()
            ],
            "next_start": None,
            "recently_played": [
                {"title": e["title"], "show": e["feed_title"], "feed_id": e["feed_id"],
                 "played_at": e["played_at"]}
                for e in self.db.recently_played()
            ],
            # Episodes the speaker accepted and then made no sound on. Surfaced
            # because the failure is otherwise invisible: playback moves on, and
            # without this the only symptom is an episode you queued not being
            # the one you hear.
            "recent_failures": [
                {"title": e["title"], "show": e["feed_title"], "feed_id": e["feed_id"],
                 "failed_at": e["last_failed_at"], "attempts": e["failure_count"],
                 "given_up": e["status"] == "skipped"}
                for e in self.db.recent_failures()
            ],
            "download_mode": self.cfg.download_mode,
            "review_pending": self.db.review_pending(),
            "volume": None,
            # Armed sleep timer, if any. 'remaining' counts seconds: a fade
            # knows its own, an episode timer takes it from the track and so
            # only has one once the player has been read below.
            "sleep": None,
        }
        sleep_mode = self.db.kv_get("sleep_mode")
        if sleep_mode == "fade":
            data["sleep"] = {"mode": "fade",
                             "remaining": int(self.db.kv_get("sleep_remaining") or 0),
                             "total": int(self.db.kv_get("sleep_total") or 0)}
        elif sleep_mode == "episode":
            data["sleep"] = {"mode": "episode", "remaining": None, "total": None}
        upcoming = next_start(schedules, now)
        data["next_start"] = upcoming.strftime("%a %H:%M") if upcoming else None

        def entry(ep) -> dict:
            feed = self.db.get_feed(ep["feed_id"])
            return {"episode_id": ep["id"], "title": ep["title"],
                    "show": feed["title"] if feed else "",
                    "feed_id": ep["feed_id"],
                    "is_news": bool(feed and feed["is_news"]),
                    "kind": feed["kind"] if feed else "station",
                    "image_url": ep["image_url"] or (feed["image_url"] if feed else None),
                    "published_at": ep["published_at"],
                    "pinned": bool(ep["pinned"]),
                    "duration": ep["duration_seconds"],
                    "chapters": (json.loads(ep["chapters_json"])
                                 if ep["chapters_json"] else None),
                    # where a listen elsewhere left off: what a browser
                    # playing Up Next off air starts from
                    "resume": ep["resume_seconds"],
                    "description": ep["description"]}

        # Off air Up Next still exists — it just isn't on the speaker. Show it
        # from the saved order so the queue can be read and rearranged before
        # going on, rather than looking empty until something is playing.
        # Unplayed news leads it, as going on air will stage it. Behind a Book,
        # on air or held, the saved order is all of it: news waits for the
        # Book to end, and a row's position here is where a reorder puts it.
        book = self._book_on_air()
        if book is not None:
            data["up_next"] = [entry(ep) for ep in self._waiting()]
            if data["dj_state"] != "playing":
                data["now_playing"] = {**entry(book),
                                       "position": book["resume_seconds"] or 0}
        elif data["dj_state"] != "playing":
            news = self.db.fresh_news()
            leading = {ep["id"] for ep in news}
            data["up_next"] = [entry(ep) for ep in news] + [
                entry(ep) for ep in self._waiting() if ep["id"] not in leading]
            # The deck names what Play will start — the head of that list, at
            # its own place — not the stopped speaker's leftover needle, which
            # points at another row once its track is heard elsewhere. The
            # head stays in up_next too: a browser playing on this device
            # plays the list from its head, and the page leaves the deck's
            # episode out of the Up Next it draws.
            if data["up_next"]:
                head = data["up_next"][0]
                data["now_playing"] = {**head, "position": head["resume"] or 0}
        try:
            player = self.get_player()
        except Exception:
            player = None
        if player is None:
            return data
        try:
            # members rides this poll rather than a scan: zone-group state is
            # already cached for 5s behind the coordinator lookup every
            # transport call makes, so reading it here costs nothing and the
            # checkboxes track changes made from the Sonos app too.
            data["speaker"] = {"name": player.name, "ip": player.ip,
                               "members": player.group_members()}
            data["transport"] = player.transport_state()
            data["volume"] = player.get_volume()
            queue, matches, cur_idx, cur = self._match_queue(player)
            episode = matches[cur_idx] if cur_idx < len(matches) else None
            # cur is None while Sonos is mid-transition — right after a skip
            # or play-now, which is exactly when the dashboard polls. The
            # needle still sits on a real episode there, so name it rather
            # than blanking the deck. Only while on air: off air the speaker's
            # needle is a leftover, and the deck is the saved list's head.
            if data["dj_state"] == "playing" and episode is not None:
                # entry() seeds duration from the feed's itunes:duration; the
                # live Sonos length overrides it only when Sonos actually has
                # one. Some streams (Buzzsprout redirects, chunked CDNs) report
                # duration 0, and dropping the DB fallback there pins the
                # progress bar at 0% and disables tap-to-seek.
                now_playing = {**entry(episode),
                               "position": cur.position if cur is not None else 0}
                if cur is not None and cur.duration:
                    now_playing["duration"] = cur.duration
                data["now_playing"] = now_playing
            if sleep_mode == "episode":
                data["sleep"]["remaining"] = self._episode_remaining(
                    matches, cur_idx, cur)
            # On air the speaker is the truth; off air it still holds the last
            # session's tracks, which would otherwise overwrite the saved list
            # set above with a stale window missing its head.
            if data["dj_state"] == "playing" and book is None:
                data["up_next"] = [entry(ep) for ep in matches[cur_idx + 1:]
                                   if ep is not None]
        except Exception:
            logger.exception("status: player unreachable")
            self._invalidate_player()
        return data

    def _fire_wake(self, now: datetime | None = None) -> bool:
        """Attempt the wake fire. Returns True if the schedule should be marked
        fired for today (success, skipped for a recent Device listen, or a
        terminal error that a retry wouldn't fix), False if the failure is
        transient and a later tick within the grace window should retry."""
        if self._recent_device_listen(now or datetime.now(timezone.utc)):
            logger.info("wake: skipping — a Device reported a listen in the last 5 minutes")
            return True
        player = self.get_player()
        if player is not None:
            # Bank where the listener is FIRST, off an untouched speaker.
            # A rebuild re-queues that episode directly behind the news and
            # tick() seeks it back to here, so an alarm that does rebuild
            # costs them nothing but the wait — but only if we actually read
            # a current track. Grouping is precisely what stops us reading
            # one: partymode moves coordination and leaves Sonos
            # mid-transition, and _save_resume banks nothing when it can't
            # see a current track. So this goes before the regroup, not after.
            # Off air it banks nothing unless the speaker is playing anyway:
            # stop_off_air() already did, and a browser or phone may have
            # moved the place on since.
            interrupted = self._save_resume(player)
            # That same read answers the question the whole fire turns on: is
            # the station already on? An episode came back only if the track
            # the speaker is on is one of ours, which is what rules out a
            # hijack — Spotify playing over our queue is a takeover the alarm
            # still has to win, and dj_state alone outlives one by a tick.
            on_air = (interrupted is not None
                      and self.db.kv_get("dj_state") == "playing"
                      and self._transport_live(player))
            logger.info("wake: %s episode %s",
                        "already on air on" if on_air else "interrupting",
                        interrupted)
            # Gather the house into one group either way — the other rooms
            # have to join whether or not we go on to rebuild. Ahead of any
            # queue work, because the queue lives on the group coordinator and
            # grouping is what decides which speaker that is. Build first and
            # the queue is stranded on whoever was coordinating beforehand.
            error = self.group_all()
            if error:
                # a speaker that's off or unreachable is a reason to wake the
                # rooms that can be reached, never a reason to stay silent
                logger.warning("wake: %s — waking the selected speaker alone", error)
            if on_air:
                # Already listening means the alarm's job — turn the radio on —
                # is done. Rebuilding from here buys nothing and costs the
                # listener their place: the queue is torn down and re-staged
                # around them, and the track they are part-way through goes
                # back to its top until the next tick seeks it home.
                # Re-read the transport rather than the current track: a
                # regroup can hand coordination to a speaker holding another
                # queue and stop the music, which is the one case that still
                # has to rebuild, while a speaker merely mid-transition reports
                # no track and must not be mistaken for silence.
                if self._transport_live(player):
                    # The morning's news still leads as soon as this episode
                    # ends — tick()'s standing insertion rule puts it next.
                    logger.info("wake: leaving playback where it is")
                    return True
                logger.warning("wake: the regroup stopped playback — rebuilding")
                book = self._book_on_air()
                if book is not None and book["id"] == interrupted:
                    self._play_book(player, book)
                    return True
        # Nothing playing: a full restart, from silence or from a paused
        # episode (or a paused or held Book, which start() releases first). The queue is rebuilt around the news rather than having it
        # inserted, because insertion can only slot news in *behind* the
        # current track — second, not first — and an alarm that turns the
        # radio on has no reason to lead with anything else.
        error = self.start()  # news first, then the interrupted episode, then rotation
        if error == self._NO_SPEAKER:
            logger.warning("wake start failed (no speaker yet): %s", error)
            return False  # transient — retry on a later tick within the grace window
        if error:
            logger.warning("wake start failed: %s", error)
        return True
