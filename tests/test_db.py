import pytest
import sqlite3

from db import SCHEMA, Database, EpisodeSeed, utcnow_iso


def _ep(db: Database, feed_id: int, n: int, status: str = "new") -> int:
    db.insert_episode(feed_id, f"guid-{feed_id}-{n}", f"Ep {n}",
                      f"https://cdn.example.com/f{feed_id}/e{n}.mp3",
                      f"2026-01-{n:02d}T00:00:00Z", status)
    eps = db.episodes_for_feed(feed_id)
    return next(e["id"] for e in eps if e["guid"] == f"guid-{feed_id}-{n}")


def test_init_is_idempotent(db: Database) -> None:
    db.init()  # second run must not raise


def test_feed_crud(db: Database) -> None:
    fid = db.add_feed("https://ex.com/rss", "Show", None, is_news=False)
    feed = db.get_feed(fid)
    assert feed["title"] == "Show" and feed["enabled"] == 1 and feed["is_news"] == 0
    db.toggle_feed(fid)
    assert db.get_feed(fid)["enabled"] == 0
    db.set_feed_news(fid, True)
    assert db.get_feed(fid)["is_news"] == 1
    assert [f["id"] for f in db.list_feeds()] == [fid]


def test_delete_feed_cascades_episodes(db: Database) -> None:
    fid = db.add_feed("https://ex.com/rss", "Show", None, False)
    _ep(db, fid, 1)
    db.delete_feed(fid)
    assert db.episodes_with_status("new") == []


def test_insert_episode_dedupes_on_guid(db: Database) -> None:
    fid = db.add_feed("https://ex.com/rss", "Show", None, False)
    assert db.insert_episode(fid, "g1", "A", "https://a/1.mp3", "2026-01-01T00:00:00Z") is True
    assert db.insert_episode(fid, "g1", "A again", "https://a/1.mp3", "2026-01-01T00:00:00Z") is False


def test_insert_episodes_ignores_a_guid_moved_to_https(db: Database) -> None:
    """A feed that moves its guids from http to https is offering the same
    episodes: inserting them again would put decided ones back in Review."""
    fid = db.add_feed("https://ex.com/rss", "Show", None, False)
    db.insert_episodes(fid, [EpisodeSeed("http://ex.com/?p=1", "A", "http://a/1.mp3",
                                         "2026-01-01T00:00:00Z")])
    moved = EpisodeSeed("HTTPS://ex.com/?p=1", "A", "https://a/1.mp3", "2026-01-01T00:00:00Z")
    fresh = EpisodeSeed("https://ex.com/?p=2", "B", "https://a/2.mp3", "2026-01-02T00:00:00Z")
    assert db.insert_episodes(fid, [moved, fresh]) == 1
    assert [e["guid"] for e in db.episodes_with_status("new")] == [
        "http://ex.com/?p=1", "https://ex.com/?p=2"]


def test_oldest_new_for_feed_orders_by_published(db: Database) -> None:
    fid = db.add_feed("https://ex.com/rss", "Show", None, False)
    _ep(db, fid, 3)
    _ep(db, fid, 1)
    _ep(db, fid, 2)
    assert db.oldest_new_for_feed(fid)["guid"] == f"guid-{fid}-1"


def test_status_lifecycle(db: Database) -> None:
    fid = db.add_feed("https://ex.com/rss", "Show", None, False)
    eid = _ep(db, fid, 1)
    db.mark_queued(eid, "https://resolved/1.mp3", "/media/ep1.mp3")
    ep = db.get_episode(eid)
    assert ep["status"] == "queued" and ep["play_uri"] == "https://resolved/1.mp3"
    db.set_resume(eid, 300)
    local = db.mark_played(eid, utcnow_iso())
    ep = db.get_episode(eid)
    assert local == "/media/ep1.mp3"
    assert ep["status"] == "played" and ep["resume_seconds"] is None
    assert ep["play_uri"] is None and ep["local_path"] is None and ep["played_at"]


def test_revert_to_new_keeps_resume(db: Database) -> None:
    fid = db.add_feed("https://ex.com/rss", "Show", None, False)
    eid = _ep(db, fid, 1)
    db.mark_queued(eid, "https://resolved/1.mp3")
    db.set_resume(eid, 120)
    db.revert_to_new(eid)
    ep = db.get_episode(eid)
    assert ep["status"] == "new" and ep["resume_seconds"] == 120 and ep["play_uri"] is None


def test_revert_all_queued(db: Database) -> None:
    fid = db.add_feed("https://ex.com/rss", "Show", None, False)
    a, b = _ep(db, fid, 1), _ep(db, fid, 2)
    db.mark_queued(a, "u1")
    db.mark_queued(b, "u2")
    assert db.revert_all_queued() == 2
    assert db.episodes_with_status("queued") == []


def test_archive_and_unarchive(db: Database) -> None:
    fid = db.add_feed("https://ex.com/rss", "Show", None, False)
    eid = _ep(db, fid, 1)
    db.archive_episode(eid)
    assert db.get_episode(eid)["status"] == "archived"
    assert db.unarchive_feed(fid) == 1
    assert db.get_episode(eid)["status"] == "new"


def test_rotation_feeds_excludes_news_disabled_and_empty(db: Database) -> None:
    plain = db.add_feed("https://a/rss", "A", None, False)
    news = db.add_feed("https://b/rss", "B", None, True)
    off = db.add_feed("https://c/rss", "C", None, False)
    empty = db.add_feed("https://d/rss", "D", None, False)
    _ep(db, plain, 1)
    _ep(db, news, 1)
    _ep(db, off, 1)
    db.toggle_feed(off)
    assert [f["id"] for f in db.rotation_feeds_with_new()] == [plain]
    assert empty not in [f["id"] for f in db.rotation_feeds_with_new()]


def test_fresh_news_oldest_first_however_old(db: Database) -> None:
    """Unplayed news never expires: a weekly show published days ago still
    leads Up Next until the listener deals with it."""
    news = db.add_feed("https://b/rss", "News", None, True)
    _ep(db, news, 2)
    _ep(db, news, 1)
    plain = db.add_feed("https://a/rss", "A", None, False)
    _ep(db, plain, 1)
    assert [e["guid"] for e in db.fresh_news()] == [f"guid-{news}-1", f"guid-{news}-2"]


def test_init_drops_news_the_old_prune_left_missed_once(db: Database) -> None:
    """News stopped expiring; what the 24h prune marked Missed becomes
    Heard on the first start after the upgrade, and only then — a news
    row Missed later is a dead link and keeps its label."""
    news = db.add_feed("https://n/rss", "News", None, True)
    plain = db.add_feed("https://p/rss", "Show", None, False)
    stale, dead = _ep(db, news, 1), _ep(db, plain, 1)
    for eid in (stale, dead):
        db.mark_skipped(eid)
    db.kv_del("stale_news_dropped")   # a database from before the upgrade

    db.init()

    row = db.get_episode(stale)
    assert row["status"] == "played" and row["played_at"] == row["published_at"]
    assert db.get_episode(dead)["status"] == "skipped"
    later = _ep(db, news, 2)
    db.mark_skipped(later)
    db.init()
    assert db.get_episode(later)["status"] == "skipped"


def test_counts_by_feed(db: Database) -> None:
    fid = db.add_feed("https://a/rss", "A", None, False)
    _ep(db, fid, 1)
    eid = _ep(db, fid, 2)
    db.mark_queued(eid, "u")
    counts = db.counts_by_feed()
    assert counts[fid] == {"new": 1, "queued": 1}


def test_recently_played_includes_feed_title(db: Database) -> None:
    fid = db.add_feed("https://a/rss", "My Show", None, False)
    eid = _ep(db, fid, 1)
    db.mark_queued(eid, "u")
    db.mark_played(eid, utcnow_iso())
    rows = db.recently_played()
    assert rows[0]["feed_title"] == "My Show"


def test_kv(db: Database) -> None:
    assert db.kv_get("k") is None
    db.kv_set("k", "v1")
    db.kv_set("k", "v2")
    assert db.kv_get("k") == "v2"
    db.kv_del("k")
    assert db.kv_get("k") is None


def test_schedules(db: Database) -> None:
    sid = db.add_schedule("08:00", [0, 1, 2, 3, 4])
    s = db.list_schedules()[0]
    assert s["id"] == sid and s["time"] == "08:00" and s["days"] == "0,1,2,3,4"
    assert s["enabled"] == 1 and s["last_fired_date"] is None
    db.set_last_fired(sid, "2026-07-05")
    db.toggle_schedule(sid)
    s = db.list_schedules()[0]
    assert s["last_fired_date"] == "2026-07-05" and s["enabled"] == 0
    db.delete_schedule(sid)
    assert db.list_schedules() == []


def test_episodes_for_feed_page_paginates_and_filters(db: Database) -> None:
    fid = db.add_feed("https://ex.com/rss", "Show", None, False)
    for i in range(1, 8):
        _ep(db, fid, i)
    assert db.count_episodes_for_feed(fid) == 7
    page1 = db.episodes_for_feed_page(fid, 1, 5)
    page2 = db.episodes_for_feed_page(fid, 2, 5)
    assert len(page1) == 5 and len(page2) == 2
    assert page1[0]["guid"] == f"guid-{fid}-7"  # newest first
    assert db.count_episodes_for_feed(fid, q="Ep 3") == 1
    assert db.episodes_for_feed_page(fid, 1, 5, q="Ep 3")[0]["guid"] == f"guid-{fid}-3"
    archived = [e["id"] for e in db.episodes_for_feed(fid)][:4]  # Ep 7..4
    for eid in archived:
        db.archive_episode(eid)
    assert db.count_episodes_for_feed(fid, shelf="unheard") == 3
    assert [e["guid"] for e in db.episodes_for_feed_page(fid, 1, 2, shelf="unheard")] == [
        f"guid-{fid}-3", f"guid-{fid}-2"]
    assert db.count_episodes_for_feed(fid, q="Ep 5", shelf="unheard") == 0
    assert db.count_episodes_for_feed(fid, q="Ep 5", shelf="archived") == 1
    heard = db.episodes_for_feed_page(fid, 1, 1, shelf="unheard")[0]["id"]
    db.mark_played(heard, "2026-01-09T00:00:00Z")   # heard moves to its own shelf
    assert db.count_episodes_for_feed(fid, shelf="unheard") == 2
    assert [e["id"] for e in db.episodes_for_feed_page(fid, 1, 5, shelf="heard")] == [heard]
    assert db.count_episodes_for_feed(fid, shelf="archived") == 4


def test_search_episodes_matches_title_or_feed_title(db: Database) -> None:
    a = db.add_feed("https://a/rss", "Mothman Museum Hour", None, False)
    b = db.add_feed("https://b/rss", "Other Show", None, False)
    _ep(db, a, 1)  # title "Ep 1"
    db.insert_episode(b, "g-b-1", "The Mothman Prophecies", "https://cdn/b/1.mp3",
                      "2026-01-01T00:00:00Z")
    assert db.count_search_episodes("mothman") == 2
    results = db.search_episodes("mothman", 1, 25)
    titles = {r["feed_title"] for r in results}
    assert titles == {"Mothman Museum Hour", "Other Show"}


def test_search_episodes_paginates(db: Database) -> None:
    fid = db.add_feed("https://a/rss", "Cryptid Hour", None, False)
    for i in range(1, 4):
        _ep(db, fid, i)
    assert db.count_search_episodes("Ep") == 3
    assert len(db.search_episodes("Ep", 1, 2)) == 2
    assert len(db.search_episodes("Ep", 2, 2)) == 1


def test_release_episode_only_affects_archived(db: Database) -> None:
    fid = db.add_feed("https://ex.com/rss", "Show", None, False)
    new_id = _ep(db, fid, 1)
    archived_id = _ep(db, fid, 2)
    db.archive_episode(archived_id)
    assert db.release_episode(new_id) is False
    assert db.get_episode(new_id)["status"] == "new"
    assert db.release_episode(archived_id) is True
    assert db.get_episode(archived_id)["status"] == "new"


def test_mark_unheard_returns_a_heard_episode_to_rotation(db: Database) -> None:
    fid = db.add_feed("https://ex.com/rss", "Show", None, False)
    heard = _ep(db, fid, 1)
    db.mark_queued(heard, "u")
    db.mark_played(heard, utcnow_iso())
    assert db.mark_unheard(heard) is True
    row = db.get_episode(heard)
    assert (row["status"], row["played_at"], row["review"]) == ("new", None, "keep")
    assert db.oldest_new_for_feed(fid)["id"] == heard


@pytest.mark.parametrize("status", ["new", "queued", "archived", "skipped"])
def test_mark_unheard_moves_only_heard_episodes(db: Database, status: str) -> None:
    fid = db.add_feed("https://ex.com/rss", "Show", None, False)
    eid = _ep(db, fid, 1)
    {"new": lambda: None, "queued": lambda: db.mark_queued(eid, "u"),
     "archived": lambda: db.archive_episode(eid),
     "skipped": lambda: db.mark_skipped(eid)}[status]()
    assert db.mark_unheard(eid) is False
    assert db.get_episode(eid)["status"] == status


def test_release_episodes_bulk_only_releases_archived(db: Database) -> None:
    fid = db.add_feed("https://ex.com/rss", "Show", None, False)
    ids = [_ep(db, fid, i) for i in range(1, 4)]
    db.archive_episode(ids[0])
    db.archive_episode(ids[1])
    # ids[2] stays "new" -- bulk release must skip it, not error
    assert db.release_episodes(ids) == 2
    assert db.get_episode(ids[0])["status"] == "new"
    assert db.get_episode(ids[1])["status"] == "new"
    assert db.get_episode(ids[2])["status"] == "new"  # unchanged, was never archived


def test_release_episodes_bulk_empty_list(db: Database) -> None:
    assert db.release_episodes([]) == 0


def test_category_crud(db: Database) -> None:
    cid = db.add_category("History")
    cat = db.get_category(cid)
    assert cat["name"] == "History" and cat["rotation_enabled"] == 1
    db.rename_category(cid, "Ancient History")
    assert db.get_category(cid)["name"] == "Ancient History"
    db.toggle_category_rotation(cid)
    assert db.get_category(cid)["rotation_enabled"] == 0
    db.toggle_category_rotation(cid)
    assert db.get_category(cid)["rotation_enabled"] == 1


def test_add_category_duplicate_name_raises(db: Database) -> None:
    db.add_category("History")
    with pytest.raises(sqlite3.IntegrityError):
        db.add_category("History")


def test_list_categories_includes_station_count(db: Database) -> None:
    cid = db.add_category("History")
    db.add_category("Comedy")
    fid1 = db.add_feed("https://a/rss", "Show A", None, False)
    fid2 = db.add_feed("https://b/rss", "Show B", None, False)
    db.set_feed_category(fid1, cid)
    db.set_feed_category(fid2, cid)
    counts = {c["name"]: c["station_count"] for c in db.list_categories()}
    assert counts["History"] == 2 and counts["Comedy"] == 0


def test_delete_category_unassigns_feeds_without_deleting_them(db: Database) -> None:
    cid = db.add_category("History")
    fid = db.add_feed("https://a/rss", "Show A", None, False)
    db.set_feed_category(fid, cid)
    db.delete_category(cid)
    feed = db.get_feed(fid)
    assert feed is not None and feed["category_id"] is None


def test_set_feed_category_invalid_id_raises(db: Database) -> None:
    fid = db.add_feed("https://a/rss", "Show A", None, False)
    with pytest.raises(sqlite3.IntegrityError):
        db.set_feed_category(fid, 999)


def test_rotation_feeds_excludes_rotation_disabled_category(db: Database) -> None:
    on_cat = db.add_category("History")
    off_cat = db.add_category("Comedy")
    db.toggle_category_rotation(off_cat)  # now disabled
    on_feed = db.add_feed("https://a/rss", "On Show", None, False)
    off_feed = db.add_feed("https://b/rss", "Off Show", None, False)
    uncategorized_feed = db.add_feed("https://c/rss", "Uncat Show", None, False)
    db.set_feed_category(on_feed, on_cat)
    db.set_feed_category(off_feed, off_cat)
    _ep(db, on_feed, 1)
    _ep(db, off_feed, 1)
    _ep(db, uncategorized_feed, 1)
    ids = {f["id"] for f in db.rotation_feeds_with_new()}
    assert on_feed in ids
    assert uncategorized_feed in ids
    assert off_feed not in ids


_OLD_PLAYBACK_COLUMN = ("    playback_mode TEXT NOT NULL DEFAULT 'in_order'\n"
                        "        CHECK (playback_mode IN ('in_order','random')),\n")


def _database_with_playback_mode(tmp_path, built_in: bool) -> Database:
    """A database from before random mode was retired, in either shape a live
    one can have: the column in the original CREATE TABLE, mid-table with
    commented columns after it, or added later by ALTER TABLE."""
    path = str(tmp_path / "old.db")
    with sqlite3.connect(path) as c:
        if built_in:
            anchor = "ON DELETE SET NULL,\n"
            at = SCHEMA.index(anchor, SCHEMA.index("CREATE TABLE IF NOT EXISTS feeds")) + len(anchor)
            c.executescript(SCHEMA[:at] + _OLD_PLAYBACK_COLUMN + SCHEMA[at:])
        else:
            c.executescript(SCHEMA)
            c.execute("ALTER TABLE feeds ADD COLUMN playback_mode TEXT NOT NULL"
                      " DEFAULT 'in_order' CHECK (playback_mode IN ('in_order','random'))")
        c.execute("INSERT INTO feeds (url, title, added_at, playback_mode)"
                  " VALUES ('https://x/rss', 'Shuffled', '2026-01-01T00:00:00Z', 'random')")
        c.execute("INSERT INTO episodes (feed_id, guid, title, audio_url, published_at)"
                  " VALUES (1, 'g1', 'Ep 1', 'https://cdn/1.mp3', '2026-01-01T00:00:00Z')")
    return Database(path)


@pytest.mark.parametrize("built_in", [True, False], ids=["create-table", "alter-table"])
def test_init_retires_random_playback_mode(tmp_path, built_in: bool) -> None:
    db = _database_with_playback_mode(tmp_path, built_in)

    db.init()
    db.init()  # and stays retired: nothing re-adds the column

    with db._conn() as c:
        assert "playback_mode" not in {r["name"] for r in c.execute("PRAGMA table_info(feeds)")}
    assert db.get_feed(1)["title"] == "Shuffled"
    assert db.oldest_new_for_feed(1)["guid"] == "g1"
    assert db.get_feed(db.add_feed("https://y/rss", "Next", None, False))["title"] == "Next"


def test_oldest_new_for_feed_skips_heard_episodes(db: Database) -> None:
    fid = db.add_feed("https://ex.com/rss", "Show", None, False)
    _ep(db, fid, 3)
    played = _ep(db, fid, 1)
    db.mark_queued(played, "u")
    db.mark_played(played, utcnow_iso())
    assert db.oldest_new_for_feed(fid)["guid"] == f"guid-{fid}-3"


# ── review ──────────────────────────────────────────────────────────
def _review_library(db: Database) -> tuple[int, int]:
    show = db.add_feed("https://x/show", "Show", None, False)
    news = db.add_feed("https://x/news", "News", None, True)
    db.insert_episode(show, "fresh", "Fresh", "https://x/a.mp3", "2026-11-01T00:00:00Z")
    db.insert_episode(show, "old", "Old", "https://x/b.mp3", "2020-01-01T00:00:00Z")
    db.insert_episode(news, "n", "Headlines", "https://x/n.mp3", "2026-11-02T00:00:00Z")
    return show, news


def _by_guid(db: Database, feed_id: int, guid: str):
    return db.find_episode_by_guid(feed_id, guid)


def test_review_column_added_to_an_existing_database(tmp_path) -> None:
    path = str(tmp_path / "old.db")
    db = Database(path)
    db.init()
    with db._conn() as c:
        c.execute("ALTER TABLE episodes DROP COLUMN review")
    db.init()
    with db._conn() as c:
        assert "review" in {r["name"] for r in c.execute("PRAGMA table_info(episodes)")}


def test_review_lists_leave_news_and_decided_rows_out(db) -> None:
    show, _ = _review_library(db)
    db.archive_episode(_by_guid(db, show, "old")["id"])
    assert db.review_counts() == {"rotation": 1, "recent": 1, "back_catalog": 1, "never": 0}
    assert [e["title"] for e in db.review_page("recent", 1, 25)] == ["Fresh"]
    db.review_episodes([_by_guid(db, show, "fresh")["id"]], "keep")
    assert db.review_counts()["recent"] == 0
    assert _by_guid(db, show, "fresh")["status"] == "new"


def test_rotation_view_lists_what_the_dj_can_pick(db) -> None:
    """In rotation counts what's left to hear: Up next included, archived and
    news left out, and a shelf taken out of rotation left out."""
    show, _ = _review_library(db)
    fresh, old = _by_guid(db, show, "fresh")["id"], _by_guid(db, show, "old")["id"]
    db.mark_queued(fresh, "uri")
    db.archive_episode(old)
    assert db.review_ids("rotation") == [fresh]
    assert db.review_ids("recent") == [fresh]   # undecided, though on the speaker
    shelf = db.add_category("Off air")
    db.set_feed_category(show, shelf)
    assert db.review_ids("rotation") == [fresh]
    db.toggle_category_rotation(shelf)
    assert db.review_ids("rotation") == []
    assert db.review_counts()["rotation"] == 0


def test_review_filters_by_show_and_title(db) -> None:
    show, news = _review_library(db)
    assert db.review_ids("recent", show, "res") == [_by_guid(db, show, "fresh")["id"]]
    assert db.review_ids("recent", show, "nope") == []
    assert db.review_ids("recent", news) == []


def test_never_play_batch_dates_by_publish_and_clears_playback_state(db) -> None:
    show, _ = _review_library(db)
    ep = _by_guid(db, show, "old")
    db.mark_failed(ep["id"], "2026-11-01T00:00:00Z", 5)
    db.mark_queued(ep["id"], "uri", "/data/a.mp3")
    db.revert_to_new(ep["id"])
    db.archive_episode(ep["id"])
    db.set_pinned(ep["id"], True)
    db.set_resume(ep["id"], 90)

    moved, paths = db.review_episodes([ep["id"]], "never")

    row = db.get_episode(ep["id"])
    assert (moved, paths) == ([ep["id"]], ["/data/a.mp3"])
    assert row["status"] == "played" and row["review"] == "pruned"
    assert row["played_at"] == row["published_at"]
    assert not row["pinned"] and row["resume_seconds"] is None and row["local_path"] is None
    assert row["failure_count"] == 0


def test_dismissals_stay_off_the_recently_played_list(db) -> None:
    show, _ = _review_library(db)
    fresh, old = _by_guid(db, show, "fresh")["id"], _by_guid(db, show, "old")["id"]
    db.mark_played(old, "2026-11-01T00:00:00Z")
    db.review_episodes([fresh], "never")
    db.mark_played(fresh, "2026-11-02T00:00:00Z", never=True)
    assert [e["id"] for e in db.recently_played()] == [old]


def test_review_batch_spans_sql_variable_chunks(db) -> None:
    show, _ = _review_library(db)
    seeds = [EpisodeSeed(f"g{i}", f"T{i}", f"https://x/{i}.mp3", "2026-01-01T00:00:00Z")
             for i in range(1200)]
    db.insert_episodes(show, seeds)
    moved, _ = db.review_episodes(db.review_ids("recent", show), "back_catalog")
    assert len(moved) == 1202
    assert db.review_counts(show)["back_catalog"] == 1202


def test_review_never_moves_queued_or_heard_rows(db) -> None:
    """A queued row leaves rotation only once DJ.review_episodes has taken it
    off the speaker; keeping one leaves it queued."""
    show, _ = _review_library(db)
    fresh, old = _by_guid(db, show, "fresh")["id"], _by_guid(db, show, "old")["id"]
    db.mark_queued(fresh, "uri")
    db.mark_played(old, "2026-11-01T00:00:00Z")
    for decision in ("back_catalog", "never"):
        assert db.review_episodes([fresh, old], decision) == ([], [])
    assert db.review_episodes([fresh, old], "keep") == ([fresh], [])
    assert db.get_episode(fresh)["status"] == "queued"
    assert db.get_episode(fresh)["review"] == "keep"
    assert db.get_episode(old)["played_at"] == "2026-11-01T00:00:00Z"


def test_never_play_can_be_taken_back(db) -> None:
    show, _ = _review_library(db)
    ep = _by_guid(db, show, "old")["id"]
    db.review_episodes([ep], "never")
    db.review_episodes([ep], "back_catalog")
    row = db.get_episode(ep)
    assert row["status"] == "archived" and row["played_at"] is None
    db.review_episodes([ep], "never")
    db.review_episodes([ep], "keep")
    row = db.get_episode(ep)
    assert row["status"] == "new" and row["review"] == "keep" and row["played_at"] is None


def test_decided_at_column_added_to_an_existing_database(tmp_path) -> None:
    path = str(tmp_path / "old.db")
    db = Database(path)
    db.init()
    with db._conn() as c:
        c.execute("ALTER TABLE episodes DROP COLUMN decided_at")
    db.init()
    with db._conn() as c:
        assert "decided_at" in {r["name"] for r in c.execute("PRAGMA table_info(episodes)")}


def _decided(db: Database, episode_id: int) -> str | None:
    return db.get_episode(episode_id)["decided_at"]


def test_decisions_that_leave_rotation_are_dated_now(db) -> None:
    """decided_at is what a phone's sync selects on and reports: played_at is
    the publish date on a Never play, and NULL on an archive."""
    show, _ = _review_library(db)
    fresh, old = _by_guid(db, show, "fresh")["id"], _by_guid(db, show, "old")["id"]
    before = utcnow_iso()
    db.review_episodes([fresh], "never")
    db.review_episodes([old], "back_catalog")
    assert _decided(db, fresh) >= before and _decided(db, old) >= before
    assert db.get_episode(fresh)["played_at"] == "2026-11-01T00:00:00Z"  # unchanged


def test_unrelease_is_dated(db) -> None:
    show, _ = _review_library(db)
    fresh = _by_guid(db, show, "fresh")["id"]
    before = utcnow_iso()
    assert db.unrelease_episode(fresh)
    assert _decided(db, fresh) >= before


def test_the_add_station_cut_and_prunes_are_not_dated(db) -> None:
    """The cut made when a station is added never reached the phone, and a
    prune is where the batches big enough to flood a sync are."""
    show, _ = _review_library(db)
    old = _by_guid(db, show, "old")["id"]
    db.set_rotation_depth(show, 1)
    assert db.get_episode(old)["status"] == "archived" and _decided(db, old) is None
    db.review_episodes([old], "never")
    assert db.get_episode(old)["review"] == "pruned" and _decided(db, old) is None
    db.review_episodes([old], "back_catalog")  # undoing a prune isn't a decision
    assert _decided(db, old) is None


def test_a_recut_and_a_skipped_title_are_dated(db) -> None:
    """Both take episodes out of a rotation feed the phone already has."""
    show, _ = _review_library(db)
    fresh, old = _by_guid(db, show, "fresh")["id"], _by_guid(db, show, "old")["id"]
    db.set_rotation_depth(show, 1, decided=True)
    assert db.get_episode(old)["status"] == "archived" and _decided(db, old) is not None
    db.set_rotation_depth(show, None, decided=True)   # back in rotation: cleared
    assert db.get_episode(old)["status"] == "new" and _decided(db, old) is None
    db.set_feed_skip_titles(show, ["Fresh"])
    assert db.get_episode(fresh)["status"] == "archived" and _decided(db, fresh) is not None


def test_every_way_back_clears_decided_at(db) -> None:
    show, _ = _review_library(db)
    fresh, old = _by_guid(db, show, "fresh")["id"], _by_guid(db, show, "old")["id"]
    undo = [
        lambda: db.review_episodes([fresh], "keep"),
        lambda: db.release_episode(fresh),
        lambda: db.release_episodes([fresh]),
        lambda: db.unarchive_feed(show),
    ]
    for back in undo:
        db.unrelease_episode(fresh)
        back()
        assert db.get_episode(fresh)["status"] == "new" and _decided(db, fresh) is None
    db.review_episodes([old], "never")
    assert db.mark_unheard(old)
    assert _decided(db, old) is None
    db.review_episodes([old], "never")
    db.mark_played(old, "2026-11-03T00:00:00Z")  # heard after all
    assert _decided(db, old) is None


def test_episodes_played_since_reports_decisions_by_when_they_were_made(db) -> None:
    show, _ = _review_library(db)
    fresh, old = _by_guid(db, show, "fresh")["id"], _by_guid(db, show, "old")["id"]
    db.insert_episode(show, "heard", "Heard", "https://x/c.mp3", "2020-01-01T00:00:00Z")
    heard = _by_guid(db, show, "heard")["id"]
    db.mark_played(heard, "2026-11-05T00:00:00Z")
    db.review_episodes([fresh], "never")
    db.unrelease_episode(old)
    with db._conn() as c:  # pin the decision times so the order is known
        c.execute("UPDATE episodes SET decided_at='2026-11-06T00:00:00Z' WHERE id=?", (fresh,))
        c.execute("UPDATE episodes SET decided_at='2026-11-04T00:00:00Z' WHERE id=?", (old,))
    rows = db.episodes_played_since("2026-11-04T00:00:00Z")
    assert [(r["id"], r["reported_at"]) for r in rows] == [
        (old, "2026-11-04T00:00:00Z"), (heard, "2026-11-05T00:00:00Z"),
        (fresh, "2026-11-06T00:00:00Z")]
    assert [r["id"] for r in db.episodes_played_since("2026-11-05T00:00:01Z")] == [fresh]


def test_review_shows_count_decisions_and_drop_undone_ones(db) -> None:
    show, news = _review_library(db)
    fresh, old = _by_guid(db, show, "fresh")["id"], _by_guid(db, show, "old")["id"]
    # an archive nobody chose isn't a skip, and news doesn't count at all
    db.archive_episode(fresh)
    db.review_episodes([_by_guid(db, news, "n")["id"]], "never")
    assert db.review_shows() == []

    db.review_episodes([old], "never")   # still in rotation: a verdict
    row = db.review_shows()[0]
    assert (row["heard"], row["kept"], row["back_catalog"], row["never"]) == (0, 0, 0, 1)

    # replayed to the end: a listen, not a dismissal
    db.mark_played(old, "2026-11-03T00:00:00Z")
    row = db.review_shows()[0]
    assert (row["heard"], row["never"]) == (1, 0)


def test_clearing_out_the_back_catalog_is_not_a_skip(db) -> None:
    show, _ = _review_library(db)
    old = _by_guid(db, show, "old")["id"]
    db.archive_episode(old)
    db.review_episodes([old], "never")
    assert db.get_episode(old)["review"] == "pruned"
    assert db.review_counts()["never"] == 1
    assert db.review_shows() == []
    # taking it back restores it as undecided, not as a choice to shelve it
    db.review_episodes([old], "back_catalog")
    row = db.get_episode(old)
    assert row["status"] == "archived" and row["review"] is None


def test_review_leaves_turned_off_shows_out(db) -> None:
    show, _ = _review_library(db)
    fresh, old = _by_guid(db, show, "fresh")["id"], _by_guid(db, show, "old")["id"]
    db.review_episodes([fresh], "never")
    db.archive_episode(old)
    db.toggle_feed(show)
    assert db.review_counts() == {"rotation": 0, "recent": 0, "back_catalog": 0, "never": 0}
    assert db.review_ids("back_catalog") == []
    assert db.review_page("never", 1, 25) == []
    assert db.review_shows() == []
    db.toggle_feed(show)
    assert db.review_counts()["never"] == 1


def test_review_lists_a_named_shows_archive_whatever_the_show_is(db) -> None:
    """A news or turned-off station's sheet links here to add from its
    archive: its only bulk path. Across the library those shows stay out,
    and a named one still has nothing in rotation or waiting."""
    show, news = _review_library(db)
    fresh, old = _by_guid(db, show, "fresh")["id"], _by_guid(db, show, "old")["id"]
    db.review_episodes([fresh], "never")
    db.archive_episode(old)
    db.toggle_feed(show)
    assert db.review_counts(show) == {"rotation": 0, "recent": 0, "back_catalog": 1, "never": 1}
    assert db.review_ids("back_catalog", show) == [old]
    assert [e["id"] for e in db.review_page("never", 1, 25, show)] == [fresh]
    headline = _by_guid(db, news, "n")["id"]
    db.archive_episode(headline)
    assert db.review_ids("back_catalog", news) == [headline]
    assert db.review_ids("back_catalog") == []           # across the library: neither
    assert db.review_counts(news)["recent"] == 0         # news is never waiting


def test_explicit_moves_record_a_decision(db) -> None:
    show, _ = _review_library(db)
    fresh, old = _by_guid(db, show, "fresh")["id"], _by_guid(db, show, "old")["id"]
    assert db.unrelease_episode(fresh)
    assert db.get_episode(fresh)["review"] == "back_catalog"
    assert db.release_episode(fresh)
    assert db.get_episode(fresh)["review"] == "keep"
    db.archive_episode(old)
    assert db.release_episodes([old]) == 1
    assert db.get_episode(old)["review"] == "keep"
    db.archive_episode(old)
    db.unarchive_feed(show)
    assert db.get_episode(old)["status"] == "new"
    assert db.review_counts()["recent"] == 0


# ── skipped titles ──────────────────────────────────────────────────
def _skip_feed(db: Database) -> int:
    return db.add_feed("https://x/sysk", "SYSK", None, False)


def _titled(db: Database, feed_id: int, title: str) -> int:
    db.insert_episode(feed_id, title, title, f"https://x/{title}.mp3", "2026-11-01T00:00:00Z")
    return db.find_episode_by_guid(feed_id, title)["id"]


def test_skip_titles_column_added_to_an_existing_database(tmp_path) -> None:
    db = Database(str(tmp_path / "old.db"))
    db.init()
    with db._conn() as c:
        c.execute("ALTER TABLE feeds DROP COLUMN skip_titles")
    db.init()
    with db._conn() as c:
        assert "skip_titles" in {r["name"] for r in c.execute("PRAGMA table_info(feeds)")}


def test_skipped_titles_arrive_in_the_back_catalog(db) -> None:
    feed = _skip_feed(db)
    db.set_feed_skip_titles(feed, ["Selects", "Short Stuff"])
    assert db.get_episode(_titled(db, feed, "SELECTS: Salem"))["status"] == "archived"
    assert db.get_episode(_titled(db, feed, "Short Stuff: Balloons"))["status"] == "archived"
    assert db.get_episode(_titled(db, feed, "How Selects Work"))["status"] == "new"


def test_another_show_is_not_skipped(db) -> None:
    feed, other = _skip_feed(db), db.add_feed("https://x/o", "Other", None, False)
    db.set_feed_skip_titles(feed, ["Selects"])
    assert db.get_episode(_titled(db, other, "Selects: Salem"))["status"] == "new"


def test_setting_skips_applies_to_waiting_episodes_only(db) -> None:
    feed = _skip_feed(db)
    waiting = _titled(db, feed, "Selects: Waiting")
    staged = _titled(db, feed, "Selects: Staged")
    heard = _titled(db, feed, "Selects: Heard")
    kept = _titled(db, feed, "Selects: Kept")
    regular = _titled(db, feed, "Regular")
    db.mark_queued(staged, "uri")
    db.mark_played(heard, "2026-11-02T00:00:00Z")
    db.review_episodes([kept], "keep")

    assert db.set_feed_skip_titles(feed, ["Selects"]) == 1

    assert db.get_episode(waiting)["status"] == "archived"
    assert db.get_episode(waiting)["review"] is None   # not a verdict on the show
    assert db.get_episode(staged)["status"] == "queued"
    assert db.get_episode(heard)["status"] == "played"
    assert db.get_episode(kept)["status"] == "new"
    assert db.get_episode(regular)["status"] == "new"


def test_a_released_episode_survives_the_next_refresh(db) -> None:
    feed = _skip_feed(db)
    db.set_feed_skip_titles(feed, ["Selects"])
    ep = _titled(db, feed, "Selects: Salem")
    assert db.release_episode(ep)
    _titled(db, feed, "Selects: Salem")   # the feed offers every episode again
    assert db.get_episode(ep)["status"] == "new"


def test_skip_titles_are_normalized_and_clearable(db) -> None:
    feed = _skip_feed(db)
    db.set_feed_skip_titles(feed, [" Selects ", "", "Selects", "Short Stuff"])
    assert db.get_feed(feed)["skip_titles"] == "Selects\nShort Stuff"
    db.set_feed_skip_titles(feed, ["  "])
    assert db.get_feed(feed)["skip_titles"] is None
    assert db.get_episode(_titled(db, feed, "Selects: Salem"))["status"] == "new"


# ── station kind, chapters and the per-episode image ─────────────────
def _strip_book_columns(db: Database) -> None:
    """Rewind a database to before Series existed, carrying the validators a
    live feed would."""
    with db._conn() as c:
        c.execute("ALTER TABLE feeds DROP COLUMN kind")
        c.execute("ALTER TABLE episodes DROP COLUMN chapters_json")
        c.execute("ALTER TABLE episodes DROP COLUMN image_url")
        c.execute("UPDATE feeds SET etag='W/\"abc\"', last_modified='Mon, 01 Jan 2026'")


def _columns(db: Database, table: str) -> set[str]:
    with db._conn() as c:
        return {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}


def test_book_columns_added_to_an_existing_database(db: Database) -> None:
    fid = db.add_feed("https://x/rss", "Show", None, False)
    eid = _ep(db, fid, 1)
    _strip_book_columns(db)

    db.init()

    assert "kind" in _columns(db, "feeds")
    assert {"chapters_json", "image_url"} <= _columns(db, "episodes")
    # an existing Station is an ordinary one, and its rows are otherwise untouched
    assert db.get_feed(fid)["kind"] == "station"
    episode = db.get_episode(eid)
    assert episode["chapters_json"] is None and episode["image_url"] is None
    assert episode["status"] == "new"


def test_adding_chapters_clears_validators_once(db: Database) -> None:
    # An unchanged feed answers 304 and is never parsed, so without the clear
    # an existing Station would never get its Chapters.
    fid = db.add_feed("https://x/rss", "Show", None, False)
    _strip_book_columns(db)

    db.init()

    feed = db.get_feed(fid)
    assert feed["etag"] is None and feed["last_modified"] is None

    db.set_feed_validators(fid, 'W/"abc"', "Mon, 01 Jan 2026")
    db.init()

    feed = db.get_feed(fid)
    assert feed["etag"] == 'W/"abc"' and feed["last_modified"] == "Mon, 01 Jan 2026"


def test_review_leaves_a_series_out(db) -> None:
    """Counts, pages, select-all, the nav count, and the per-show tallies,
    across the library and with the Series asked for by name."""
    show, _ = _review_library(db)
    fresh, old = _by_guid(db, show, "fresh")["id"], _by_guid(db, show, "old")["id"]
    db.archive_episode(old)
    db.set_feed_kind(show, "series")
    none = {"rotation": 0, "recent": 0, "back_catalog": 0, "never": 0}
    assert db.review_counts() == none
    assert db.review_counts(show) == none
    assert db.review_pending() == 0
    assert db.review_page("rotation", 1, 25) == []
    assert db.review_page("back_catalog", 1, 25, show) == []
    assert db.review_ids("back_catalog", show) == []
    db.set_feed_kind(show, "station")
    db.review_episodes([fresh], "never")
    assert [r["id"] for r in db.review_shows()] == [show]
    db.set_feed_kind(show, "series")
    assert db.review_shows() == []


def test_mark_played_can_keep_a_place(db: Database) -> None:
    fid = db.add_feed("https://x/rss", "Saga", None, False)
    db.set_feed_kind(fid, "series")
    book = _ep(db, fid, 1)
    db.set_resume(book, 3600, "2026-12-30T10:00:00Z")

    db.mark_played(book, "2026-12-30T12:00:00Z", never=True, keep_place=True)

    row = db.get_episode(book)
    assert row["status"] == "played" and row["review"] == "never"
    assert row["resume_seconds"] == 3600
    assert row["resume_at"] == "2026-12-30T10:00:00Z"


def test_mark_failed_clears_an_episode_place_and_spares_a_book(db: Database) -> None:
    station = db.add_feed("https://x/s", "Show", None, False)
    ep = _ep(db, station, 1)
    db.set_resume(ep, 600, "2026-12-30T10:00:00Z")

    assert db.mark_failed(ep, "2026-12-30T11:00:00Z", 3) is False
    row = db.get_episode(ep)
    assert row["resume_seconds"] is None and row["failure_count"] == 1

    series = db.add_feed("https://books.example.lan/rss", "Saga", None, False)
    db.set_feed_kind(series, "series")
    book = _ep(db, series, 1)
    db.set_resume(book, 3600, "2026-12-30T10:00:00Z")

    for i in range(4):
        assert db.mark_failed(book, f"2026-12-30T11:0{i}:00Z", 3) is False
    brow = db.get_episode(book)
    assert brow["status"] == "new" and brow["failure_count"] == 0
    assert brow["resume_seconds"] == 3600 and brow["resume_at"] == "2026-12-30T10:00:00Z"


def test_review_mark_heard_keeps_a_books_place_and_clears_an_episodes(db: Database) -> None:
    station = db.add_feed("https://x/s", "Show", None, False)
    ep = _ep(db, station, 1)
    db.set_resume(ep, 600, "2026-12-30T10:00:00Z")
    series = db.add_feed("https://books.example.lan/rss", "Saga", None, False)
    db.set_feed_kind(series, "series")
    book = _ep(db, series, 1)
    db.set_resume(book, 7200, "2026-12-30T10:00:00Z")

    db.review_episodes([ep, book], "never")

    assert db.get_episode(ep)["status"] == "played"
    assert db.get_episode(ep)["resume_seconds"] is None
    brow = db.get_episode(book)
    assert brow["status"] == "played" and brow["review"] == "never"
    assert brow["resume_seconds"] == 7200 and brow["resume_at"] == "2026-12-30T10:00:00Z"


def test_init_adds_partial_resume_index_idempotently(db: Database) -> None:
    with db._conn() as c:
        c.execute("DROP INDEX IF EXISTS idx_episodes_resume")
    db.init()
    db.init()
    with db._conn() as c:
        idx = c.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_episodes_resume'"
        ).fetchone()
    assert idx is not None and "WHERE resume_seconds IS NOT NULL" in idx["sql"]


