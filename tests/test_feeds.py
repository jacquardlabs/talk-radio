import json
import sqlite3
from datetime import datetime, timedelta, timezone

import feedparser
import pytest

import audio
from config import Config
from db import Database, EpisodeSeed
from feeds import (FeedFetch, add_feed_from_parsed, ingest_entries, refresh_all,
                   refresh_news)
from rss_fixtures import SHELF, rss, series_rss

NOW = datetime.now(timezone.utc)


def _items(n: int) -> list[tuple[str, datetime]]:
    """n items, item 1 oldest."""
    return [(f"Part {i}", NOW - timedelta(days=n - i)) for i in range(1, n + 1)]


def _statuses(db: Database, feed_id: int) -> dict[str, str]:
    return {e["guid"]: e["status"] for e in db.episodes_for_feed(feed_id)}


def test_scope_all_keeps_everything_new(db: Database) -> None:
    parsed = feedparser.parse(rss("Show", _items(4)))
    fid = add_feed_from_parsed(db, parsed, "https://x/rss", False, include="all")
    assert set(_statuses(db, fid).values()) == {"new"}
    assert db.oldest_new_for_feed(fid)["guid"] == "guid-part-1"


def test_scope_new_only_archives_everything(db: Database) -> None:
    parsed = feedparser.parse(rss("Show", _items(3)))
    fid = add_feed_from_parsed(db, parsed, "https://x/rss", False, include="new_only")
    assert set(_statuses(db, fid).values()) == {"archived"}


def test_scope_latest_keeps_newest_one(db: Database) -> None:
    parsed = feedparser.parse(rss("Show", _items(3)))
    fid = add_feed_from_parsed(db, parsed, "https://x/rss", False, include="latest")
    st = _statuses(db, fid)
    assert st["guid-part-3"] == "new"
    assert st["guid-part-1"] == st["guid-part-2"] == "archived"


def test_scope_last_n_keeps_newest_n(db: Database) -> None:
    parsed = feedparser.parse(rss("Show", _items(5)))
    fid = add_feed_from_parsed(db, parsed, "https://x/rss", False, include="last_n", last_n=2)
    st = _statuses(db, fid)
    assert st["guid-part-5"] == st["guid-part-4"] == "new"
    assert st["guid-part-3"] == st["guid-part-2"] == st["guid-part-1"] == "archived"


def test_ingest_takes_one_transaction_per_feed(db: Database, monkeypatch) -> None:
    """A refresh re-offers every episode a feed has ever published, and the
    library holds 23.5k of them. One connection-and-commit per episode is
    what made a full refresh minutes long — 20.6s for a single 2851-episode
    feed on the deployed host, against 0.04s for the batch."""
    parsed = feedparser.parse(rss("Show", _items(40)))
    fid = add_feed_from_parsed(db, parsed, "https://x/rss", False, include="all")

    opened = []
    real_conn = db._conn
    monkeypatch.setattr(db, "_conn", lambda: (opened.append(1), real_conn())[1])

    assert ingest_entries(db, fid, parsed) == 0  # every one already known
    assert len(opened) == 1, f"{len(opened)} connections for one feed's 40 episodes"


def test_refresh_is_idempotent_and_new_drops_are_playable(db: Database) -> None:
    parsed = feedparser.parse(rss("Show", _items(2)))
    fid = add_feed_from_parsed(db, parsed, "https://x/rss", False, include="new_only")
    assert ingest_entries(db, fid, parsed) == 0  # re-ingest inserts nothing
    later = feedparser.parse(rss("Show", _items(3)))  # Part 3 just dropped
    assert ingest_entries(db, fid, later) == 1
    assert _statuses(db, fid)["guid-part-3"] == "new"  # playable despite new_only


class FakeResponse:
    """Just the surface fetch_feed reads."""

    def __init__(self, status_code: int = 200, body: bytes = b"",
                 headers: dict | None = None) -> None:
        self.status_code = status_code
        self.content = body
        self.headers = headers or {}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise OSError(f"HTTP {self.status_code}")


def test_fetch_asks_the_server_to_skip_a_body_it_already_has(monkeypatch) -> None:
    """Stations publish weekly and are re-read every REFRESH_MINUTES, so
    nearly every fetch has nothing to report. A 304 costs one round trip and
    no parse — and the parse is the expensive half, up to 2851 entries."""
    import feeds as feeds_mod
    sent: dict = {}

    def fake_get(url, headers=None, timeout=None, **kw):
        sent.update(headers or {})
        return FakeResponse(304, headers={"ETag": 'W/"v2"'})

    monkeypatch.setattr(feeds_mod.requests, "get", fake_get)
    fetched = feeds_mod.fetch_feed("https://x/rss", "UA", 'W/"v1"',
                                   "Wed, 29 Jul 2026 12:00:00 GMT")
    assert sent["If-None-Match"] == 'W/"v1"'
    assert sent["If-Modified-Since"] == "Wed, 29 Jul 2026 12:00:00 GMT"
    assert fetched.parsed is None       # nothing to ingest, nothing parsed
    assert fetched.etag == 'W/"v2"'     # the server's newer tag, taken


def test_a_304_that_echoes_nothing_keeps_the_validators_we_sent(monkeypatch) -> None:
    """A 304 need not repeat the validators. Omitting them is not revoking
    them — dropping ours here would make the feed fetch in full forever."""
    import feeds as feeds_mod
    monkeypatch.setattr(feeds_mod.requests, "get",
                        lambda *a, **kw: FakeResponse(304))
    fetched = feeds_mod.fetch_feed("https://x/rss", "UA", 'W/"v1"', "Wed, 29 Jul 2026")
    assert (fetched.etag, fetched.last_modified) == ('W/"v1"', "Wed, 29 Jul 2026")


def test_refresh_records_validators_and_sends_them_back(
        db: Database, cfg: Config, monkeypatch) -> None:
    """The validators have to be stored on every answer, including one that
    carried no new episodes — a feed whose validators are never written can
    never start answering 304."""
    parsed = feedparser.parse(rss("Show", _items(2)))
    fid = add_feed_from_parsed(db, parsed, "https://x/rss", False, include="all")
    asked: list[tuple] = []

    def fake_fetch(url, ua, etag=None, last_modified=None):
        asked.append((etag, last_modified))
        if etag:                       # second pass: server says unchanged
            return FeedFetch(None, etag, last_modified)
        return FeedFetch(parsed, 'W/"v1"', "Wed, 29 Jul 2026 12:00:00 GMT")

    import feeds as feeds_mod
    monkeypatch.setattr(feeds_mod, "fetch_feed", fake_fetch)

    refresh_all(db, cfg)               # first pass: no validators to send
    assert asked[0] == (None, None)
    assert db.get_feed(fid)["etag"] == 'W/"v1"'

    refresh_all(db, cfg)               # second: asks conditionally, gets 304
    assert asked[1] == ('W/"v1"', "Wed, 29 Jul 2026 12:00:00 GMT")
    assert db.get_feed(fid)["etag"] == 'W/"v1"'
    assert len(db.episodes_for_feed(fid)) == 2   # the 304 changed nothing


def test_a_feed_that_fails_to_ingest_does_not_stop_the_rest(
        db: Database, cfg: Config, monkeypatch) -> None:
    """A station whose host is down is a station with no new episodes, and
    the same goes for one whose ingest blows up — neither is a reason for
    the other 56 to go unrefreshed."""
    good = feedparser.parse(rss("Good", _items(1)))
    add_feed_from_parsed(db, good, "https://good/rss", False, include="all")
    add_feed_from_parsed(db, feedparser.parse(rss("Bad", _items(1))),
                         "https://bad/rss", False, include="all")
    import feeds as feeds_mod
    monkeypatch.setattr(feeds_mod, "fetch_feed",
                        lambda url, ua, *a: FeedFetch(feedparser.parse(
                            rss("Good", _items(2))), f'W/"{url}"', None))
    real_ingest = feeds_mod.ingest_entries
    monkeypatch.setattr(feeds_mod, "ingest_entries",
                        lambda d, fid, parsed: (_ for _ in ()).throw(
                            sqlite3.OperationalError("database is locked"))
                        if fid == 2 else real_ingest(d, fid, parsed))

    refresh_all(db, cfg)  # must not raise

    assert len(db.episodes_for_feed(1)) == 2       # the healthy feed ingested
    assert db.get_feed(1)["etag"] == 'W/"https://good/rss"'


def test_a_feed_that_fails_keeps_its_old_validators(
        db: Database, cfg: Config, monkeypatch) -> None:
    """Validators name a body that was ingested. Storing them for a body
    that failed would have the feed send If-None-Match for it forever after,
    be answered 304, and never be parsed again — a station that goes quiet
    with no error to show for it."""
    parsed = feedparser.parse(rss("Show", _items(1)))
    fid = add_feed_from_parsed(db, parsed, "https://x/rss", False, include="all")
    db.set_feed_validators(fid, 'W/"good"', None)
    import feeds as feeds_mod
    monkeypatch.setattr(feeds_mod, "fetch_feed",
                        lambda *a, **kw: FeedFetch(parsed, 'W/"broken"', None))
    monkeypatch.setattr(feeds_mod, "ingest_entries",
                        lambda *a: (_ for _ in ()).throw(ValueError("bad feed")))

    refresh_all(db, cfg)

    assert db.get_feed(fid)["etag"] == 'W/"good"'


def test_refresh_all_survives_a_broken_feed(db: Database, cfg: Config, monkeypatch) -> None:
    good = feedparser.parse(rss("Good", _items(1)))
    add_feed_from_parsed(db, good, "https://good/rss", False, include="new_only")
    db.add_feed("https://broken/rss", "Broken", None, False)
    calls: list[str] = []

    def fake_fetch(url: str, ua: str, etag=None, last_modified=None):
        calls.append(url)
        if "broken" in url:
            raise OSError("connection refused")
        return FeedFetch(feedparser.parse(rss("Good", _items(2))))

    import feeds as feeds_mod
    monkeypatch.setattr(feeds_mod, "fetch_feed", fake_fetch)
    refresh_all(db, cfg)  # must not raise
    assert len(calls) == 2


def test_refresh_news_fetches_only_news_feeds(db: Database, cfg: Config, monkeypatch) -> None:
    """What a wake pays for. Fetching is serial with a 30s timeout apiece,
    so touching the rotation shows here is what made an alarm cost minutes."""
    add_feed_from_parsed(db, feedparser.parse(rss("News", _items(1))),
                         "https://news/rss", True, include="all")
    add_feed_from_parsed(db, feedparser.parse(rss("Show", _items(1))),
                         "https://show/rss", False, include="all")
    calls: list[str] = []

    def fake_fetch(url: str, ua: str, etag=None, last_modified=None):
        calls.append(url)
        return FeedFetch(feedparser.parse(rss("News", _items(2))))

    import feeds as feeds_mod
    monkeypatch.setattr(feeds_mod, "fetch_feed", fake_fetch)
    refresh_news(db, cfg)
    assert calls == ["https://news/rss"]


def test_refresh_news_keeps_old_news_unplayed(db: Database, cfg: Config, monkeypatch) -> None:
    """News waits for the listener rather than expiring after a day."""
    stale = NOW - timedelta(days=5)
    parsed = feedparser.parse(rss("News", [("Old news", stale), ("Fresh news", NOW)]))
    fid = add_feed_from_parsed(db, parsed, "https://n/rss", True, include="all")
    import feeds as feeds_mod
    monkeypatch.setattr(feeds_mod, "fetch_feed", lambda *a, **kw: FeedFetch(parsed))
    refresh_news(db, cfg)
    st = _statuses(db, fid)
    assert st["guid-old-news"] == "new" and st["guid-fresh-news"] == "new"


def test_refresh_news_skips_disabled_feeds(db: Database, cfg: Config, monkeypatch) -> None:
    fid = add_feed_from_parsed(db, feedparser.parse(rss("News", _items(1))),
                               "https://news/rss", True, include="all")
    db.toggle_feed(fid)  # switched off
    calls: list[str] = []
    import feeds as feeds_mod
    monkeypatch.setattr(feeds_mod, "fetch_feed",
                        lambda *a, **kw: calls.append(a[0]) or FeedFetch(
                            feedparser.parse(rss("N", _items(1)))))
    refresh_news(db, cfg)
    assert calls == []


def test_duration_parsed_from_itunes_tag(db: Database) -> None:
    parsed = feedparser.parse(rss("Show", [("Long Ep", NOW, "1:02:03"),
                                           ("Short Ep", NOW, "28:00"),
                                           ("Plain Ep", NOW, "95"),
                                           ("No Dur", NOW)]))
    fid = add_feed_from_parsed(db, parsed, "https://x/rss", False, include="all")
    durs = {e["guid"]: e["duration_seconds"] for e in db.episodes_for_feed(fid)}
    assert durs["guid-long-ep"] == 3723
    assert durs["guid-short-ep"] == 1680
    assert durs["guid-plain-ep"] == 95
    assert durs["guid-no-dur"] is None


def test_duration_backfilled_on_refresh(db: Database) -> None:
    without = feedparser.parse(rss("Show", [("Ep One", NOW)]))
    fid = add_feed_from_parsed(db, without, "https://x/rss", False, include="all")
    assert db.episodes_for_feed(fid)[0]["duration_seconds"] is None
    with_dur = feedparser.parse(rss("Show", [("Ep One", NOW, "10:00")]))
    assert ingest_entries(db, fid, with_dur) == 0  # no new rows, just backfill
    assert db.episodes_for_feed(fid)[0]["duration_seconds"] == 600


class _FakeItunesResponse:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        pass

    def json(self) -> dict:
        return self._payload


def test_search_podcasts_normalizes_and_drops_feedless_entries(monkeypatch) -> None:
    import feeds as feeds_mod

    payload = {
        "results": [
            {"collectionName": "Mothman Museum Hour", "artistName": "Jane Doe",
             "artworkUrl100": "https://example/art.jpg", "feedUrl": "https://example/feed.xml"},
            {"collectionName": "No Feed Show", "artistName": "No One",
             "artworkUrl100": "https://example/art2.jpg"},
        ]
    }
    monkeypatch.setattr(feeds_mod.requests, "get", lambda *a, **k: _FakeItunesResponse(payload))
    results = feeds_mod.search_podcasts("mothman", "TestAgent/1.0")
    assert results == [{
        "title": "Mothman Museum Hour", "author": "Jane Doe",
        "artwork_url": "https://example/art.jpg", "feed_url": "https://example/feed.xml",
    }]


def test_search_podcasts_handles_missing_fields(monkeypatch) -> None:
    import feeds as feeds_mod

    payload = {"results": [{"feedUrl": "https://example/feed.xml"}]}
    monkeypatch.setattr(feeds_mod.requests, "get", lambda *a, **k: _FakeItunesResponse(payload))
    results = feeds_mod.search_podcasts("x", "TestAgent/1.0")
    assert results == [{"title": "", "author": "", "artwork_url": "", "feed_url": "https://example/feed.xml"}]


def test_an_apple_show_page_resolves_to_its_feed(monkeypatch) -> None:
    import feeds as feeds_mod

    seen = {}

    def lookup(url, params, **kw):
        seen.update(url=url, **params)
        return _FakeItunesResponse({"results": [{"feedUrl": "https://example/feed.xml"}]})

    monkeypatch.setattr(feeds_mod.requests, "get", lookup)
    url = "https://podcasts.apple.com/us/podcast/pretty-heady-stuff/id1678231234?i=1"
    assert feeds_mod.feed_url_for(url, "TestAgent/1.0") == "https://example/feed.xml"
    assert seen["url"] == "https://itunes.apple.com/lookup" and seen["id"] == "1678231234"


def test_an_apple_show_without_a_feed_says_so(monkeypatch) -> None:
    import feeds as feeds_mod

    monkeypatch.setattr(feeds_mod.requests, "get",
                        lambda *a, **k: _FakeItunesResponse({"results": [{}]}))
    with pytest.raises(feeds_mod.FeedError, match="no public feed"):
        feeds_mod.feed_url_for("https://podcasts.apple.com/us/podcast/x/id42", "UA")


@pytest.mark.parametrize("url", [
    "https://pocketcasts.com/podcast/pretty-heady-stuff/96798930-1657-0139-41ec-0acc26574db2",
    "https://open.spotify.com/show/abc",
    "https://www.overcast.fm/itunes123",
])
def test_another_apps_show_page_is_refused_with_directions(url) -> None:
    import feeds as feeds_mod

    with pytest.raises(feeds_mod.FeedError, match="Search for the show by name"):
        feeds_mod.feed_url_for(url, "UA")


def test_a_feed_url_passes_through_untouched() -> None:
    import feeds as feeds_mod

    assert feeds_mod.feed_url_for("https://anchor.fm/s/10181c7c8/podcast/rss", "UA") \
        == "https://anchor.fm/s/10181c7c8/podcast/rss"


# ── Series ──────────────────────────────────────────────────────────
SAGA = [
    ("Book One", [("00:00:00.000", "Opening <b>Credits</b>"),
                  ("01:02:03.500", "Chapter 1"), ("7200", "Chapter 2")]),
    ("Book Two", [("00:00:00.000", "Prologue"), ("00:10:00", "<b></b>")]),
    ("Book Three", []),
]


def trusts(monkeypatch, *origins: str) -> None:
    """Configure the trusted origins for one test; restored afterwards."""
    monkeypatch.setattr(audio, "_trusted_origins", frozenset())
    audio.trust_origins(origins)


def _books(db: Database, feed_id: int) -> dict:
    return {e["title"]: e for e in db.episodes_for_feed(feed_id)}


def test_serial_feed_on_a_trusted_origin_is_added_as_a_series(db: Database, monkeypatch) -> None:
    trusts(monkeypatch, SHELF)
    parsed = feedparser.parse(series_rss("Saga", SAGA))
    fid = add_feed_from_parsed(db, parsed, f"{SHELF}/feeds/saga.xml", False)
    assert db.get_feed(fid)["kind"] == "series"
    # every Book unheard, whatever include mode the form sent
    assert _statuses(db, fid) == {"guid-book-one": "new", "guid-book-two": "new",
                                  "guid-book-three": "new"}


def test_serial_feed_on_an_untrusted_origin_is_an_ordinary_station(db: Database,
                                                                   monkeypatch) -> None:
    trusts(monkeypatch, SHELF)
    parsed = feedparser.parse(series_rss("Saga", SAGA))
    fid = add_feed_from_parsed(db, parsed, "https://pods.example.com/saga.xml", False)
    assert db.get_feed(fid)["kind"] == "station"
    assert _statuses(db, fid) == {"guid-book-one": "archived", "guid-book-two": "archived",
                                  "guid-book-three": "new"}


def test_chapters_and_image_are_stored_from_the_feed(db: Database) -> None:
    parsed = feedparser.parse(series_rss("Saga", SAGA))
    fid = add_feed_from_parsed(db, parsed, f"{SHELF}/feeds/saga.xml", False)
    books = _books(db, fid)
    # start in whole seconds, title reduced to plain text
    assert json.loads(books["Book One"]["chapters_json"]) == [
        [0, "Opening Credits"], [3723, "Chapter 1"], [7200, "Chapter 2"]]
    assert books["Book One"]["image_url"] == f"{SHELF}/covers/book-one.jpg"
    assert books["Book One"]["duration_seconds"] == 36001
    # a title that is only markup leaves no markup behind
    assert json.loads(books["Book Two"]["chapters_json"]) == [[0, "Prologue"], [600, ""]]
    assert books["Book Three"]["chapters_json"] is None


def test_refresh_backfills_chapters_and_image_without_overwriting(db: Database) -> None:
    fid = db.add_feed(f"{SHELF}/feeds/saga.xml", "Saga", None, False)
    db.insert_episodes(fid, [
        EpisodeSeed("guid-book-one", "Book One", f"{SHELF}/audio/book-one.m4b",
                    "2026-01-01T00:00:00Z"),
        EpisodeSeed("guid-book-two", "Book Two", f"{SHELF}/audio/book-two.m4b",
                    "2026-01-02T00:00:00Z", chapters_json='[[0, "Kept"]]',
                    image_url="https://kept.example.com/cover.jpg"),
    ])

    ingest_entries(db, fid, feedparser.parse(series_rss("Saga", SAGA)))

    books = _books(db, fid)
    assert json.loads(books["Book One"]["chapters_json"])[1] == [3723, "Chapter 1"]
    assert books["Book One"]["image_url"] == f"{SHELF}/covers/book-one.jpg"
    assert books["Book Two"]["chapters_json"] == '[[0, "Kept"]]'
    assert books["Book Two"]["image_url"] == "https://kept.example.com/cover.jpg"
