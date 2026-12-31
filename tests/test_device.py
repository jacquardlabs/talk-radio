"""Tests for the device sync API (/device/*)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

import audio
import device
from config import Config
from db import Database
from dj import DJ
from fake_player import FakeSonosPlayer
from web import create_app


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(audio, "resolve_audio_url", lambda url, ua: url)
    cfg = Config.from_env({"DATA_DIR": str(tmp_path)})
    db = Database(cfg.db_path)
    db.init()
    player = FakeSonosPlayer()
    dj = DJ(db, cfg, lambda: player)
    app = create_app(db, dj, cfg)
    app.config["TESTING"] = True
    return app.test_client(), db, dj, player


def make_feed(db: Database, name: str, count: int = 2,
              duration: int | None = 1800, is_news: bool = False,
              kind: str = "station") -> int:
    fid = db.add_feed(f"https://{name}/rss", name, None, is_news)
    if kind != "station":
        db.set_feed_kind(fid, kind)
    for i in range(1, count + 1):
        db.insert_episode(
            fid, f"{name}-{i}", f"{name} {i}",
            f"https://cdn/{name}/{i}.mp3",
            f"2026-09-0{min(i, 9)}T00:00:00Z",
            duration_seconds=duration,
        )
    return fid


def current_episode(db: Database, player: FakeSonosPlayer):
    uri = player.queue[player.index]["uri"]
    return next(e for e in db.episodes_with_status("queued") if e["play_uri"] == uri)


def next_queued_episode(db: Database, player: FakeSonosPlayer):
    uri = player.queue[player.index + 1]["uri"]
    return next(e for e in db.episodes_with_status("queued") if e["play_uri"] == uri)


def _off_air_with_two_new(db: Database, dj: DJ):
    make_feed(db, "showa", 15)
    dj.start()
    dj.stop_off_air()
    db.set_resume(db.up_next_order()[0], 100, "2026-09-08T10:00:00Z")
    return db.episodes_with_status("new")[:2]


def _paused_on_air(db: Database, dj: DJ, player: FakeSonosPlayer):
    make_feed(db, "showa", 4, duration=3600)
    dj.start()
    player.listen(600)
    dj.tick()
    assert dj.pause() is None
    return current_episode(db, player)


def _rep(ep_id: int, position: int, event: str = "progress",
         at: str | None = None, duration: int | None = None) -> dict:
    body: dict = {"episode_id": ep_id, "position": position, "event": event}
    if at is not None:
        body["at"] = at
    if duration is not None:
        body["duration"] = duration
    return body


# ── single report backwards compatibility & ported listen-ordering ────
def test_single_report_without_at_behaves_as_today(env) -> None:
    c, db, dj, _ = env
    make_feed(db, "showa", 1)
    ep = db.episodes_with_status("new")[0]
    resp = c.post("/device/report", json=_rep(ep["id"], 300, "progress"))
    assert resp.status_code == 200
    assert resp.get_json() == {"ok": True, "error": None}
    row = db.get_episode(ep["id"])
    assert row["resume_seconds"] == 300 and row["resume_at"] is not None


def test_report_progress_sets_resume_and_leads_up_next(env) -> None:
    c, db, dj, _ = env
    make_feed(db, "showa", 1)
    ep = db.episodes_with_status("new")[0]
    resp = c.post("/device/report",
                  json=_rep(ep["id"], 300, "progress", "2026-09-08T11:00:00Z"))
    assert resp.status_code == 200
    row = db.get_episode(ep["id"])
    assert row["resume_seconds"] == 300
    assert row["resume_at"] == "2026-09-08T11:00:00Z"
    assert db.up_next_order()[0] == ep["id"]
    assert row["status"] == "queued" and row["pinned"] == 1


def test_latest_listen_in_batch_leads_up_next_whatever_the_upload_order(env) -> None:
    c, db, dj, _ = env
    make_feed(db, "showa", 2)
    older, newer = db.episodes_with_status("new")
    resp = c.post("/device/report", json={"reports": [
        _rep(newer["id"], 200, "progress", "2026-09-08T12:00:00Z"),
        _rep(older["id"], 100, "progress", "2026-09-08T11:00:00Z"),
    ]})
    assert resp.status_code == 200
    assert resp.get_json() == {"ok": True, "error": None, "failed": []}
    assert db.up_next_order()[:2] == [newer["id"], older["id"]]


def test_device_listen_on_air_keeps_only_the_place(env) -> None:
    c, db, dj, _ = env
    make_feed(db, "showa", 15)
    make_feed(db, "showb", 15)
    dj.start()
    before = db.up_next_order()
    ep = db.episodes_with_status("new")[0]
    c.post("/device/report", json=_rep(ep["id"], 300, "progress", "2026-09-08T11:00:00Z"))
    assert db.get_episode(ep["id"])["resume_seconds"] == 300
    assert ep["id"] not in db.up_next_order()[:1]
    assert db.up_next_order() == before


def test_device_then_browser_picks_up_where_device_left_off(env) -> None:
    c, db, dj, _ = env
    make_feed(db, "showa", 15)
    dj.start()
    dj.stop_off_air()
    head_id = db.up_next_order()[0]
    db.set_resume(head_id, 100, "2026-09-08T10:00:00Z")
    elsewhere = db.episodes_with_status("new")[0]
    c.post("/device/report",
           json=_rep(elsewhere["id"], 754, "progress", "2026-09-08T11:00:00Z"))
    head = dj.status()["up_next"][0]
    assert head["episode_id"] == elsewhere["id"] and head["resume"] == 754


def test_late_report_does_not_overwrite_a_newer_place(env) -> None:
    c, db, dj, _ = env
    p, _ = _off_air_with_two_new(db, dj)
    db.set_resume(p["id"], 3000, "2026-09-08T12:00:00Z")
    c.post("/device/report",
           json=_rep(p["id"], 2400, "progress", "2026-09-08T11:00:00Z"))
    assert db.get_episode(p["id"])["resume_seconds"] == 3000


def test_late_listen_does_not_take_the_head_from_a_newer_one(env) -> None:
    c, db, dj, _ = env
    p, q = _off_air_with_two_new(db, dj)
    c.post("/device/report",
           json=_rep(p["id"], 3000, "progress", "2026-09-08T12:00:00Z"))
    c.post("/device/report",
           json=_rep(q["id"], 600, "progress", "2026-09-08T11:00:00Z"))
    assert db.up_next_order()[0] == p["id"]
    assert db.get_episode(q["id"])["resume_seconds"] == 600


def test_newer_listen_takes_the_place_and_the_head(env) -> None:
    c, db, dj, _ = env
    p, q = _off_air_with_two_new(db, dj)
    c.post("/device/report",
           json=_rep(p["id"], 3000, "progress", "2026-09-08T11:00:00Z"))
    c.post("/device/report", json={"reports": [
        _rep(p["id"], 3300, "progress", "2026-09-08T12:00:00Z"),
        _rep(q["id"], 600, "progress", "2026-09-08T12:00:01Z"),
    ]})
    assert db.get_episode(p["id"])["resume_seconds"] == 3300
    assert db.up_next_order()[:2] == [q["id"], p["id"]]


def test_ended_on_queued_episode_drops_it_from_sonos_and_up_next(env) -> None:
    c, db, dj, player = env
    make_feed(db, "showa", 3)
    dj.start()
    target = next_queued_episode(db, player)
    play_uri = target["play_uri"]
    c.post("/device/report",
           json=_rep(target["id"], 1790, "ended", "2026-09-08T11:00:00Z"))
    after = db.get_episode(target["id"])
    assert after["status"] == "played" and after["review"] is None
    assert all(t["uri"] != play_uri for t in player.queue)
    assert target["id"] not in db.up_next_order()


@pytest.mark.parametrize("on_air", [False, True], ids=["off-air", "on-air"])
def test_batch_of_finished_episodes_leaves_up_next_as_heard(env, on_air) -> None:
    c, db, dj, player = env
    make_feed(db, "showa", 8)
    make_feed(db, "showb", 8)
    dj.start()
    if not on_air:
        dj.stop_off_air()
    order = db.up_next_order()
    heard = order[1:4]
    resp = c.post("/device/report", json={"reports": [
        _rep(i, 1790, "ended", f"2026-09-08T1{n}:00:00Z")
        for n, i in enumerate(heard)
    ]})
    assert resp.get_json() == {"ok": True, "error": None, "failed": []}
    for i in heard:
        row = db.get_episode(i)
        assert (row["status"], row["review"]) == ("played", None)
        assert i not in db.up_next_order()
    listed = [e["episode_id"] for e in dj.status()["up_next"]]
    assert not set(heard) & set(listed)


def test_ended_ignores_the_episode_playing_on_speakers(env) -> None:
    c, db, dj, player = env
    make_feed(db, "showa", 2)
    dj.start()
    player.listen(600)
    dj.tick()
    on_air = current_episode(db, player)
    c.post("/device/report",
           json=_rep(on_air["id"], 1790, "ended", "2026-09-08T11:00:00Z"))
    assert db.get_episode(on_air["id"])["status"] == "queued"
    assert player.seeks == []


def test_device_jump_moves_the_paused_speakers(env) -> None:
    c, db, dj, player = env
    on_air = _paused_on_air(db, dj, player)
    db.set_resume(on_air["id"], 600, "2026-09-08T10:00:00Z")
    c.post("/device/report",
           json=_rep(on_air["id"], 2400, "progress", "2026-09-08T11:00:00Z"))
    assert player.seeks[-1:] == [2400]
    assert dj.status()["now_playing"]["position"] == 2400
    assert db.get_episode(on_air["id"])["status"] == "queued"


def test_older_device_place_does_not_move_the_paused_speakers(env) -> None:
    c, db, dj, player = env
    on_air = _paused_on_air(db, dj, player)
    db.set_resume(on_air["id"], 600, "2026-09-08T11:00:00Z")
    c.post("/device/report",
           json=_rep(on_air["id"], 2400, "progress", "2026-09-08T10:00:00Z"))
    assert player.seeks == []


# ── timestamp normalization, clamping, and sorting ────────────────────
def test_future_timestamp_clamped_and_future_batch_keeps_order(env) -> None:
    c, db, dj, _ = env
    make_feed(db, "showa", 1)
    ep = db.episodes_with_status("new")[0]
    future = datetime.now(timezone.utc) + timedelta(days=365)
    before = datetime.now(timezone.utc).replace(microsecond=0)

    c.post("/device/report", json=_rep(
        ep["id"], 500, "progress", future.strftime("%Y-%m-%dT%H:%M:%SZ")))
    after = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(seconds=1)
    stored = datetime.strptime(db.get_episode(ep["id"])["resume_at"],
                               "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    assert before <= stored <= after

    # Two future-dated progress reports in one batch, second 1s later: second wins.
    t1 = (future + timedelta(seconds=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    t2 = (future + timedelta(seconds=11)).strftime("%Y-%m-%dT%H:%M:%SZ")
    c.post("/device/report", json={"reports": [
        _rep(ep["id"], 900, "progress", t2),
        _rep(ep["id"], 700, "progress", t1),
    ]})
    assert db.get_episode(ep["id"])["resume_seconds"] == 900


@pytest.mark.parametrize("raw,expected", [
    ("2026-09-08T11:00:05.789Z", "2026-09-08T11:00:05Z"),
    ("2026-09-08T11:00:05+00:00", "2026-09-08T11:00:05Z"),
    ("2026-09-08T06:00:05.123-05:00", "2026-09-08T11:00:05Z"),
])
def test_timestamps_with_fractional_seconds_or_offsets_normalize_to_z(
        env, raw, expected) -> None:
    c, db, _, _ = env
    make_feed(db, "showa", 1)
    ep = db.episodes_with_status("new")[0]
    resp = c.post("/device/report", json=_rep(ep["id"], 120, "progress", raw))
    assert resp.status_code == 200
    assert db.get_episode(ep["id"])["resume_at"] == expected


# ── staleness, replay idempotency, and new events ─────────────────────
def test_stale_skip_is_dropped_off_air_and_on_paused_speakers_and_after_finish(
        env) -> None:
    c, db, dj, player = env
    make_feed(db, "showa", 3)
    eps = db.episodes_with_status("new")
    # Off air: Place stamped 11:00, skip stamped 10:00 -> dropped.
    db.set_resume(eps[0]["id"], 600, "2026-09-08T11:00:00Z")
    c.post("/device/report",
           json=_rep(eps[0]["id"], 600, "skip", "2026-09-08T10:00:00Z"))
    row0 = db.get_episode(eps[0]["id"])
    assert row0["status"] == "new" and row0["resume_seconds"] == 600

    # Finished at 11:30 on speakers, skip stamped 10:00 -> Heard as listen, played_at intact.
    db.mark_played(eps[1]["id"], "2026-09-08T11:30:00Z", never=False)
    c.post("/device/report",
           json=_rep(eps[1]["id"], 400, "skip", "2026-09-08T10:00:00Z"))
    row1 = db.get_episode(eps[1]["id"])
    assert (row1["status"], row1["review"], row1["played_at"]) == (
        "played", None, "2026-09-08T11:30:00Z")

    # Paused on speakers since 11:00, skip stamped 10:00 -> dropped.
    dj.start()
    player.listen(500)
    dj.tick()
    dj.pause()
    on_air = current_episode(db, player)
    db.set_resume(on_air["id"], 500, "2026-09-08T11:00:00Z")
    c.post("/device/report",
           json=_rep(on_air["id"], 500, "skip", "2026-09-08T10:00:00Z"))
    assert db.get_episode(on_air["id"])["status"] == "queued"
    assert on_air["play_uri"] in player.queue_uris()


def test_heard_and_start_over_on_paused_speakers(env) -> None:
    c, db, dj, player = env
    on_air = _paused_on_air(db, dj, player)
    db.set_resume(on_air["id"], 600, "2026-09-08T10:00:00Z")

    # start_over seeks paused speaker to 0 and keeps the slot.
    resp = c.post("/device/report",
                  json=_rep(on_air["id"], 0, "start_over", "2026-09-08T11:00:00Z"))
    assert resp.status_code == 200
    assert player.seeks[-1:] == [0] and player.position == 0
    assert db.get_episode(on_air["id"])["status"] == "queued"
    assert db.get_episode(on_air["id"])["resume_seconds"] is None
    assert on_air["play_uri"] in player.queue_uris()

    # heard retires it without starting playback.
    resp = c.post("/device/report",
                  json=_rep(on_air["id"], 0, "heard", "2026-09-08T12:00:00Z"))
    assert resp.status_code == 200
    row = db.get_episode(on_air["id"])
    assert row["status"] == "played" and row["review"] == "never"
    assert on_air["play_uri"] not in player.queue_uris()
    assert player.state != "PLAYING"


def test_heard_ignores_episode_playing_on_speakers(env) -> None:
    c, db, dj, player = env
    make_feed(db, "showa", 2)
    dj.start()
    player.listen(300)
    dj.tick()
    on_air = current_episode(db, player)
    c.post("/device/report",
           json=_rep(on_air["id"], 300, "heard", "2026-09-08T12:00:00Z"))
    assert db.get_episode(on_air["id"])["status"] == "queued"


def test_replaying_a_batch_twice_is_idempotent(env) -> None:
    c, db, dj, _ = env
    make_feed(db, "showa", 3)
    a, b, d = (e["id"] for e in db.episodes_with_status("new"))
    batch = {"reports": [
        _rep(a, 500, "progress", "2026-09-08T10:00:00Z"),
        _rep(a, 1800, "ended", "2026-09-08T10:30:00Z"),
        _rep(b, 400, "progress", "2026-09-08T11:00:00Z"),
        _rep(d, 200, "skip", "2026-09-08T11:05:00Z"),
    ]}
    assert c.post("/device/report", json=batch).get_json()["failed"] == []
    snap = (
        [(i, db.get_episode(i)["status"], db.get_episode(i)["resume_seconds"],
          db.get_episode(i)["resume_at"], db.get_episode(i)["played_at"])
         for i in (a, b, d)],
        db.up_next_order(),
    )
    assert c.post("/device/report", json=batch).get_json()["failed"] == []
    snap2 = (
        [(i, db.get_episode(i)["status"], db.get_episode(i)["resume_seconds"],
          db.get_episode(i)["resume_at"], db.get_episode(i)["played_at"])
         for i in (a, b, d)],
        db.up_next_order(),
    )
    assert snap2 == snap


def test_progress_trailing_its_own_ended_does_not_bank_a_place(env) -> None:
    c, db, _, _ = env
    make_feed(db, "showa", 1)
    ep = db.episodes_with_status("new")[0]["id"]
    c.post("/device/report", json=_rep(ep, 1800, "ended", "2026-09-08T12:00:00Z"))
    c.post("/device/report", json=_rep(ep, 1795, "progress", "2026-09-08T12:00:00Z"))
    c.post("/device/report", json=_rep(ep, 1790, "progress", "2026-09-08T11:59:59Z"))
    row = db.get_episode(ep)
    assert row["status"] == "played" and row["resume_seconds"] is None


def test_archived_and_heard_listens_bank_place_without_leading_and_ended_marks_heard(
        env) -> None:
    c, db, dj, _ = env
    make_feed(db, "showa", 3)
    eps = db.episodes_with_status("new")
    head, arch, heard = eps[0]["id"], eps[1]["id"], eps[2]["id"]
    db.set_up_next([head])
    db.archive_episode(arch)
    db.mark_played(heard, "2026-09-08T09:00:00Z")

    c.post("/device/report", json=_rep(arch, 600, "progress", "2026-09-08T11:00:00Z"))
    row_a = db.get_episode(arch)
    assert row_a["status"] == "archived" and row_a["resume_seconds"] == 600
    assert db.up_next_order() == [head]

    c.post("/device/report", json=_rep(heard, 900, "progress", "2026-09-08T11:05:00Z"))
    row_h = db.get_episode(heard)
    assert row_h["status"] == "played" and row_h["resume_seconds"] == 900
    assert db.up_next_order() == [head]

    c.post("/device/report", json=_rep(arch, 1800, "ended", "2026-09-08T12:00:00Z"))
    row_a2 = db.get_episode(arch)
    assert row_a2["status"] == "played" and row_a2["review"] is None
    assert row_a2["resume_seconds"] is None


def test_heard_and_start_over_on_a_book(env) -> None:
    c, db, _, _ = env
    fid = make_feed(db, "saga", 1, duration=72_000, kind="series")
    book = db.episodes_for_feed(fid)[0]["id"]
    db.set_resume(book, 3600, "2026-09-08T11:00:00Z")

    c.post("/device/report", json=_rep(book, 3600, "heard", "2026-09-08T11:30:00Z"))
    row = db.get_episode(book)
    assert row["status"] == "played" and row["resume_seconds"] == 3600

    # start_over older than banked Place is dropped.
    c.post("/device/report", json=_rep(book, 0, "start_over", "2026-09-08T10:00:00Z"))
    assert db.get_episode(book)["resume_seconds"] == 3600

    # Newer start_over clears Place.
    c.post("/device/report", json=_rep(book, 0, "start_over", "2026-09-08T12:00:00Z"))
    assert db.get_episode(book)["resume_seconds"] is None


def test_duration_fills_unknown_and_never_overwrites_known(env) -> None:
    c, db, _, _ = env
    fid = make_feed(db, "nolen", 1, duration=None)
    ep = db.episodes_for_feed(fid)[0]["id"]
    assert db.get_episode(ep)["duration_seconds"] is None

    c.post("/device/report",
           json=_rep(ep, 100, "progress", "2026-09-08T11:00:00Z", duration=3600))
    assert db.get_episode(ep)["duration_seconds"] == 3600

    c.post("/device/report",
           json=_rep(ep, 200, "progress", "2026-09-08T11:05:00Z", duration=9999))
    assert db.get_episode(ep)["duration_seconds"] == 3600


# ── validation, partial batch failure, and usage logging ──────────────
def test_batch_applies_valid_entries_and_reports_failed_indexes(env) -> None:
    c, db, _, _ = env
    make_feed(db, "showa", 1)
    ep = db.episodes_with_status("new")[0]["id"]
    resp = c.post("/device/report", json={"reports": [
        _rep(ep, 300, "progress", "2026-09-08T11:00:00Z"),
        _rep(9999, 100, "progress", "2026-09-08T11:01:00Z"),
    ]})
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["ok"] is True and body["error"] is None
    assert body["failed"] == [{"index": 1, "error": "no such episode"}]
    assert db.get_episode(ep)["resume_seconds"] == 300

    assert c.post("/device/report", data="not json",
                  content_type="application/json").status_code == 400
    assert c.post("/device/report", json={"reports": "nope"}).status_code == 400


@pytest.mark.parametrize("bad_at", ["yesterday", 1700000000, "2026-09-08T11:00:00"])
def test_invalid_at_is_rejected_without_touching_state_or_recent_listen(
        env, bad_at) -> None:
    c, db, dj, _ = env
    make_feed(db, "showa", 2)
    a, b = (e["id"] for e in db.episodes_with_status("new"))

    # Single report: 400, changes nothing including recent-listen entry.
    resp = c.post("/device/report", json=_rep(a, 500, "progress", bad_at))
    assert resp.status_code == 400
    assert resp.get_json()["ok"] is False
    assert db.get_episode(a)["resume_seconds"] is None
    assert db.kv_get(dj._RECENT_LISTEN_KEY) is None

    # In a batch: fails that entry and applies the rest.
    resp = c.post("/device/report", json={"reports": [
        _rep(a, 500, "progress", bad_at),
        _rep(b, 600, "progress", "2026-09-08T11:00:00Z"),
    ]})
    assert resp.status_code == 200
    body = resp.get_json()
    assert len(body["failed"]) == 1 and body["failed"][0]["index"] == 0
    assert db.get_episode(a)["resume_seconds"] is None
    assert db.get_episode(b)["resume_seconds"] == 600


def test_usage_counts_one_skip_inside_a_batch(env) -> None:
    c, db, _, _ = env
    make_feed(db, "showa", 3)
    a, b, d = (e["id"] for e in db.episodes_with_status("new"))
    c.post("/device/report", json={"reports": [
        _rep(a, 100, "progress", "2026-09-08T11:00:00Z"),
        _rep(b, 1800, "ended", "2026-09-08T11:10:00Z"),
        _rep(d, 200, "skip", "2026-09-08T11:15:00Z"),
    ]})
    rows = [r for r in db.usage_summary("2000-01-01T00:00:00Z")
            if "/device/" in r["action"]]
    assert [(r["action"], r["count"]) for r in rows] == [
        ("POST /device/report/skip", 1)]


# ── snapshot & DB-only feeds ──────────────────────────────────────────
def _raising_client(tmp_path):
    tmp_path.mkdir(parents=True, exist_ok=True)
    cfg = Config.from_env({"DATA_DIR": str(tmp_path)})
    db = Database(cfg.db_path)
    db.init()

    def boom():
        raise AssertionError("database-only route touched the speaker")

    dj = DJ(db, cfg, boom)
    app = create_app(db, dj, cfg)
    app.config["TESTING"] = True
    return app.test_client(), db, dj


def test_snapshot_off_air_lists_news_saved_places_and_series_without_sonos(
        tmp_path) -> None:
    from db import EpisodeSeed
    c, db, _ = _raising_client(tmp_path)
    show = make_feed(db, "showa", 3)
    eps = db.episodes_for_feed(show)
    saved1, saved2, heard = eps[2]["id"], eps[1]["id"], eps[0]["id"]
    db.set_up_next([saved1, saved2])
    db.set_resume(saved1, 420, "2026-09-08T10:00:00Z")
    db.mark_played(heard, "2026-09-08T09:00:00Z")
    db.set_resume(heard, 120, "2026-09-08T10:05:00Z")

    news_fid = make_feed(db, "news", 1, is_news=True)
    news_id = db.episodes_for_feed(news_fid)[0]["id"]

    series = db.add_feed("https://books.example.lan/saga/rss", "Saga", None, False)
    db.set_feed_kind(series, "series")
    db.insert_episodes(series, [
        EpisodeSeed("b2", "Book 2", "https://books.example.lan/saga/2.m4b",
                    "2026-01-02T00:00:00Z", duration_seconds=72_000,
                    chapters_json='[[0,"Intro"],[600,"Ch 1"]]',
                    image_url="https://books.example.lan/saga/2.jpg"),
        EpisodeSeed("b1", "Book 1", "https://books.example.lan/saga/1.m4b",
                    "2026-01-01T00:00:00Z", duration_seconds=54_000,
                    chapters_json='[[0,"Prologue"]]',
                    image_url="https://books.example.lan/saga/1.jpg"),
    ])
    b1 = next(e["id"] for e in db.episodes_for_feed(series) if e["guid"] == "b1")
    db.set_resume(b1, 3600, "2026-09-08T11:00:00Z")

    resp = c.get("/device/snapshot")
    assert resp.status_code == 200
    assert resp.headers.get("ETag")
    body = resp.get_json()
    assert body["ok"] is True and body["error"] is None
    assert body["speakers"] == {"state": "off", "episode_id": None}
    assert [e["id"] for e in body["up_next"]] == [news_id, saved1, saved2]
    assert body["up_next"][0]["is_news"] is True
    assert body["up_next"][1]["is_news"] is False
    assert body["up_next"][1]["audio_url"] == db.get_episode(saved1)["audio_url"]
    assert body["up_next"][1]["place"] == 420
    assert body["up_next"][1]["place_at"] == "2026-09-08T10:00:00Z"

    in_prog = {e["id"]: e for e in body["in_progress"]}
    assert set(in_prog) == {saved1, heard, b1}
    assert in_prog[heard]["status"] == "played" and in_prog[heard]["place"] == 120
    assert in_prog[b1]["place"] == 3600

    assert len(body["series"]) == 1
    s = body["series"][0]
    assert s["feed_id"] == series and s["title"] == "Saga"
    assert [b["title"] for b in s["books"]] == ["Book 1", "Book 2"]
    assert s["books"][0]["chapters"] == [[0, "Prologue"]]
    assert s["books"][0]["image"] == "https://books.example.lan/saga/1.jpg"
    assert s["books"][0]["duration"] == 54_000
    assert s["books"][0]["audio_url"] == "https://books.example.lan/saga/1.m4b"
    assert s["books"][0]["kind"] == "series"


def test_snapshot_etag_answers_304_until_state_changes(tmp_path) -> None:
    c, db, _ = _raising_client(tmp_path)
    fid = make_feed(db, "showa", 1)
    ep = db.episodes_for_feed(fid)[0]["id"]
    db.set_up_next([ep])

    r1 = c.get("/device/snapshot")
    assert r1.status_code == 200
    etag1 = r1.headers["ETag"]
    assert etag1.startswith('"') and etag1.endswith('"')

    r2 = c.get("/device/snapshot", headers={"If-None-Match": etag1})
    assert r2.status_code == 304 and r2.data == b""

    db.set_resume(ep, 612, "2026-09-08T12:00:00Z")
    r3 = c.get("/device/snapshot", headers={"If-None-Match": etag1})
    assert r3.status_code == 200
    assert r3.headers["ETag"] != etag1
    assert r3.get_json()["up_next"][0]["place"] == 612


def test_snapshot_reports_book_on_air_paused_and_held_outside_up_next(env) -> None:
    c, db, dj, player = env
    make_feed(db, "showa", 3)
    dj.start()
    dj.stop_off_air()
    saved = db.up_next_order()
    series = make_feed(db, "saga", 2, duration=72_000, kind="series")
    book = db.episodes_for_feed(series)[-1]["id"]
    db.set_resume(book, 3600)

    assert dj.play_episode(book, "now") is None
    body = c.get("/device/snapshot").get_json()
    assert body["speakers"] == {"state": "playing", "episode_id": book}
    assert book not in [e["id"] for e in body["up_next"]]
    assert [e["id"] for e in body["up_next"]] == saved

    dj.pause()
    body = c.get("/device/snapshot").get_json()
    assert body["speakers"] == {"state": "paused", "episode_id": book}

    player.reboot()
    dj.tick()
    body = c.get("/device/snapshot").get_json()
    assert body["speakers"] == {"state": "off", "episode_id": book}
    assert book not in [e["id"] for e in body["up_next"]]


def test_snapshot_reflects_browser_place_and_paused_speaker_place(env) -> None:
    c, db, dj, player = env
    # Browser place off air appears in snapshot.
    make_feed(db, "showa", 3)
    dj.start()
    dj.stop_off_air()
    head = db.up_next_order()[0]
    dj.report_from_device(head, 612, "progress")
    snap = c.get("/device/snapshot").get_json()
    assert snap["up_next"][0]["id"] == head and snap["up_next"][0]["place"] == 612

    # Paused speakers report paused state and banked place_at without polling Sonos.
    dj.start()
    player.listen(900)
    dj.tick()
    dj.pause()
    on_air = current_episode(db, player)
    banked_at = db.get_episode(on_air["id"])["resume_at"]
    dj.get_player = lambda: (_ for _ in ()).throw(AssertionError("touched speaker"))
    snap2 = c.get("/device/snapshot").get_json()
    assert snap2["speakers"] == {"state": "paused", "episode_id": on_air["id"]}
    in_prog = {e["id"]: e for e in snap2["in_progress"]}
    assert in_prog[on_air["id"]]["place"] == 900
    assert in_prog[on_air["id"]]["place_at"] == banked_at


def test_api_feeds_is_db_only_and_matches_api_status_stations(env, tmp_path) -> None:
    c, db, dj, _ = env
    s1 = make_feed(db, "showa", 2)
    s2 = make_feed(db, "saga", 2, kind="series")
    s3 = make_feed(db, "news", 1, is_news=True)
    db.toggle_feed(s1)  # disabled stations are included too

    from_feeds = c.get("/api/feeds").get_json()
    from_status = c.get("/api/status").get_json()
    assert set(from_feeds) == {"stations"}
    assert from_feeds["stations"] == from_status["stations"]
    assert {s["id"]: s["kind"] for s in from_feeds["stations"]} == {
        s1: "station", s2: "series", s3: "station",
    }

    # And /api/feeds never touches the speaker.
    c2, db2, _ = _raising_client(tmp_path / "dbonly")
    make_feed(db2, "showa", 1)
    r = c2.get("/api/feeds")
    assert r.status_code == 200 and len(r.get_json()["stations"]) == 1


# ── several picks & playing on from a paused speaker ──────────────────
def test_device_next_picks_count_episodes_in_order_and_caps_at_queue_depth(
        env) -> None:
    c, db, dj, _ = env
    make_feed(db, "showa", 15)
    make_feed(db, "showb", 15)

    resp = c.post("/device/next", json={"count": 3})
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["ok"] is True and body["error"] is None
    ids = [e["id"] for e in body["episodes"]]
    assert len(ids) == 3 and len(set(ids)) == 3
    assert db.up_next_order() == ids
    assert all(e["audio_url"].startswith("https://cdn/") for e in body["episodes"])

    # Requests larger than queue_ahead are capped at queue_ahead.
    cap = dj.cfg.queue_ahead
    body2 = c.post("/device/next", json={"count": cap + 10}).get_json()
    assert body2["ok"] is True and len(body2["episodes"]) == cap


def test_device_next_returns_fewer_when_rotation_runs_short_and_defaults_to_one(
        env) -> None:
    c, db, _, _ = env
    make_feed(db, "showa", 2)

    # Default count (no count / empty body) returns 1 pick.
    b1 = c.post("/device/next", json={}).get_json()
    assert b1["ok"] is True and len(b1["episodes"]) == 1

    # Asking for 3 with 1 left returns that 1.
    b2 = c.post("/device/next", json={"count": 3}).get_json()
    assert b2["ok"] is True and len(b2["episodes"]) == 1
    assert b2["episodes"][0]["id"] != b1["episodes"][0]["id"]

    # Nothing left returns ok: false.
    b3 = c.post("/device/next", json={"count": 3}).get_json()
    assert b3["ok"] is False and b3["error"]


def test_device_next_refuses_playing_and_returns_remaining_when_paused(
        env) -> None:
    c, db, dj, player = env
    make_feed(db, "showa", 3)
    dj.start()
    dj.tick()
    a, b, d = db.up_next_order()

    # Speakers playing: refused.
    playing = c.post("/device/next", json={"count": 3}).get_json()
    assert playing["ok"] is False
    assert playing["error"] == "The speakers have the station"

    # Speakers paused on A with B and D staged: returns B and D, picks nothing new.
    dj.pause()
    order_before = db.up_next_order()
    queue_before = player.queue_uris()
    paused = c.post("/device/next", json={"count": 3}).get_json()
    assert paused["ok"] is True and paused["error"] is None
    assert [e["id"] for e in paused["episodes"]] == [b, d]
    assert db.up_next_order() == order_before
    assert player.queue_uris() == queue_before


def test_device_next_while_paused_on_book_returns_saved_up_next(env) -> None:
    c, db, dj, player = env
    make_feed(db, "showa", 3)
    dj.start()
    dj.stop_off_air()
    saved = db.up_next_order()
    series = make_feed(db, "saga", 2, duration=72_000, kind="series")
    book = db.episodes_for_feed(series)[-1]["id"]
    assert dj.play_episode(book, "now") is None
    dj.pause()

    body = c.post("/device/next", json={"count": 3}).get_json()
    assert body["ok"] is True
    assert [e["id"] for e in body["episodes"]] == saved
    assert book not in [e["id"] for e in body["episodes"]]


def test_device_next_never_picks_a_book(env) -> None:
    c, db, _, _ = env
    make_feed(db, "saga", 5, kind="series")
    show = make_feed(db, "showa", 1)
    only_ep = db.episodes_for_feed(show)[0]["id"]

    body = c.post("/device/next", json={"count": 5}).get_json()
    assert body["ok"] is True
    assert [e["id"] for e in body["episodes"]] == [only_ep]


# ── silent off-air queue edits ────────────────────────────────────────
def test_device_up_next_off_air_edits_never_touch_speaker(tmp_path) -> None:
    c, db, _ = _raising_client(tmp_path)
    fid = make_feed(db, "showa", 5)
    eps = [e["id"] for e in db.episodes_for_feed(fid)]
    a, b, d, e, f = eps[4], eps[3], eps[2], eps[1], eps[0]
    db.set_up_next([a, b])
    db.mark_queued(a, None)
    db.mark_queued(b, None)

    # Play next without playing_id lands at the head, claimed and pinned.
    r1 = c.post("/device/up_next", json={"action": "next", "episode_id": d})
    assert r1.status_code == 200 and r1.get_json() == {"ok": True, "error": None}
    assert db.up_next_order() == [d, a, b]
    row_d = db.get_episode(d)
    assert row_d["status"] == "queued" and row_d["pinned"] == 1

    # Play next with playing_id naming the head lands behind it (index 1).
    r2 = c.post("/device/up_next",
                json={"action": "next", "episode_id": e, "playing_id": d})
    assert r2.status_code == 200 and r2.get_json()["ok"] is True
    assert db.up_next_order() == [d, e, a, b]
    assert db.get_episode(e)["status"] == "queued" and db.get_episode(e)["pinned"] == 1

    # Play last appends, claimed and pinned.
    r3 = c.post("/device/up_next", json={"action": "last", "episode_id": f})
    assert r3.status_code == 200 and r3.get_json()["ok"] is True
    assert db.up_next_order() == [d, e, a, b, f]
    assert db.get_episode(f)["status"] == "queued" and db.get_episode(f)["pinned"] == 1

    # Move third saved row (a) to first (0).
    r4 = c.post("/device/up_next", json={"action": "move", "episode_id": a, "to": 0})
    assert r4.status_code == 200 and r4.get_json()["ok"] is True
    assert db.up_next_order() == [a, d, e, b, f]


def test_device_up_next_off_air_move_persists_across_start_and_news_not_movable(
        env) -> None:
    c, db, dj, player = env
    fid = make_feed(db, "showa", 3)
    eps = [e["id"] for e in db.episodes_for_feed(fid)][::-1]
    for eid in eps:
        db.mark_queued(eid, None)
    db.set_up_next(eps)
    news_fid = make_feed(db, "news", 1, is_news=True)
    news_id = db.episodes_for_feed(news_fid)[0]["id"]

    # Unstaged fresh news shown ahead of saved rows is not movable.
    r_news = c.post("/device/up_next",
                    json={"action": "move", "episode_id": news_id, "to": 1})
    assert r_news.get_json()["ok"] is False

    # Move third saved row to first, then start(): order persists behind news.
    assert c.post("/device/up_next",
                  json={"action": "move", "episode_id": eps[2], "to": 0}
                  ).get_json()["ok"] is True
    assert dj.start() is None
    assert [db.get_episode(i)["audio_url"] for i in [news_id, eps[2], eps[0], eps[1]]] == (
        player.queue_uris())


def test_device_up_next_on_air_matches_dashboard_and_dashboard_off_air_still_starts(
        env) -> None:
    c, db, dj, player = env
    fid = make_feed(db, "showa", 5)
    eps = [e["id"] for e in db.episodes_for_feed(fid)][::-1]

    # Dashboard play_next off air still starts the speakers.
    assert c.post(f"/episodes/{eps[2]}/play_next").get_json()["ok"] is True
    assert db.kv_get("dj_state") == "playing" and player.state == "PLAYING"

    # On air: device next, last, and move edit the live speaker queue.
    assert c.post("/device/up_next",
                  json={"action": "next", "episode_id": eps[4]}).get_json()["ok"] is True
    assert player.queue[player.index + 1]["uri"] == db.get_episode(eps[4])["audio_url"]

    assert c.post("/device/up_next",
                  json={"action": "last", "episode_id": eps[3]}).get_json()["ok"] is True
    assert player.queue[-1]["uri"] == db.get_episode(eps[3])["audio_url"]

    assert c.post("/device/up_next",
                  json={"action": "move", "episode_id": eps[3], "to": 0}
                  ).get_json()["ok"] is True
    assert player.queue[player.index + 1]["uri"] == db.get_episode(eps[3])["audio_url"]


@pytest.mark.parametrize("payload", [
    {"action": "next"},
    {"action": "last"},
    {"action": "move", "to": 0},
])
def test_device_up_next_refuses_books_and_missing_rows(env, payload) -> None:
    c, db, dj, _ = env
    make_feed(db, "showa", 2)
    series = make_feed(db, "saga", 2, kind="series")
    book = db.episodes_for_feed(series)[0]["id"]
    unlisted = db.episodes_with_status("new")[0]["id"]
    before = db.up_next_order()

    r = c.post("/device/up_next", json={**payload, "episode_id": book})
    assert r.status_code == 200 and r.get_json()["ok"] is False
    assert "Book" in r.get_json()["error"]
    assert db.up_next_order() == before

    # Reorder naming an unlisted ordinary Episode is refused.
    r_missing = c.post("/device/up_next",
                       json={"action": "move", "episode_id": unlisted, "to": 0})
    assert r_missing.status_code == 200 and r_missing.get_json()["ok"] is False
    assert db.up_next_order() == before

    # Unknown episode is 404; bad action / missing 'to' is 400.
    assert c.post("/device/up_next",
                  json={"action": "next", "episode_id": 9999}).status_code == 404
    assert c.post("/device/up_next",
                  json={"action": "bogus", "episode_id": unlisted}).status_code == 400
    assert c.post("/device/up_next",
                  json={"action": "move", "episode_id": unlisted}).status_code == 400


# ── speaker hand-offs (to_speakers & take_over) ───────────────────────
def test_to_speakers_off_air_ordinary_with_news_plays_news_then_episode(
        env) -> None:
    c, db, dj, player = env
    show = make_feed(db, "showa", 3)
    ep = db.episodes_for_feed(show)[0]["id"]
    news_fid = make_feed(db, "news", 1, is_news=True)
    news_id = db.episodes_for_feed(news_fid)[0]["id"]

    r = c.post("/device/to_speakers", json={
        "episode_id": ep, "position": 900, "at": "2026-09-08T12:00:00Z",
    })
    assert r.status_code == 200 and r.get_json() == {"ok": True, "error": None}
    assert player.state == "PLAYING"
    assert player.queue[0]["uri"] == db.get_episode(news_id)["audio_url"]
    assert player.queue[1]["uri"] == db.get_episode(ep)["audio_url"]
    # When news ends and speaker advances to E, E resumes at 15:00 (less 10s).
    player.listen(300)
    dj.tick()
    player.advance_to(1)
    dj.tick()
    assert player.seeks[-1] == 890


def test_to_speakers_off_air_book_and_archived_episodes(env) -> None:
    c, db, dj, player = env
    make_feed(db, "showa", 3)
    series = make_feed(db, "saga", 2, duration=72_000, kind="series")
    book, arch_book = (e["id"] for e in db.episodes_for_feed(series))
    db.archive_episode(arch_book)

    # Off air Book at 6h: only Book staged, at 6h.
    r = c.post("/device/to_speakers", json={
        "episode_id": book, "position": 21_600, "at": "2026-09-08T12:00:00Z",
    })
    assert r.get_json() == {"ok": True, "error": None}
    assert player.queue_uris() == [db.get_episode(book)["audio_url"]]
    assert player.seeks[-1] == 21_590
    dj.stop_off_air()

    # Off air Archived Book: plays as Play now, Archived again after release.
    r2 = c.post("/device/to_speakers", json={
        "episode_id": arch_book, "position": 1800, "at": "2026-09-08T12:05:00Z",
    })
    assert r2.get_json() == {"ok": True, "error": None}
    assert player.queue_uris() == [db.get_episode(arch_book)["audio_url"]]
    assert player.seeks[-1] == 1790
    dj.stop_off_air()
    assert db.get_episode(arch_book)["status"] == "archived"

    # Off air Archived ordinary Episode: plays as Play now, unheard/unarchived after release.
    show = make_feed(db, "showb", 2)
    arch_ep, other = (e["id"] for e in db.episodes_for_feed(show))
    db.archive_episode(arch_ep)
    r3 = c.post("/device/to_speakers", json={
        "episode_id": arch_ep, "position": 600, "at": "2026-09-08T12:10:00Z",
    })
    assert r3.get_json() == {"ok": True, "error": None}
    assert current_episode(db, player)["id"] == arch_ep
    assert player.seeks[-1] == 590
    dj.stop_off_air()
    assert db.get_episode(arch_ep)["status"] == "queued"
    dj.start()
    assert current_episode(db, player)["id"] == arch_ep
    # Releasing it via Play now on another ordinary Episode returns it to 'new', unarchived.
    assert dj.play_episode(other, "now") is None
    assert db.get_episode(arch_ep)["status"] == "new"


def test_to_speakers_over_paused_or_playing_episode_and_over_paused_book(
        env) -> None:
    c, db, dj, player = env
    show = make_feed(db, "showa", 5)
    eps = [e["id"] for e in db.episodes_for_feed(show)][::-1]

    # Paused on ordinary Episode A, hand off E: A back to Rotation with Place cleared.
    dj.start()
    player.listen(500)
    dj.tick()
    dj.pause()
    a = current_episode(db, player)["id"]
    e = eps[-1]
    assert c.post("/device/to_speakers", json={
        "episode_id": e, "position": 700, "at": "2026-09-08T12:00:00Z",
    }).get_json()["ok"] is True
    assert current_episode(db, player)["id"] == e
    assert player.seeks[-1] == 690
    row_a = db.get_episode(a)
    assert row_a["status"] == "new" and row_a["resume_seconds"] is None

    # Playing ordinary Episode E, hand off F: E treated as Play now treats it.
    f = eps[-2]
    player.listen(800)
    dj.tick()
    assert c.post("/device/to_speakers", json={
        "episode_id": f, "position": 400, "at": "2026-09-08T12:05:00Z",
    }).get_json()["ok"] is True
    assert current_episode(db, player)["id"] == f
    assert player.seeks[-1] == 390
    row_e = db.get_episode(e)
    assert row_e["status"] == "new" and row_e["resume_seconds"] is None

    # Paused on a Book, hand off E: Book released keeping its Place.
    series = make_feed(db, "saga", 1, duration=72_000, kind="series")
    book = db.episodes_for_feed(series)[0]["id"]
    db.set_resume(book, 3600)
    assert dj.play_episode(book, "now") is None
    player.listen(4000)
    dj.tick()
    dj.pause()
    assert c.post("/device/to_speakers", json={
        "episode_id": e, "position": 900, "at": "2026-09-08T12:10:00Z",
    }).get_json()["ok"] is True
    assert current_episode(db, player)["id"] == e
    row_b = db.get_episode(book)
    assert row_b["status"] == "new" and row_b["resume_seconds"] == 4000


def test_to_speakers_resumes_in_place_when_already_paused_on_same_episode(
        env, monkeypatch) -> None:
    c, db, dj, player = env
    make_feed(db, "showa", 4, duration=3600)
    dj.start()
    player.listen(1200)
    dj.tick()
    taken = c.post("/device/take_over").get_json()
    assert taken["ok"] is True
    ep_id = taken["episode"]["id"]
    assert taken["position"] == 1200
    assert player.state == "PAUSED_PLAYBACK"

    # Fresh news arrives while paused; resuming same episode inserts no news & keeps queue.
    make_feed(db, "news", 1, is_news=True)
    queue_before = player.queue_uris()
    future_at = (datetime.now(timezone.utc) + timedelta(seconds=5)
                 ).strftime("%Y-%m-%dT%H:%M:%SZ")
    r = c.post("/device/to_speakers", json={
        "episode_id": ep_id, "position": 1860, "at": future_at,
    })
    assert r.get_json() == {"ok": True, "error": None}
    assert player.state == "PLAYING"
    assert player.queue_uris() == queue_before
    assert player.position == 1860

    # After a stale pause (> 30 min): re-staged with fresh URL at 31:00 (not 20:00).
    dj.pause()
    player.position = 1200  # stale speaker position from before
    db.set_resume(ep_id, 1200, "2026-09-08T10:00:00Z")
    db.kv_set("paused", (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat())
    monkeypatch.setattr("audio.resolve_audio_url",
                        lambda url, ua: f"{url}?fresh=1")
    r2 = c.post("/device/to_speakers", json={
        "episode_id": ep_id, "position": 1860, "at": "2026-09-08T12:00:00Z",
    })
    assert r2.get_json() == {"ok": True, "error": None}
    assert player.state == "PLAYING"
    assert current_episode(db, player)["id"] == ep_id
    assert "?fresh=1" in player.queue[player.index]["uri"]
    assert player.seeks[-1] == 1850


def test_to_speakers_keeps_newer_banked_place_over_older_handoff(env) -> None:
    c, db, dj, player = env
    show = make_feed(db, "showa", 2)
    ep = db.episodes_for_feed(show)[0]["id"]
    db.set_resume(ep, 1500, "2026-09-08T12:00:00Z")

    r = c.post("/device/to_speakers", json={
        "episode_id": ep, "position": 600, "at": "2026-09-08T11:00:00Z",
    })
    assert r.get_json() == {"ok": True, "error": None}
    assert player.seeks[-1] == 1490


def test_take_over_on_air_off_air_hijacked_and_clock_skew_report(
        env, tmp_path) -> None:
    c, db, dj, player = env
    make_feed(db, "showa", 3, duration=3600)
    dj.start()
    player.listen(1200)
    dj.tick()
    on_air = current_episode(db, player)

    # On air: pauses speaker, returns episode, position, and server 'now'.
    resp = c.post("/device/take_over").get_json()
    assert resp["ok"] is True and resp["error"] is None
    assert player.state == "PAUSED_PLAYBACK"
    assert resp["episode"]["id"] == on_air["id"]
    assert resp["position"] == 1200
    assert resp["now"].endswith("Z")

    # A report stamped from returned 'now' + elapsed moves the paused speaker.
    server_now = datetime.strptime(resp["now"], "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=timezone.utc)
    later = (server_now + timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert c.post("/device/report", json=_rep(
        on_air["id"], 1230, "progress", later)).get_json()["ok"] is True
    assert player.seeks[-1] == 1230 and player.position == 1230

    # Hijacked speaker (not our episode): refused and pauses nothing.
    dj.play()
    player.hijack(["spotify:track:1"])
    player.state = "PLAYING"
    refused = c.post("/device/take_over").get_json()
    assert refused["ok"] is False and refused["error"]
    assert player.state == "PLAYING"

    # Off air: never touches speaker, returns head with Place (or None when empty).
    c2, db2, _ = _raising_client(tmp_path / "takeover-off")
    empty = c2.post("/device/take_over").get_json()
    assert empty["ok"] is True and empty["episode"] is None and empty["position"] == 0
    assert empty["now"].endswith("Z")

    fid = make_feed(db2, "showa", 2)
    head = db2.episodes_for_feed(fid)[-1]["id"]
    db2.set_up_next([head])
    db2.set_resume(head, 450, "2026-09-08T10:00:00Z")
    off = c2.post("/device/take_over").get_json()
    assert off["ok"] is True and off["episode"]["id"] == head
    assert off["position"] == 450 and off["now"].endswith("Z")


def test_offline_batch_from_previous_evening_does_not_suppress_morning_wake(
        env, monkeypatch) -> None:
    """An outbox uploaded 2 minutes before an 08:00 schedule, stamped the
    previous evening, must not silence the morning alarm."""
    c, db, dj, player = env
    import dj as dj_mod
    monkeypatch.setattr(dj_mod.feeds, "refresh_news", lambda d, cfg: None)
    make_feed(db, "showa", 3)
    ep = db.episodes_with_status("new")[0]["id"]
    morning = datetime(2026, 7, 6, 8, 0, tzinfo=timezone.utc)
    evening = (morning - timedelta(hours=10)).strftime("%Y-%m-%dT%H:%M:%SZ")

    resp = c.post("/device/report", json={"reports": [
        _rep(ep, 1200, "progress", evening),
    ]})
    assert resp.status_code == 200
    db.add_schedule("08:00", [0, 1, 2, 3, 4])

    dj.check_schedules(now=morning)
    assert player.state == "PLAYING"





