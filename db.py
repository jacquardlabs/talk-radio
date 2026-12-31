"""SQLite persistence. Every episode status transition lives here —
no raw status UPDATEs anywhere else in the codebase."""
from __future__ import annotations

import itertools
import json
import logging
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Iterator, NamedTuple
from urllib.parse import urlsplit, urlunsplit

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS categories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    rotation_enabled INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS feeds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    url TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL DEFAULT '',
    image_url TEXT,
    is_news INTEGER NOT NULL DEFAULT 0,
    -- 'station' or 'series'. A Series is never news: set_feed_kind and
    -- set_feed_news each clear the other.
    kind TEXT NOT NULL DEFAULT 'station',
    enabled INTEGER NOT NULL DEFAULT 1,
    added_at TEXT NOT NULL,
    category_id INTEGER REFERENCES categories(id) ON DELETE SET NULL,
    -- Title prefixes, one per line, that send a new episode straight to the
    -- back catalog: a feed's reruns and spin-offs stay reachable but don't
    -- join rotation. NULL skips nothing.
    skip_titles TEXT,
    -- The show's own blurb, plain text, same NULL convention as episodes.
    -- Kept ahead of the validators so no column here is both last and
    -- comment-preceded: SQLite's DROP COLUMN rewrites this DDL, and a
    -- trailing comment would swallow the closing paren.
    description TEXT,
    -- What the server last said this feed's body was, so the next refresh
    -- can ask for it only if it changed. Opaque strings: they are echoed
    -- back verbatim as If-None-Match / If-Modified-Since and never parsed.
    etag TEXT,
    last_modified TEXT
);
CREATE TABLE IF NOT EXISTS episodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    feed_id INTEGER NOT NULL REFERENCES feeds(id) ON DELETE CASCADE,
    guid TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    audio_url TEXT NOT NULL,
    published_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'new'
        CHECK (status IN ('new','queued','played','skipped','archived')),
    play_uri TEXT,
    resume_seconds INTEGER,
    local_path TEXT,
    played_at TEXT,
    duration_seconds INTEGER,
    -- The furthest position Sonos was ever seen to reach in this episode.
    -- Evidence that audio actually happened: an episode the speaker refused
    -- to play (dead link, URI too long for it to store) is retired with this
    -- still NULL, and must not be recorded as heard.
    observed_seconds INTEGER,
    -- Playback failures are counted rather than given a status of their own:
    -- a failure means "not heard yet", so the episode goes back to 'new' and
    -- gets another chance on a later rotation. The count is what stops a
    -- permanently dead link from cycling forever.
    failure_count INTEGER NOT NULL DEFAULT 0,
    last_failed_at TEXT,
    -- Survives "Refresh all". Set on anything queued by hand, clear on
    -- anything the rotation picked, and togglable either way from the row.
    pinned INTEGER NOT NULL DEFAULT 0,
    -- Show notes, reduced to plain text at ingest (feeds.html_to_text). NULL
    -- means "never seen one" and is what makes the backfill in
    -- insert_episodes idempotent; an empty description must never be stored
    -- as '' or that row becomes permanently ineligible for backfill.
    description TEXT,
    -- audio_url with query string/fragment stripped and scheme+host
    -- lowercased. The gpodder sync API keys an episode by its raw enclosure
    -- URL, which carries per-fetch tracking params that raw-string matching
    -- would miss — computed once at ingest (media_key_of) rather than
    -- normalized at every lookup.
    media_key TEXT,
    -- When resume_seconds was last written. Doubles as the gpodder sync
    -- API's `since`/`timestamp` for an in-progress action: without it, a
    -- position banked here reads as newer than a phone's more recent one on
    -- every sync, and the phone's own place snaps backward.
    resume_at TEXT,
    -- What the listener decided about this episode, beside status because a
    -- dismissed episode reads 'played' and an auto-cut one reads 'archived':
    -- status alone can't tell a decision from a listen or a default. NULL is
    -- undecided. A finished listen clears it (mark_played). 'pruned' is a
    -- Never play from the back catalog: housekeeping, not a verdict on the show.
    review TEXT,
    -- When the listener's decision took this episode out of rotation (Never
    -- play, or sent to the back catalog). The gpodder sync API's `since` and
    -- `timestamp` for it: played_at is the publish date on a Never play (see
    -- Database.review_episodes) and NULL on an archive, so neither would
    -- ever reach a phone that synced after the episode came out, and an old
    -- timestamp would lose to the phone's own newer action anyway. NULL for
    -- anything a listener didn't decide, so a cut or a prune never reaches
    -- the phone. Cleared by a listen and by every listener action that puts
    -- the episode back in rotation.
    decided_at TEXT,
    -- Chapters as the feed gives them: a JSON list of [start seconds, title]
    -- pairs, titles reduced to plain text at ingest. NULL means none seen,
    -- never '[]', for the same backfill reason as description.
    chapters_json TEXT,
    -- The episode's own artwork, where the feed gives one per item.
    image_url TEXT,
    UNIQUE (feed_id, guid)
);
CREATE INDEX IF NOT EXISTS idx_episodes_feed_status ON episodes (feed_id, status);
CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    time TEXT NOT NULL,
    days TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    last_fired_date TEXT
);
-- One row per thing a person did: a POST, an intent GET (a search, a
-- station's episode list, a page view), or a client-only beacon. Kept to
-- measure how often each job happens, not to replay anything. `action` is a
-- route key ("POST /player/pause") or "UI <event>"; `page` is the page it
-- was done from; `ok` is whether it succeeded.
CREATE TABLE IF NOT EXISTS usage_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    action TEXT NOT NULL,
    page TEXT,
    ok INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_usage_events_at ON usage_events (at);
"""

# What each review list shows. Keys are the API's view names and SQL aliases.
# 'queued' is unplayed too: a row on the speaker is still triaged, and leaving
# rotation takes it off the speaker (DJ.review_episodes).
# News is never waiting on a decision: it plays first until dropped, so keeping
# a stale headline would put it on air, and skipping it says nothing about a
# show. Nor is a turned-off show: there's nothing left to decide about it.
# Nor a Series: its Books play only when asked for.
_NOT_SERIES = "f.kind<>'series'"
_DECIDABLE = f"f.is_news=0 AND f.enabled=1 AND {_NOT_SERIES}"
REVIEW_VIEWS = {
    # Everything the DJ can still pick: a show's category can take it off air.
    "rotation": f"({_DECIDABLE} AND e.status IN ('new','queued') AND NOT EXISTS (SELECT 1"
                " FROM categories cat WHERE cat.id=f.category_id AND cat.rotation_enabled=0))",
    "recent": f"({_DECIDABLE} AND e.status IN ('new','queued') AND e.review IS NULL)",
    "back_catalog": "e.status='archived'",
    "never": "(e.status='played' AND e.review IN ('never','pruned'))",
}
# Which rows a decision may move. A heard episode moves only if it was a Never
# play: taking back a decision must not erase a real listen.
_TAKEN_BACK = "(status='played' AND review IN ('never','pruned'))"
REVIEW_ELIGIBLE = {
    "keep": f"(status IN ('new','queued','archived') OR {_TAKEN_BACK})",
    "back_catalog": f"(status='new' OR {_TAKEN_BACK})",
    "never": "status IN ('new','archived')",
}
# utcnow_iso() in SQL, for the statements below that can't take a parameter.
_SQL_NOW = "strftime('%Y-%m-%dT%H:%M:%SZ','now')"
REVIEW_WRITES = {
    # Keeping one already on the speaker leaves it there.
    "keep": "status=CASE status WHEN 'queued' THEN 'queued' ELSE 'new' END,"
            " played_at=NULL, review='keep', decided_at=NULL",
    # A pruned episode going back was never a decision to leave rotation.
    "back_catalog": "status='archived', played_at=NULL,"
                    " review=CASE review WHEN 'pruned' THEN NULL ELSE 'back_catalog' END,"
                    f" decided_at=CASE review WHEN 'pruned' THEN NULL ELSE {_SQL_NOW} END",
    # mark_played and clear_failures' fields, in the one statement a batch needs.
    # Only one leaving rotation is dated: a pruned one was never on the phone.
    # A Book's Place survives Mark heard.
    "never": "status='played', played_at=published_at,"
             " resume_seconds=CASE WHEN feed_id IN (SELECT id FROM feeds WHERE kind='series')"
             " THEN resume_seconds ELSE NULL END,"
             " resume_at=CASE WHEN feed_id IN (SELECT id FROM feeds WHERE kind='series')"
             " THEN resume_at ELSE NULL END,"
             " play_uri=NULL, local_path=NULL, observed_seconds=NULL,"
             " failure_count=0, pinned=0,"
             " review=CASE status WHEN 'archived' THEN 'pruned' ELSE 'never' END,"
             f" decided_at=CASE status WHEN 'archived' THEN NULL ELSE {_SQL_NOW} END",
}


# What bulk_feeds can do to a selection of stations.
FEED_BULK_ACTIONS = ("on", "off", "category", "delete")

# A station sheet's tabs. Missed is unheard: it failed to play, not a listen.
FEED_SHELVES = {
    "unheard": "status IN ('new','queued','skipped')",
    "heard": "status='played'",
    "archived": "status='archived'",
}


def skip_titles_of(feed: sqlite3.Row) -> list[str]:
    return (feed["skip_titles"] or "").split("\n") if feed["skip_titles"] else []


def title_is_skipped(title: str, prefixes: list[str]) -> bool:
    return title.casefold().startswith(tuple(p.casefold() for p in prefixes)) if prefixes else False


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def media_key_of(audio_url: str) -> str:
    """Normalize an enclosure URL for gpodder identity matching: strip the
    query string and fragment (per-fetch tracking params) and lowercase the
    scheme and host. Computed once at ingest — see episodes.media_key."""
    parts = urlsplit(audio_url)
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path, "", ""))


_URL_SCHEME = re.compile(r"^https?://", re.IGNORECASE)


def guid_identity(guid: str) -> str:
    """What makes two guids the same episode: a feed that moves to https
    rewrites every guid that is a URL, and those are the episodes it already
    offered."""
    return _URL_SCHEME.sub("", guid)


class EpisodeSeed(NamedTuple):
    """One episode as a feed describes it — everything ingest can know before
    the row exists. Status, playback state and failure counts are the DB's to
    set, so they are absent here by design."""
    guid: str
    title: str
    audio_url: str
    published_at: str
    duration_seconds: int | None = None
    description: str | None = None
    chapters_json: str | None = None
    image_url: str | None = None


class Database:
    """One short-lived connection per operation; WAL lets the web and DJ
    threads share the file safely."""

    def __init__(self, path: str) -> None:
        self.path = str(path)

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        # journal_mode is NOT set here: WAL is written into the database
        # header and outlives the connection, so init() sets it once and
        # every connection after that inherits it. foreign_keys is the
        # opposite — per-connection, off by default, so it is set every time.
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def init(self) -> None:
        with self._conn() as c:
            # First statement on the connection, before executescript opens a
            # transaction — journal_mode cannot be changed inside one.
            c.execute("PRAGMA journal_mode=WAL")
            c.executescript(SCHEMA)
            # migration for databases created before duration_seconds existed
            cols = {r["name"] for r in c.execute("PRAGMA table_info(episodes)")}
            if "duration_seconds" not in cols:
                c.execute("ALTER TABLE episodes ADD COLUMN duration_seconds INTEGER")
            # Playback evidence and the shortlist. All plain ADD COLUMNs on
            # purpose: SQLite cannot alter the status CHECK constraint without
            # rebuilding the table, so a failed playback is recorded beside the
            # status rather than as one more value inside it.
            for name, ddl in (
                ("observed_seconds", "observed_seconds INTEGER"),
                ("failure_count", "failure_count INTEGER NOT NULL DEFAULT 0"),
                ("last_failed_at", "last_failed_at TEXT"),
                ("review", "review TEXT"),
            ):
                if name not in cols:
                    c.execute(f"ALTER TABLE episodes ADD COLUMN {ddl}")
            # The shortlist star became the Up Next pin: same bit, and the
            # rows already carrying it are exactly the ones that should
            # survive a refresh, so it is renamed rather than re-collected.
            if "pinned" not in cols:
                if "starred" in cols:
                    c.execute("ALTER TABLE episodes RENAME COLUMN starred TO pinned")
                else:
                    c.execute("ALTER TABLE episodes ADD COLUMN pinned"
                              " INTEGER NOT NULL DEFAULT 0")
            # migration for databases created before categories existed
            feed_cols = {r["name"] for r in c.execute("PRAGMA table_info(feeds)")}
            if "category_id" not in feed_cols:
                c.execute(
                    "ALTER TABLE feeds ADD COLUMN category_id INTEGER"
                    " REFERENCES categories(id) ON DELETE SET NULL"
                )
            # Every show plays oldest-first now that rotation holds a curated
            # backlog rather than whole back catalogs; the per-show random
            # mode is gone.
            if "playback_mode" in feed_cols:
                c.execute("ALTER TABLE feeds DROP COLUMN playback_mode")
            # migration for databases created before conditional refresh.
            # NULL means "never asked" — the first refresh fetches in full
            # and fills them in.
            for name in ("etag", "last_modified"):
                if name not in feed_cols:
                    c.execute(f"ALTER TABLE feeds ADD COLUMN {name} TEXT")
            if "skip_titles" not in feed_cols:
                c.execute("ALTER TABLE feeds ADD COLUMN skip_titles TEXT")
            # Descriptions. Adding the column is not enough to populate it:
            # conditional refresh means an unchanged feed answers 304 and its
            # body is never parsed, so a library that has all its episodes
            # already would never see a description at all. Clearing the
            # validators forces exactly one full re-fetch, after which
            # conditional behaviour resumes on its own.
            #
            # This runs only on the transition, inside the column guard —
            # clearing them on every init would re-download every feed on
            # every restart.
            if "description" not in feed_cols:
                c.execute("ALTER TABLE feeds ADD COLUMN description TEXT")
                c.execute("UPDATE feeds SET etag=NULL, last_modified=NULL")
            if "description" not in cols:
                c.execute("ALTER TABLE episodes ADD COLUMN description TEXT")
            # gpodder sync. resume_at needs no backfill — a NULL resume_seconds
            # pairs correctly with a NULL resume_at, and set_resume() keeps the
            # two in lockstep from here.
            if "media_key" not in cols:
                c.execute("ALTER TABLE episodes ADD COLUMN media_key TEXT")
            if "resume_at" not in cols:
                c.execute("ALTER TABLE episodes ADD COLUMN resume_at TEXT")
            # No backfill: a decision made before this column existed has no
            # time to give it, and dating them all now would send every one
            # to the phone in a single sync.
            if "decided_at" not in cols:
                c.execute("ALTER TABLE episodes ADD COLUMN decided_at TEXT")
            # Series. Chapters and the per-episode image come only from a
            # parsed feed body, so the validators are cleared once here, as
            # they were for descriptions.
            if "kind" not in feed_cols:
                c.execute("ALTER TABLE feeds ADD COLUMN kind"
                          " TEXT NOT NULL DEFAULT 'station'")
            if "chapters_json" not in cols:
                c.execute("ALTER TABLE episodes ADD COLUMN chapters_json TEXT")
                c.execute("UPDATE feeds SET etag=NULL, last_modified=NULL")
            if "image_url" not in cols:
                c.execute("ALTER TABLE episodes ADD COLUMN image_url TEXT")
            c.execute(
                "CREATE INDEX IF NOT EXISTS idx_episodes_media_key"
                " ON episodes (media_key)"
            )
            c.execute(
                "CREATE INDEX IF NOT EXISTS idx_episodes_resume"
                " ON episodes (id) WHERE resume_seconds IS NOT NULL"
            )
            # Keyed on the NULLs, not on the column guard: DDL commits on its
            # own, so a backfill tied to "column just added" is lost for good
            # if anything between the two fails. insert_episodes() fills new
            # rows, so after the first pass this is an index probe that finds
            # nothing.
            pending = c.execute(
                "SELECT id, audio_url FROM episodes WHERE media_key IS NULL"
            ).fetchall()
            c.executemany(
                "UPDATE episodes SET media_key=? WHERE id=?",
                [(media_key_of(r["audio_url"]), r["id"]) for r in pending],
            )
            # News stopped expiring. What the old 24h prune left Missed is
            # dropped for good, once: a later Missed news row is a dead link
            # and keeps its label. played_at takes the publish date so the
            # batch doesn't bury Recently played.
            if c.execute("SELECT 1 FROM kv WHERE key='stale_news_dropped'").fetchone() is None:
                c.execute(
                    "UPDATE episodes SET status='played', played_at=published_at"
                    " WHERE status='skipped'"
                    " AND feed_id IN (SELECT id FROM feeds WHERE is_news=1)")
                c.execute("INSERT INTO kv (key, value) VALUES ('stale_news_dropped', '1')")

    # ── feeds ─────────────────────────────────────────────────────────
    def add_feed(self, url: str, title: str, image_url: str | None, is_news: bool,
                 description: str | None = None) -> int:
        with self._conn() as c:
            cur = c.execute(
                "INSERT INTO feeds (url, title, image_url, is_news, added_at,"
                " description) VALUES (?,?,?,?,?,?)",
                (url, title, image_url, int(is_news), utcnow_iso(), description),
            )
            return int(cur.lastrowid)

    def backfill_feed_description(self, feed_id: int,
                                  description: str | None) -> None:
        """Fill a missing show blurb, never overwrite one. Same IS NULL guard
        as the episode backfill, and for the same reason: a show that rewrites
        its notes should not silently rewrite what is stored here, and every
        refresh re-offers the same text."""
        if description is None:
            return
        with self._conn() as c:
            c.execute(
                "UPDATE feeds SET description=? WHERE id=? AND description IS NULL",
                (description, feed_id),
            )

    def get_feed(self, feed_id: int) -> sqlite3.Row | None:
        with self._conn() as c:
            return c.execute("SELECT * FROM feeds WHERE id=?", (feed_id,)).fetchone()

    def get_feed_by_url(self, url: str) -> sqlite3.Row | None:
        with self._conn() as c:
            return c.execute("SELECT * FROM feeds WHERE url=?", (url,)).fetchone()

    def list_feeds(self) -> list[sqlite3.Row]:
        with self._conn() as c:
            return c.execute("SELECT * FROM feeds ORDER BY title COLLATE NOCASE").fetchall()

    def delete_feed(self, feed_id: int) -> None:
        with self._conn() as c:
            c.execute("DELETE FROM feeds WHERE id=?", (feed_id,))

    def bulk_feeds(self, feed_ids: list[int], action: str,
                   category_id: int | None = None) -> int:
        """One action (FEED_BULK_ACTIONS) over many stations, in one
        transaction: a commit per station is about 7 ms on the deployed host,
        and a listener filing fifty at once shouldn't wait on fifty. Returns
        how many stations it reached."""
        statement, params = {
            "on": ("UPDATE feeds SET enabled=1", []),
            "off": ("UPDATE feeds SET enabled=0", []),
            "category": ("UPDATE feeds SET category_id=?", [category_id]),
            "delete": ("DELETE FROM feeds", []),
        }[action]
        with self._conn() as c:
            return sum(
                c.execute(f"{statement} WHERE id IN ({','.join('?' * len(chunk))})",
                          [*params, *chunk]).rowcount
                for chunk in itertools.batched(feed_ids, 500))

    def toggle_feed(self, feed_id: int) -> None:
        with self._conn() as c:
            c.execute("UPDATE feeds SET enabled = 1 - enabled WHERE id=?", (feed_id,))

    def set_feed_news(self, feed_id: int, is_news: bool) -> None:
        """A news station is never a Series: turning news on clears the kind."""
        with self._conn() as c:
            c.execute(
                "UPDATE feeds SET is_news=?1,"
                " kind=CASE WHEN ?1 THEN 'station' ELSE kind END WHERE id=?2",
                (int(is_news), feed_id))

    def set_feed_kind(self, feed_id: int, kind: str) -> None:
        """A Series is never news: making a station one clears is_news."""
        with self._conn() as c:
            c.execute(
                "UPDATE feeds SET kind=?1,"
                " is_news=CASE WHEN ?1='series' THEN 0 ELSE is_news END WHERE id=?2",
                (kind, feed_id))

    def counts_by_feed(self) -> dict[int, dict[str, int]]:
        with self._conn() as c:
            rows = c.execute(
                "SELECT feed_id, status, COUNT(*) AS n FROM episodes GROUP BY feed_id, status"
            ).fetchall()
        out: dict[int, dict[str, int]] = {}
        for r in rows:
            out.setdefault(r["feed_id"], {})[r["status"]] = r["n"]
        return out

    # ── categories ────────────────────────────────────────────────────
    def add_category(self, name: str) -> int:
        with self._conn() as c:
            cur = c.execute("INSERT INTO categories (name) VALUES (?)", (name,))
            return int(cur.lastrowid)

    def get_category(self, category_id: int) -> sqlite3.Row | None:
        with self._conn() as c:
            return c.execute("SELECT * FROM categories WHERE id=?", (category_id,)).fetchone()

    def list_categories(self) -> list[sqlite3.Row]:
        with self._conn() as c:
            return c.execute(
                "SELECT cat.*, COUNT(f.id) AS station_count FROM categories cat"
                " LEFT JOIN feeds f ON f.category_id = cat.id"
                " GROUP BY cat.id ORDER BY cat.name COLLATE NOCASE"
            ).fetchall()

    def rename_category(self, category_id: int, name: str) -> None:
        with self._conn() as c:
            c.execute("UPDATE categories SET name=? WHERE id=?", (name, category_id))

    def toggle_category_rotation(self, category_id: int) -> None:
        with self._conn() as c:
            c.execute(
                "UPDATE categories SET rotation_enabled = 1 - rotation_enabled WHERE id=?",
                (category_id,),
            )

    def delete_category(self, category_id: int) -> None:
        with self._conn() as c:
            c.execute("DELETE FROM categories WHERE id=?", (category_id,))

    def set_feed_category(self, feed_id: int, category_id: int | None) -> None:
        with self._conn() as c:
            c.execute("UPDATE feeds SET category_id=? WHERE id=?", (category_id, feed_id))

    def set_feed_skip_titles(self, feed_id: int, titles: list[str]) -> int:
        """Replace a show's skipped title prefixes, and apply them to what's
        waiting in rotation. Returns how many moved. An episode the listener
        decided on keeps that decision, and one in Up Next stays there."""
        prefixes = list(dict.fromkeys(t.strip() for t in titles if t.strip()))
        with self._conn() as c:
            c.execute("UPDATE feeds SET skip_titles=? WHERE id=?",
                      ("\n".join(prefixes) or None, feed_id))
            ids = [r["id"] for r in c.execute(
                "SELECT id, title FROM episodes"
                " WHERE feed_id=? AND status='new' AND review IS NULL", (feed_id,))
                   if title_is_skipped(r["title"], prefixes)]
            # In rotation until now, so in the phone's feed: dated, so it
            # leaves the phone's queue (episodes.decided_at).
            c.executemany(f"UPDATE episodes SET status='archived', decided_at={_SQL_NOW}"
                          " WHERE id=?", [(i,) for i in ids])
        return len(ids)

    def set_feed_validators(self, feed_id: int, etag: str | None,
                            last_modified: str | None) -> None:
        """Remember what the server said this feed's body was, so the next
        refresh can ask for it conditionally. Both may be None — a server
        that offers neither is simply one we always fetch in full."""
        with self._conn() as c:
            c.execute("UPDATE feeds SET etag=?, last_modified=? WHERE id=?",
                      (etag, last_modified, feed_id))

    # ── episodes ──────────────────────────────────────────────────────
    def insert_episodes(self, feed_id: int, episodes: list[EpisodeSeed]) -> int:
        """Everything a feed offers, in one transaction. Returns how many
        were new.

        One connection for the batch rather than one per episode. A refresh
        re-offers every episode the feed has ever published — 23.5k rows
        across the library — and each connection is opened, PRAGMA'd,
        committed and closed: 20.6s for a single 2851-episode feed on the
        deployed host, 0.04s batched.

        Rows that already exist are left alone apart from duration,
        description, chapter and image backfills, which ride the same
        transaction. Episodes ingested before any of them was parsed have
        none, and the feed is the only place one can come from.

        Every backfill is guarded on IS NULL, so they fill gaps and never
        overwrite: a show that later rewrites its notes does not silently
        rewrite history here, and a second full refresh is a no-op.

        A skipped title is decided here, on arrival, and only then: an existing
        row is ignored, so one released by hand is never sent back.

        An episode already here under its guid's http form, or https, is not
        inserted again (guid_identity): it would arrive undecided and in
        rotation."""
        if not episodes:
            return 0
        with self._conn() as c:
            feed = c.execute("SELECT skip_titles FROM feeds WHERE id=?", (feed_id,)).fetchone()
            prefixes = skip_titles_of(feed) if feed else []
            known = {guid_identity(r["guid"]) for r in c.execute(
                "SELECT guid FROM episodes WHERE feed_id=?", (feed_id,))}
            before = c.total_changes
            c.executemany(
                "INSERT OR IGNORE INTO episodes"
                " (feed_id, guid, title, audio_url, published_at,"
                "  duration_seconds, description, chapters_json, image_url,"
                "  media_key, status)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                [(feed_id, e.guid, e.title, e.audio_url, e.published_at,
                  e.duration_seconds, e.description, e.chapters_json,
                  e.image_url, media_key_of(e.audio_url),
                  "archived" if title_is_skipped(e.title, prefixes) else "new")
                 for e in episodes if guid_identity(e.guid) not in known],
            )
            inserted = c.total_changes - before
            c.executemany(
                "UPDATE episodes SET duration_seconds=?"
                " WHERE feed_id=? AND guid=? AND duration_seconds IS NULL",
                [(e.duration_seconds, feed_id, e.guid) for e in episodes
                 if e.duration_seconds is not None],
            )
            c.executemany(
                "UPDATE episodes SET description=?"
                " WHERE feed_id=? AND guid=? AND description IS NULL",
                [(e.description, feed_id, e.guid) for e in episodes
                 if e.description is not None],
            )
            c.executemany(
                "UPDATE episodes SET chapters_json=?"
                " WHERE feed_id=? AND guid=? AND chapters_json IS NULL",
                [(e.chapters_json, feed_id, e.guid) for e in episodes
                 if e.chapters_json is not None],
            )
            c.executemany(
                "UPDATE episodes SET image_url=?"
                " WHERE feed_id=? AND guid=? AND image_url IS NULL",
                [(e.image_url, feed_id, e.guid) for e in episodes
                 if e.image_url is not None],
            )
            return inserted

    def insert_episode(self, feed_id: int, guid: str, title: str, audio_url: str,
                       published_at: str, duration_seconds: int | None = None) -> bool:
        """One episode. True if it was new."""
        return self.insert_episodes(feed_id, [EpisodeSeed(
            guid, title, audio_url, published_at, duration_seconds)]) == 1

    def get_episode(self, episode_id: int) -> sqlite3.Row | None:
        with self._conn() as c:
            return c.execute("SELECT * FROM episodes WHERE id=?", (episode_id,)).fetchone()

    def episodes_for_feed(self, feed_id: int) -> list[sqlite3.Row]:
        with self._conn() as c:
            return c.execute(
                "SELECT * FROM episodes WHERE feed_id=? ORDER BY published_at DESC, id DESC",
                (feed_id,),
            ).fetchall()

    def books_for_series(self, feed_id: int) -> list[sqlite3.Row]:
        """Every Book of a Series, first to last."""
        with self._conn() as c:
            return c.execute(
                "SELECT * FROM episodes WHERE feed_id=? ORDER BY published_at ASC, id ASC",
                (feed_id,),
            ).fetchall()

    def episodes_with_place(self) -> list[sqlite3.Row]:
        """Every Episode with a banked Place, whatever its status, newest
        Place first. Backed by the partial index idx_episodes_resume."""
        with self._conn() as c:
            return c.execute(
                "SELECT e.*, f.title AS feed_title, f.kind AS feed_kind,"
                " f.is_news AS feed_is_news FROM episodes e"
                " JOIN feeds f ON f.id=e.feed_id"
                " WHERE e.resume_seconds IS NOT NULL"
                " ORDER BY e.resume_at DESC, e.id DESC"
            ).fetchall()

    def rotation_episodes_for_feed(self, feed_id: int) -> list[sqlite3.Row]:
        """What the station would play: in rotation or already staged. The
        back catalog (archived), the heard, and the given-up are not."""
        with self._conn() as c:
            return c.execute(
                "SELECT * FROM episodes WHERE feed_id=? AND status IN ('new','queued')"
                " ORDER BY published_at DESC, id DESC",
                (feed_id,),
            ).fetchall()

    def episodes_with_status(self, status: str) -> list[sqlite3.Row]:
        with self._conn() as c:
            return c.execute(
                "SELECT * FROM episodes WHERE status=? ORDER BY published_at ASC, id ASC",
                (status,),
            ).fetchall()

    # ── gpodder sync ─────────────────────────────────────────────────
    def find_episode_by_media_key(self, media_key: str,
                                  feed_id: int | None = None) -> sqlite3.Row | None:
        """feed_id, when known, scopes the match: media_key has no UNIQUE
        constraint (two different shows could in principle share an
        enclosure host+path), unlike (feed_id, guid)."""
        with self._conn() as c:
            if feed_id is not None:
                return c.execute(
                    "SELECT * FROM episodes WHERE feed_id=? AND media_key=? LIMIT 1",
                    (feed_id, media_key),
                ).fetchone()
            return c.execute(
                "SELECT * FROM episodes WHERE media_key=? LIMIT 1", (media_key,)
            ).fetchone()

    def find_episode_by_guid(self, feed_id: int, guid: str) -> sqlite3.Row | None:
        """guid is only unique per (feed_id, guid) — UNIQUE(feed_id, guid) —
        never globally, so this always needs the feed."""
        with self._conn() as c:
            return c.execute(
                "SELECT * FROM episodes WHERE feed_id=? AND guid=?", (feed_id, guid)
            ).fetchone()

    def episodes_played_since(self, since_iso: str, limit: int = 5000) -> list[sqlite3.Row]:
        """Rows to report to a phone as finished: the heard, and the ones the
        listener took out of rotation (decided_at), each as of `reported_at`.
        An archive goes as played too — gpodder has no other way to take an
        episode off a phone's queue — so a later "Add to rotation" brings it
        back here but cannot un-play it there. A Series is not offered to a
        phone at all, so its Books are left out.
        `>=`, not `>`: since is second-granularity, and an episode played in
        the same second as a prior sync must not be lost.

        At most `limit` rows, in whole seconds: one bulk decision on the
        Review page dates every row it moves the same second, so a cut inside
        that second could only be resumed from it, and would send the same
        rows forever. The rest of the last second goes too, however many."""
        reported = "COALESCE(e.decided_at, e.played_at)"
        query = (f"SELECT e.*, f.url AS feed_url, {reported} AS reported_at"
                 " FROM episodes e JOIN feeds f ON f.id=e.feed_id"
                 f" WHERE f.kind<>'series' AND ((e.status='played' AND {reported}>=?)"
                 " OR (e.status='archived' AND e.decided_at>=?))")
        with self._conn() as c:
            rows = c.execute(query + " ORDER BY reported_at ASC, e.id ASC LIMIT ?",
                             (since_iso, since_iso, limit)).fetchall()
            if len(rows) < limit:
                return rows
            last = rows[-1]
            return rows + c.execute(
                query + f" AND {reported}=? AND e.id>? ORDER BY e.id ASC",
                (since_iso, since_iso, last["reported_at"], last["id"])).fetchall()

    def episodes_with_resume_since(self, since_iso: str) -> list[sqlite3.Row]:
        """Rows to report to a phone as in progress. A place on a heard or
        back-catalog episode is not: sent, it would put the episode back in
        the phone's queue. Books are left out with their Series."""
        with self._conn() as c:
            return c.execute(
                "SELECT e.*, f.url AS feed_url FROM episodes e"
                " JOIN feeds f ON f.id=e.feed_id"
                " WHERE e.resume_seconds IS NOT NULL AND e.resume_at>=?"
                " AND e.status NOT IN ('played','archived') AND f.kind<>'series'"
                " ORDER BY e.resume_at ASC",
                (since_iso,),
            ).fetchall()

    @staticmethod
    def _cooling(retry_after_iso: str | None, prefix: str = "") -> tuple[str, tuple]:
        """SQL excluding episodes that failed to play too recently to be worth
        retrying. An episode put back to 'new' the instant it fails is the
        oldest unplayed row on its feed, so its station would re-pick
        it on the very next top-up and burn its whole retry budget inside a
        minute — which turns a CDN hiccup into a permanent retirement."""
        if retry_after_iso is None:
            return "", ()
        col = f"{prefix}last_failed_at"
        return f" AND ({col} IS NULL OR {col} <= ?)", (retry_after_iso,)

    def oldest_new_for_feed(self, feed_id: int,
                            retry_after_iso: str | None = None) -> sqlite3.Row | None:
        cool, params = self._cooling(retry_after_iso)
        with self._conn() as c:
            return c.execute(
                "SELECT * FROM episodes WHERE feed_id=? AND status='new'"
                f"{cool} ORDER BY published_at ASC, id ASC LIMIT 1",
                (feed_id, *params),
            ).fetchone()

    def rotation_feeds_with_new(self,
                                retry_after_iso: str | None = None) -> list[sqlite3.Row]:
        cool, params = self._cooling(retry_after_iso, "e.")
        with self._conn() as c:
            return c.execute(
                "SELECT f.* FROM feeds f LEFT JOIN categories cat ON cat.id=f.category_id"
                " WHERE f.enabled=1 AND f.is_news=0 AND f.kind<>'series'"
                " AND (f.category_id IS NULL OR cat.rotation_enabled=1) AND EXISTS"
                " (SELECT 1 FROM episodes e WHERE e.feed_id=f.id AND e.status='new'"
                f"{cool}) ORDER BY f.id",
                params,
            ).fetchall()

    def fresh_news(self) -> list[sqlite3.Row]:
        """Unplayed news, however old: it waits at the top of Up Next until
        the listener plays it, drops it, or moves it down."""
        with self._conn() as c:
            return c.execute(
                "SELECT e.* FROM episodes e JOIN feeds f ON f.id=e.feed_id"
                " WHERE f.is_news=1 AND f.enabled=1 AND e.status='new'"
                " ORDER BY e.published_at ASC, e.id ASC",
            ).fetchall()

    def recently_played(self, limit: int = 10) -> list[sqlite3.Row]:
        with self._conn() as c:
            return c.execute(
                "SELECT e.*, f.title AS feed_title FROM episodes e"
                " JOIN feeds f ON f.id=e.feed_id WHERE e.status='played'"
                " AND e.review IS NULL"   # a dismissal isn't a listen
                " ORDER BY e.played_at DESC, e.id DESC LIMIT ?",
                (limit,),
            ).fetchall()

    # ── status transitions ────────────────────────────────────────────
    def mark_queued(self, episode_id: int, play_uri: str, local_path: str | None = None) -> None:
        """Staging clears observed_seconds, so every attempt is judged on the
        audio it produces rather than on some earlier one's.

        It has to happen here because this is the only way an episode enters
        the queue. The revert paths — revert_all_queued() at the top of every
        start() and in stop_off_air() — deliberately leave the column alone,
        so without this an episode listened to for five minutes yesterday
        would carry that evidence into today's staging and be booked as heard
        even if the CDN refused it."""
        with self._conn() as c:
            c.execute(
                "UPDATE episodes SET status='queued', play_uri=?, local_path=?,"
                " observed_seconds=NULL WHERE id=?",
                (play_uri, local_path, episode_id),
            )

    def mark_played(self, episode_id: int, played_at: str,
                    never: bool = False, keep_place: bool = False) -> str | None:
        with self._conn() as c:
            row = c.execute(
                "SELECT local_path FROM episodes WHERE id=?", (episode_id,)
            ).fetchone()
            place = "" if keep_place else ", resume_seconds=NULL, resume_at=NULL"
            c.execute(
                f"UPDATE episodes SET status='played', played_at=?{place},"
                " play_uri=NULL, local_path=NULL,"
                " observed_seconds=NULL, review=?, decided_at=NULL WHERE id=?",
                (played_at, "never" if never else None, episode_id),
            )
            return row["local_path"] if row else None

    def record_observed(self, episode_id: int, seconds: int) -> None:
        """Bank the furthest point Sonos has been seen to reach. Monotonic —
        the speaker reports 0 for a moment while it transitions, and a track
        that has demonstrably played must not un-prove itself."""
        with self._conn() as c:
            c.execute(
                "UPDATE episodes SET observed_seconds=MAX(COALESCE(observed_seconds,0),?)"
                " WHERE id=?",
                (max(0, int(seconds)), episode_id),
            )

    def set_duration_if_unknown(self, episode_id: int, seconds: int) -> None:
        """Fill duration_seconds from the speaker's own read when the feed
        never supplied itunes:duration. Guarded on IS NULL, same convention
        as the other feed backfills — this never overwrites a value the feed
        did provide. Gpodder sync needs a valid `total` to report a position
        part-way through an episode; a show with no itunes:duration could
        otherwise never get one."""
        with self._conn() as c:
            c.execute(
                "UPDATE episodes SET duration_seconds=? WHERE id=?"
                " AND duration_seconds IS NULL",
                (seconds, episode_id),
            )

    def mark_failed(self, episode_id: int, failed_at: str, max_failures: int) -> bool:
        """Record that an episode was retired having produced no audio.

        Back to 'new' so a later rotation retries it — a CDN outage is not a
        reason to lose an episode out of the backlog for good. Returns True
        once the count reaches max_failures and the episode is given up on as
        'skipped', so a permanently dead link stops cycling. A Book takes no
        strike and keeps its Place."""
        with self._conn() as c:
            row = c.execute(
                "SELECT e.failure_count, f.kind FROM episodes e"
                " JOIN feeds f ON f.id=e.feed_id WHERE e.id=?", (episode_id,)
            ).fetchone()
            if row is None or row["kind"] == "series":
                return False
            count = int(row["failure_count"] or 0) + 1
            spent = count >= max_failures
            c.execute(
                "UPDATE episodes SET status=?, failure_count=?, last_failed_at=?,"
                " play_uri=NULL, local_path=NULL, resume_seconds=NULL,"
                " resume_at=NULL, observed_seconds=NULL WHERE id=?",
                ("skipped" if spent else "new", count, failed_at, episode_id),
            )
            return spent

    def clear_failures(self, episode_id: int) -> None:
        """A successful listen wipes the slate: the next failure on this
        episode starts a fresh count rather than inheriting an old CDN blip."""
        with self._conn() as c:
            c.execute("UPDATE episodes SET failure_count=0 WHERE id=?", (episode_id,))

    def recent_failures(self, limit: int = 5) -> list[sqlite3.Row]:
        with self._conn() as c:
            return c.execute(
                "SELECT e.*, f.title AS feed_title FROM episodes e"
                " JOIN feeds f ON f.id=e.feed_id WHERE e.last_failed_at IS NOT NULL"
                " ORDER BY e.last_failed_at DESC, e.id DESC LIMIT ?",
                (limit,),
            ).fetchall()

    def failure_counts_by_feed(self) -> dict[int, int]:
        """How many distinct episodes on each station have failed to play —
        one dead episode is bad luck, fifty is a broken station."""
        with self._conn() as c:
            rows = c.execute(
                "SELECT feed_id, COUNT(*) AS n FROM episodes"
                " WHERE failure_count > 0 GROUP BY feed_id"
            ).fetchall()
        return {r["feed_id"]: r["n"] for r in rows}

    # ── the durable Up Next ───────────────────────────────────────────
    # Order lives here rather than on the Sonos queue, which is only ever a
    # rolling window onto the next few: signed CDN URLs expire in hours, so a
    # queue staged deeper than that would rot before it played.
    _ORDER_KEY = "up_next_order"

    def set_pinned(self, episode_id: int, pinned: bool) -> None:
        with self._conn() as c:
            c.execute("UPDATE episodes SET pinned=? WHERE id=?",
                      (int(pinned), episode_id))

    def clear_pins(self, feed_id: int) -> None:
        """Unpin every episode of a station, in one write."""
        with self._conn() as c:
            c.execute("UPDATE episodes SET pinned=0 WHERE feed_id=? AND pinned=1",
                      (feed_id,))

    def set_up_next(self, episode_ids: list[int]) -> None:
        self.kv_set(self._ORDER_KEY, json.dumps([int(i) for i in episode_ids]))

    def up_next_order(self) -> list[int]:
        raw = self.kv_get(self._ORDER_KEY)
        if not raw:
            return []
        try:
            return [int(i) for i in json.loads(raw)]
        except (TypeError, ValueError):
            logger.warning("up_next order unreadable; starting from empty")
            return []

    def remove_from_up_next(self, episode_id: int) -> None:
        """Take an episode out of the saved order.

        Called explicitly by everything that deliberately removes one, because
        status cannot be read backwards: an episode dropped, deferred or
        failed all land on 'new', and so does one merely waiting its turn.
        Inferring it from status puts dropped episodes straight back."""
        order = self.up_next_order()
        if episode_id in order:
            self.set_up_next([i for i in order if i != episode_id])

    def episodes_by_ids(self, episode_ids: list[int]) -> list[sqlite3.Row]:
        """Rows for these ids, in the order asked for. Missing ids are
        dropped — a feed can be deleted out from under the queue."""
        if not episode_ids:
            return []
        placeholders = ",".join("?" * len(episode_ids))
        with self._conn() as c:
            found = {r["id"]: r for r in c.execute(
                f"SELECT * FROM episodes WHERE id IN ({placeholders})", episode_ids)}
        return [found[i] for i in episode_ids if i in found]

    def revert_queued_except(self, keep_ids: list[int]) -> int:
        """Put back any episode still flagged 'queued' that the saved order
        no longer lists. Without this a row orphaned by a lost or truncated
        order would sit 'queued' forever: never played, and never picked
        again, because the rotation only ever draws from 'new'."""
        with self._conn() as c:
            if keep_ids:
                placeholders = ",".join("?" * len(keep_ids))
                cur = c.execute(
                    "UPDATE episodes SET status='new', play_uri=NULL"
                    f" WHERE status='queued' AND id NOT IN ({placeholders})",
                    keep_ids)
            else:
                cur = c.execute(
                    "UPDATE episodes SET status='new', play_uri=NULL"
                    " WHERE status='queued'")
            return cur.rowcount

    def unpinned_in(self, episode_ids: list[int]) -> list[int]:
        """Which of these are not pinned — what "Refresh all" re-rolls."""
        if not episode_ids:
            return []
        placeholders = ",".join("?" * len(episode_ids))
        with self._conn() as c:
            rows = c.execute(
                f"SELECT id FROM episodes WHERE id IN ({placeholders}) AND pinned=0",
                episode_ids).fetchall()
        return [r["id"] for r in rows]

    def mark_skipped(self, episode_id: int) -> None:
        with self._conn() as c:
            c.execute(
                "UPDATE episodes SET status='skipped', play_uri=NULL, local_path=NULL WHERE id=?",
                (episode_id,),
            )

    def revert_to_new(self, episode_id: int) -> None:
        with self._conn() as c:
            c.execute(
                "UPDATE episodes SET status='new', play_uri=NULL WHERE id=?", (episode_id,)
            )

    def restore_status(self, episode_id: int, status: str) -> None:
        """Hand a queued episode back the status it had before it was staged,
        its place kept. One that has left 'queued' since keeps what it is."""
        with self._conn() as c:
            c.execute(
                "UPDATE episodes SET status=?, play_uri=NULL"
                " WHERE id=? AND status='queued'", (status, episode_id))

    def revert_all_queued(self) -> int:
        with self._conn() as c:
            cur = c.execute(
                "UPDATE episodes SET status='new', play_uri=NULL WHERE status='queued'"
            )
            return cur.rowcount

    def archive_episode(self, episode_id: int) -> None:
        with self._conn() as c:
            c.execute("UPDATE episodes SET status='archived' WHERE id=?", (episode_id,))

    def set_rotation_depth(self, feed_id: int, keep: int | None,
                           decided: bool = False) -> None:
        """Put a station's `keep` newest episodes in rotation and the older
        unplayed ones in the back catalog (None: every one in rotation).
        Only 'new' and 'archived' move; a queued, played, or skipped episode
        keeps its status but still counts toward the newest `keep`. One
        statement, so a capped 2,000-episode feed costs one commit.

        `decided` is a re-cut of a station the phone already has: episodes it
        takes out of rotation are dated (decided_at) so the phone drops them.
        The cut made when a station is added is not — those never reached the
        phone's rotation feed. Either way an episode put back clears it."""
        in_keep = ("id IN (SELECT id FROM episodes WHERE feed_id=?"
                   " ORDER BY published_at DESC, id DESC LIMIT ?)")
        decided_at = (f"CASE WHEN {in_keep} THEN NULL"
                      f" WHEN status='new' THEN {_SQL_NOW} ELSE decided_at END"
                      if decided else f"CASE WHEN {in_keep} THEN NULL ELSE decided_at END")
        limit = -1 if keep is None else keep
        with self._conn() as c:
            c.execute(
                f"UPDATE episodes SET decided_at = {decided_at},"
                f" status = CASE WHEN {in_keep} THEN 'new' ELSE 'archived' END"
                " WHERE feed_id=? AND status IN ('new','archived')",
                (feed_id, limit, feed_id, limit, feed_id),
            )

    def unarchive_feed(self, feed_id: int) -> int:
        with self._conn() as c:
            cur = c.execute(
                "UPDATE episodes SET status='new', review='keep', decided_at=NULL"
                " WHERE feed_id=? AND status='archived'",
                (feed_id,),
            )
            return cur.rowcount

    @staticmethod
    def _feed_episode_filter(feed_id: int, q: str | None,
                             shelf: str | None) -> tuple[str, list]:
        """The WHERE a station's episode page and its count share, so the
        pager never counts rows the page can't show. `shelf` narrows to one
        of FEED_SHELVES; None lists every episode."""
        clauses = ["feed_id=?"] + (["title LIKE ?"] if q else []) + (
            [FEED_SHELVES[shelf]] if shelf else [])
        return " AND ".join(clauses), [feed_id] + ([f"%{q}%"] if q else [])

    def count_episodes_for_feed(self, feed_id: int, q: str | None = None,
                                shelf: str | None = None) -> int:
        where, params = self._feed_episode_filter(feed_id, q, shelf)
        with self._conn() as c:
            return c.execute(
                f"SELECT COUNT(*) AS n FROM episodes WHERE {where}", params
            ).fetchone()["n"]

    def episodes_for_feed_page(self, feed_id: int, page: int, page_size: int,
                               q: str | None = None,
                               shelf: str | None = None) -> list[sqlite3.Row]:
        """A Series lists its Books first to last; any other station lists
        newest first."""
        offset = max(0, page - 1) * page_size
        where, params = self._feed_episode_filter(feed_id, q, shelf)
        with self._conn() as c:
            feed = c.execute("SELECT kind FROM feeds WHERE id=?", (feed_id,)).fetchone()
            order = "ASC" if feed and feed["kind"] == "series" else "DESC"
            return c.execute(
                f"SELECT * FROM episodes WHERE {where}"
                f" ORDER BY published_at {order}, id {order} LIMIT ? OFFSET ?",
                [*params, page_size, offset],
            ).fetchall()

    def count_search_episodes(self, q: str) -> int:
        with self._conn() as c:
            row = c.execute(
                "SELECT COUNT(*) AS n FROM episodes e JOIN feeds f ON f.id=e.feed_id"
                " WHERE e.title LIKE ? OR f.title LIKE ?",
                (f"%{q}%", f"%{q}%"),
            ).fetchone()
            return row["n"]

    def search_episodes(self, q: str, page: int, page_size: int) -> list[sqlite3.Row]:
        offset = max(0, page - 1) * page_size
        with self._conn() as c:
            return c.execute(
                "SELECT e.*, f.title AS feed_title, f.kind AS feed_kind,"
                " f.is_news AS feed_is_news FROM episodes e"
                " JOIN feeds f ON f.id=e.feed_id"
                " WHERE e.title LIKE ? OR f.title LIKE ?"
                " ORDER BY e.published_at DESC, e.id DESC LIMIT ? OFFSET ?",
                (f"%{q}%", f"%{q}%", page_size, offset),
            ).fetchall()

    def release_episode(self, episode_id: int) -> bool:
        with self._conn() as c:
            cur = c.execute(
                "UPDATE episodes SET status='new', review='keep', decided_at=NULL"
                " WHERE id=? AND status='archived'",
                (episode_id,),
            )
            return cur.rowcount == 1

    def unrelease_episode(self, episode_id: int) -> bool:
        """Send an unplayed episode back to the back catalog. Only 'new'
        moves: one in Up Next is the queue's to drop, and a heard one would
        lose its history. A decision, so it is dated for the phone
        (episodes.decided_at)."""
        with self._conn() as c:
            cur = c.execute(
                "UPDATE episodes SET status='archived', review='back_catalog',"
                " decided_at=? WHERE id=? AND status='new'",
                (utcnow_iso(), episode_id),
            )
            return cur.rowcount == 1

    def mark_unheard(self, episode_id: int) -> bool:
        """Put a heard episode back in rotation, as a Keep. Only 'played'
        moves: anything else is already unheard or the queue's."""
        with self._conn() as c:
            cur = c.execute(
                "UPDATE episodes SET status='new', played_at=NULL, review='keep',"
                " decided_at=NULL WHERE id=? AND status='played'",
                (episode_id,),
            )
            return cur.rowcount == 1

    def release_episodes(self, episode_ids: list[int]) -> int:
        if not episode_ids:
            return 0
        with self._conn() as c:
            placeholders = ",".join("?" * len(episode_ids))
            cur = c.execute(
                f"UPDATE episodes SET status='new', review='keep', decided_at=NULL"
                f" WHERE status='archived'"
                f" AND id IN ({placeholders})",
                episode_ids,
            )
            return cur.rowcount

    # ── review ────────────────────────────────────────────────────────
    @staticmethod
    def _review_filter(feed_id: int | None, q: str | None) -> tuple[str, list]:
        """Across the library only decidable shows are listed. One asked for
        by name lists its archive and its marked-heard episodes whatever it
        is: a news or turned-off station's sheet sends people here to add
        from its archive, and it has no other bulk path. What's in rotation
        or waiting stays decidable-only through the views themselves. A
        Series is the exception: by name or not, Review never lists it."""
        clauses = (["e.feed_id=?", _NOT_SERIES] if feed_id else [_DECIDABLE]) + (
            ["e.title LIKE ?"] if q else [])
        params = ([feed_id] if feed_id else []) + ([f"%{q}%"] if q else [])
        return " AND ".join(clauses), params

    def review_pending(self) -> int:
        """How many recently added episodes still wait for a decision: the
        count beside Review in the nav. Every status poll asks, so this
        filters rather than sums. CROSS JOIN pins feeds as the outer table:
        left to choose, SQLite walked all 39,000 episodes; this way each
        listed feed is one seek on (feed_id, status)."""
        where, params = self._review_filter(None, None)
        with self._conn() as c:
            return c.execute(
                "SELECT COUNT(*) AS n FROM feeds f CROSS JOIN episodes e ON e.feed_id=f.id"
                f" WHERE {where} AND {REVIEW_VIEWS['recent']}", params).fetchone()["n"]

    def review_counts(self, feed_id: int | None = None,
                      q: str | None = None) -> dict[str, int]:
        where, params = self._review_filter(feed_id, q)
        selects = ", ".join(f"COALESCE(SUM({cond}), 0) AS {view}"
                            for view, cond in REVIEW_VIEWS.items())
        with self._conn() as c:
            return dict(c.execute(
                f"SELECT {selects} FROM episodes e JOIN feeds f ON f.id=e.feed_id"
                f" WHERE {where}", params).fetchone())

    def review_page(self, view: str, page: int, page_size: int,
                    feed_id: int | None = None, q: str | None = None) -> list[sqlite3.Row]:
        where, params = self._review_filter(feed_id, q)
        with self._conn() as c:
            return c.execute(
                "SELECT e.*, f.title AS feed_title, f.kind AS feed_kind,"
                " f.is_news AS feed_is_news FROM episodes e"
                f" JOIN feeds f ON f.id=e.feed_id WHERE {where} AND {REVIEW_VIEWS[view]}"
                " ORDER BY e.published_at DESC, e.id DESC LIMIT ? OFFSET ?",
                [*params, page_size, max(0, page - 1) * page_size],
            ).fetchall()

    def review_ids(self, view: str, feed_id: int | None = None,
                   q: str | None = None) -> list[int]:
        """Every id the view lists, for "select all": the action then covers
        exactly what the server listed rather than re-deriving a filter."""
        where, params = self._review_filter(feed_id, q)
        with self._conn() as c:
            return [r["id"] for r in c.execute(
                "SELECT e.id FROM episodes e JOIN feeds f ON f.id=e.feed_id"
                f" WHERE {where} AND {REVIEW_VIEWS[view]}", params)]

    def review_episodes(self, episode_ids: list[int],
                        decision: str) -> tuple[list[int], list[str]]:
        """Apply one decision to many episodes in one transaction: a commit
        per row would hold the DJ's lock for minutes on the deployed host.
        Returns the ids that moved and their downloaded files to delete.
        Heard rows don't move, and neither does anything else the decision's
        WHERE rules out, so a stale selection can't rewrite history. A queued
        row moves only on keep: DJ.review_episodes takes one off the speaker
        before it can leave rotation.

        Never play sets played_at to the publish date, as the stale-news
        migration does, so a batch doesn't bury Recently played or flood a
        phone's sync. What the phone needs instead is decided_at, set only on
        rows leaving rotation: a prune from the back catalog was never on the
        phone. A batch leaving rotation still dates every row the same second
        — Select all on the Rotation view can move thousands — which is why
        episodes_played_since never splits a second."""
        moved: list[int] = []
        paths: list[str] = []
        with self._conn() as c:
            for chunk in itertools.batched(episode_ids, 500):
                marks = ",".join("?" * len(chunk))
                where = f"id IN ({marks}) AND {REVIEW_ELIGIBLE[decision]}"
                rows = c.execute(
                    f"SELECT id, local_path FROM episodes WHERE {where}", chunk).fetchall()
                moved += [r["id"] for r in rows]
                if decision == "never":
                    paths += [r["local_path"] for r in rows if r["local_path"]]
                c.execute(f"UPDATE episodes SET {REVIEW_WRITES[decision]} WHERE {where}", chunk)
        return moved, paths

    def review_shows(self) -> list[sqlite3.Row]:
        """Per show, what became of its episodes. Only decisions about what
        reached rotation count: neither the cut made when a station is added
        nor clearing out old episodes says the show is being passed over.
        Status is read too, so a decision later undone by playing or releasing
        the episode stops counting."""
        with self._conn() as c:
            return c.execute(
                "SELECT f.id, f.title,"
                " SUM(e.status='played' AND e.review IS NULL) AS heard,"
                " SUM(e.status IN ('new','queued') AND e.review IS 'keep') AS kept,"
                " SUM(e.status='archived' AND e.review IS 'back_catalog') AS back_catalog,"
                " SUM(e.status='played' AND e.review IS 'never') AS never"
                " FROM feeds f JOIN episodes e ON e.feed_id=f.id"
                f" WHERE {_DECIDABLE} GROUP BY f.id"
                " HAVING heard + kept + back_catalog + never > 0"
            ).fetchall()

    def set_resume(self, episode_id: int, seconds: int | None,
                   at: str | None = None) -> None:
        """resume_at tracks resume_seconds in lockstep — it is the gpodder
        sync API's evidence of which of two conflicting positions (ours, the
        phone's) is newer, so every writer of one writes the other. `at` is
        when the place was reached, for a report that arrives late (the
        phone's own timestamp); default now."""
        resume_at = (at or utcnow_iso()) if seconds is not None else None
        with self._conn() as c:
            c.execute(
                "UPDATE episodes SET resume_seconds=?, resume_at=? WHERE id=?",
                (seconds, resume_at, episode_id),
            )

    # ── kv ────────────────────────────────────────────────────────────
    def kv_get(self, key: str) -> str | None:
        with self._conn() as c:
            row = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
            return row["value"] if row else None

    def kv_set(self, key: str, value: str) -> None:
        with self._conn() as c:
            c.execute(
                "INSERT INTO kv (key, value) VALUES (?,?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    def kv_del(self, key: str) -> None:
        with self._conn() as c:
            c.execute("DELETE FROM kv WHERE key=?", (key,))

    # ── usage ─────────────────────────────────────────────────────────
    def record_usage(self, action: str, page: str | None, ok: bool) -> None:
        with self._conn() as c:
            c.execute(
                "INSERT INTO usage_events (at, action, page, ok) VALUES (?,?,?,?)",
                (utcnow_iso(), action, page, int(ok)),
            )

    def usage_summary(self, since: str) -> list[sqlite3.Row]:
        """Per action and page since an ISO timestamp, most frequent first."""
        with self._conn() as c:
            return c.execute(
                "SELECT action, page, COUNT(*) AS count,"
                " SUM(ok = 0) AS failed, MAX(at) AS last_at"
                " FROM usage_events WHERE at >= ?"
                " GROUP BY action, page ORDER BY count DESC, action",
                (since,),
            ).fetchall()

    # ── schedules ─────────────────────────────────────────────────────
    def add_schedule(self, time_str: str, days: list[int]) -> int:
        with self._conn() as c:
            cur = c.execute(
                "INSERT INTO schedules (time, days) VALUES (?,?)",
                (time_str, ",".join(str(d) for d in sorted(set(days)))),
            )
            return int(cur.lastrowid)

    def list_schedules(self) -> list[sqlite3.Row]:
        with self._conn() as c:
            return c.execute("SELECT * FROM schedules ORDER BY time, id").fetchall()

    def toggle_schedule(self, schedule_id: int) -> None:
        with self._conn() as c:
            c.execute("UPDATE schedules SET enabled = 1 - enabled WHERE id=?", (schedule_id,))

    def delete_schedule(self, schedule_id: int) -> None:
        with self._conn() as c:
            c.execute("DELETE FROM schedules WHERE id=?", (schedule_id,))

    def set_last_fired(self, schedule_id: int, date_iso: str) -> None:
        with self._conn() as c:
            c.execute("UPDATE schedules SET last_fired_date=? WHERE id=?", (date_iso, schedule_id))
