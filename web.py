"""Flask routes. Thin: parse/validate input, call dj/db/feeds, return
{"ok", "error"} JSON the dashboard turns into flash messages."""
from __future__ import annotations

import json
import logging
import mimetypes
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

from flask import (Flask, Response, g, jsonify, render_template, request,
                   send_from_directory, stream_with_context)

# Python's mimetypes table predates .webmanifest; without this the manifest
# is served as application/octet-stream and browsers ignore it
mimetypes.add_type("application/manifest+json", ".webmanifest")
# Nor, in the container, does it know an audiobook's extension
mimetypes.add_type("audio/mp4", ".m4b")

import audio
import feeds as feeds_mod
import gpodder
import sonos_ctl
from config import Config
from db import FEED_BULK_ACTIONS, FEED_SHELVES, REVIEW_VIEWS, REVIEW_WRITES, Database
from dj import DJ

TIME_RE = re.compile(r"^([01]?\d|2[0-3]):[0-5]\d$")
logger = logging.getLogger(__name__)
EPISODES_PAGE_SIZE = 25
# A show is flagged once this many of its episodes were passed over and they
# outnumber those heard or kept: enough decisions to mean something.
MOSTLY_SKIPPED_MIN = 5
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# GETs that are a person doing something rather than a page polling. Every
# POST is recorded; of the GETs, only these.
USAGE_GETS = frozenset({
    "/", "/stations", "/settings", "/api/speakers", "/api/podcasts/search",
    "/api/episodes/search", "/api/feeds/<int:feed_id>/episodes", "/api/review",
})
# Jobs the dashboard does without a request of its own, reported by beacon.
UI_EVENTS = frozenset({
    "earlier", "wake", "trouble", "description", "mode",
    # Play on this device switched on, and the speakers taking it back
    "device", "device_yield",
    # the layout a page loaded in: docked transport, upright tablet, or wide
    "load_narrow", "load_medium", "load_wide",
    # a menu opening, so one opened and left shows up as opens without actions
    "menu_skip", "menu_rooms", "menu_sleep", "menu_vol", "menu_row",
    "menu_episode", "menu_station", "menu_category",
})
# Routes whose verb rides in the body rather than the path, and the field it
# rides in. Spelled out in the key like a path's own, so the log can tell an
# Archive from a Mark heard.
USAGE_BODY_VERBS = {
    "/episodes/<int:episode_id>/drop": "disposition",
    "/episodes/review": "decision",
    "/feeds/bulk": "action",
    "/feeds/<int:feed_id>/backfill": "include",
    "/device/report": "event",
}
DEVICE_EVENTS = frozenset({"progress", "ended", "skip"})


def _device_clock(rule: str, body) -> bool:
    """A POST the browser's player makes on its own schedule — a position
    report, or the next pick as a track starts — rather than a person. A
    skip rides the same route and is somebody's action."""
    if rule == "/device/next":
        return True
    return rule == "/device/report" and not (
        isinstance(body, dict) and body.get("event") == "skip")


def _origin_is_foreign(origin: str, host: str) -> bool:
    """Whether a browser has told us this request came from another site.

    Only host:port is compared. The scheme is not: a reverse proxy that
    terminates TLS would make every request look foreign, and the header is
    only ever trusted to say *which site*, never to authenticate anything.
    "null" — a sandboxed iframe, a file:// page — has no netloc and is
    foreign like any other value that is not ours."""
    return urlparse(origin).netloc.lower() != host.lower()


def usage_key(method: str, rule: str, view_args: dict) -> str:
    """The action a request stands for. String arguments are the verb
    ("/player/<action>" -> "/player/pause") and are spelled out; ints are
    which row, so they stay placeholders and every feed counts as one key."""
    for name, value in view_args.items():
        if isinstance(value, str):
            rule = re.sub(rf"<(?:\w+:)?{re.escape(name)}>", lambda _: value, rule)
    return f"{method} {rule}"


def _episode_json(e, feed_title: str, kind: str) -> dict:
    return {"id": e["id"], "title": e["title"], "published_at": e["published_at"],
            "status": e["status"], "show": feed_title, "feed_id": e["feed_id"],
            # the station's kind: 'series' makes this episode a Book
            "kind": kind,
            "chapters": json.loads(e["chapters_json"]) if e["chapters_json"] else None,
            "image": e["image_url"],
            "pinned": bool(e["pinned"]),
            # Non-null means the title carries a part marker, so the client
            # knows to offer "Queue story" without having to reimplement the
            # parsing in JavaScript. story_key, matching what the action
            # actually groups on.
            "story": feeds_mod.story_key(e["title"]),
            "failures": e["failure_count"],
            "duration": e["duration_seconds"],
            "description": e["description"],
            "place": e["resume_seconds"]}


def _review_show_json(row) -> dict:
    skipped = row["back_catalog"] + row["never"]
    return {"feed_id": row["id"], "show": row["title"], "heard": row["heard"],
            "kept": row["kept"], "back_catalog": row["back_catalog"],
            "never": row["never"],
            "skip_percent": round(100 * skipped / (skipped + row["heard"] + row["kept"])),
            "mostly_skipped": (skipped >= MOSTLY_SKIPPED_MIN
                               and skipped > row["heard"] + row["kept"])}


def _review_filter_args() -> tuple[int | None, str | None]:
    try:
        feed_id = int(request.args.get("feed") or 0) or None
    except ValueError:
        feed_id = None
    return feed_id, (request.args.get("q") or "").strip() or None


def _page_arg() -> int:
    try:
        return max(1, int(request.args.get("page") or 1))
    except (TypeError, ValueError):
        return 1


def create_app(db: Database, dj: DJ, cfg: Config) -> Flask:
    app = Flask(__name__)

    def result(error: str | None = None):
        return jsonify({"ok": error is None, "error": error})

    def call_player(fn):
        """Run a DJ transport method and turn any exception a cached-but-dead
        player raises (speaker powered off, network blip) into a graceful
        error response instead of a 500 — dj.status() already degrades this
        way, transport controls must too."""
        try:
            return result(fn())
        except Exception:
            logger.exception("player action failed")
            invalidate = getattr(dj.get_player, "invalidate", None)
            if invalidate:
                invalidate()
            return result("Speaker unreachable")

    @app.before_request
    def reject_cross_site():
        """Refuse a state change a browser says came from another site.

        There is no login here and no cookie to bind a CSRF token to, but
        every POST moves a speaker or edits the library, and POST /feeds
        takes request.form — so a plain auto-submitted HTML form on any page
        a house browser visits reaches these routes, with no preflight to
        stop it and without the attacker ever being on the LAN.

        Only a *present* Origin is judged. curl sends none, and the
        /player/<action> transport API the README documents is a scripting
        surface: an absent header is not evidence of anything. Browsers are
        the threat this closes, and a browser always sends one on a
        cross-site POST."""
        origin = request.headers.get("Origin")
        if request.method in SAFE_METHODS or not origin:
            return None
        if _origin_is_foreign(origin, request.host):
            logger.warning("refused %s %s from origin %r", request.method,
                           request.path, origin)
            g.cross_site = True
            return result("cross-site request rejected"), 403
        return None

    @app.after_request
    def record_usage(response: Response) -> Response:
        """Count what people do, at the one place every request passes.

        `result(error)` answers 200 with ok:false, so success is read from
        the body where there is one; the status code alone would count a
        feed that failed to add as an added feed."""
        rule = request.url_rule
        # gpodder sync is a phone app's background schedule, not a person.
        if rule is None or g.get("cross_site") or request.blueprint == "gpodder":
            return response
        if not (request.method == "POST" or (request.method == "GET"
                                             and rule.rule in USAGE_GETS)):
            return response   # polling, assets, audio: nobody did anything
        if _device_clock(rule.rule, request.get_json(silent=True)):
            return response
        # Read the body only now: a streamed or file response can't be.
        ok = response.status_code < 400
        if ok and response.is_json:
            ok = bool((response.get_json(silent=True) or {}).get("ok", True))
        if rule.rule == "/api/usage":
            if not ok:   # an event the beacon refused is nobody's action
                return response
            action = f"UI {request.get_json(silent=True)['event']}"
        else:
            action = usage_key(request.method, rule.rule, request.view_args or {})
            body = request.get_json(silent=True)
            verb = body.get(USAGE_BODY_VERBS.get(rule.rule)) if isinstance(body, dict) else None
            if ok and isinstance(verb, str):   # only a verb the route accepted
                action = f"{action}/{verb}"
        if rule.rule in ("/", "/stations", "/settings"):
            page = rule.rule
        else:
            referrer = urlparse(request.referrer or "")
            page = referrer.path if referrer.netloc.lower() == request.host.lower() else None
        try:
            db.record_usage(action, page, ok)
        except Exception:
            logger.exception("could not record usage of %s", action)
        return response

    @app.post("/api/usage")
    def usage_beacon():
        event = (request.get_json(silent=True) or {}).get("event")
        if event not in UI_EVENTS:
            return result(f"event must be one of {sorted(UI_EVENTS)}")
        return result()

    @app.get("/api/usage")
    def usage_report():
        try:
            days = min(3650, max(1, int(request.args.get("days") or 30)))
        except (TypeError, ValueError):
            days = 30
        since = (datetime.now(timezone.utc) - timedelta(days=days)
                 ).strftime("%Y-%m-%dT%H:%M:%SZ")
        return jsonify({"since": since, "actions": [
            {"action": r["action"], "page": r["page"], "count": r["count"],
             "failed": r["failed"], "last_at": r["last_at"]}
            for r in db.usage_summary(since)]})

    @app.get("/")
    def index():
        return render_template("board.html")

    @app.get("/stations")
    def stations_page():
        return render_template("stations.html")

    @app.get("/settings")
    def settings_page():
        return render_template("settings.html")

    @app.get("/api/status")
    def api_status():
        return jsonify(dj.status())

    @app.get("/api/speakers")
    def api_speakers():
        return jsonify({"speakers": sonos_ctl.discover_speakers()})

    @app.post("/api/speaker")
    def api_speaker():
        ip = ((request.get_json(silent=True) or {}).get("ip") or "").strip()
        if not ip:
            return result("missing ip")
        db.kv_set("speaker_ip", ip)
        return result()

    @app.post("/api/speaker/group")
    def api_speaker_group():
        """Add or remove one room from the group. Which room *is* the station
        stays with /api/speaker — this only changes who else hears it."""
        body = request.get_json(silent=True) or {}
        ip = (body.get("ip") or "").strip()
        if not ip:
            return result("missing ip")
        return call_player(lambda: dj.set_group_member(ip, bool(body.get("member"))))

    @app.post("/player/<action>")
    def player_action(action: str):
        actions = {
            "play": dj.play,
            "pause": dj.pause,
            "restart": lambda: dj.seek_abs(0),
            "back_15": lambda: dj.seek_rel(-15),
            "fwd_30": lambda: dj.seek_rel(30),
            "defer": dj.defer_current,
            "skip_later": dj.skip_later,
            "skip_done": dj.skip_done,
            "skip_archive": dj.skip_archive,
            "stop": dj.stop_off_air,
            "sleep_cancel": dj.cancel_sleep_timer,
            "group_all": dj.group_all,
        }
        fn = actions.get(action)
        if fn is None:
            return result(f"unknown action: {action}"), 404
        return call_player(fn)

    @app.post("/player/seek")
    def player_seek():
        body = request.get_json(silent=True) or {}
        try:
            seconds = int(body["seconds"])
        except (KeyError, TypeError, ValueError):
            return result("seconds (int) required")
        return call_player(lambda: dj.seek_abs(seconds))

    @app.post("/player/sleep")
    def player_sleep():
        """Arm the sleep timer. {"mode": "episode"} stops when the current
        episode ends; {"mode": "fade", "minutes": 30} fades out and stops.
        Disarming is /player/sleep_cancel, above."""
        body = request.get_json(silent=True) or {}
        mode = (body.get("mode") or "").strip()
        minutes = body.get("minutes")
        if minutes is not None:
            try:
                minutes = int(minutes)
            except (TypeError, ValueError):
                return result("minutes (int) required")
        return call_player(lambda: dj.set_sleep_timer(mode, minutes))

    @app.post("/player/volume")
    def player_volume():
        body = request.get_json(silent=True) or {}
        try:
            value = int(body["volume"])
        except (KeyError, TypeError, ValueError):
            return result("volume (int) required")
        return call_player(lambda: dj.set_volume(value))

    # ── play on this device ────────────────────────────────────────────
    # A browser playing Up Next itself, off air, over /stream. It reports
    # what it heard here, and asks for rotation when the list runs dry; the
    # rest — going off air, coming back on — is the ordinary transport.
    @app.post("/device/report")
    def device_report():
        """{"episode_id", "position", "event"}: event is "progress" (every
        so often, and on pause), "ended", or "skip"."""
        body = request.get_json(silent=True) or {}
        event = body.get("event")
        if event not in DEVICE_EVENTS:
            return result(f"event must be one of {sorted(DEVICE_EVENTS)}")
        try:
            episode_id = int(body["episode_id"])
            position = int(body["position"])
        except (KeyError, TypeError, ValueError):
            return result("episode_id and position (ints) required")
        if db.get_episode(episode_id) is None:
            return result("no such episode"), 404
        dj.report_from_device(episode_id, position, event)
        return result()

    @app.post("/device/next")
    def device_next():
        return result(dj.queue_rotation_pick())

    @app.post("/device/unskip")
    def device_unskip():
        """{"episode_id", "position"}: Undo after a Skip here."""
        body = request.get_json(silent=True) or {}
        try:
            episode_id = int(body["episode_id"])
            position = int(body["position"])
        except (KeyError, TypeError, ValueError):
            return result("episode_id and position (ints) required")
        if db.get_episode(episode_id) is None:
            return result("no such episode"), 404
        return result(dj.unskip_on_device(episode_id, position))

    @app.get("/api/podcasts/search")
    def api_podcast_search():
        q = (request.args.get("q") or "").strip()
        if not q:
            return jsonify({"results": []})
        try:
            results = feeds_mod.search_podcasts(q, cfg.user_agent)
        except Exception:
            logger.exception("podcast search failed for %r", q)
            return jsonify({"results": [], "error": "Podcast search unavailable"})
        return jsonify({"results": results})

    @app.post("/feeds")
    def add_feed():
        body = request.get_json(silent=True) or request.form
        url = (body.get("url") or "").strip()
        if not url:
            return result("url required")
        include = body.get("include") or "latest"
        if include not in feeds_mod.INCLUDE_MODES:
            return result(f"include must be one of {feeds_mod.INCLUDE_MODES}")
        is_news = str(body.get("is_news", "")).lower() in ("1", "true", "on", "yes")
        try:
            last_n = int(body.get("count") or 0) or None
        except (TypeError, ValueError):
            last_n = None
        try:
            feeds_mod.add_feed(db, cfg, url, is_news, include, last_n)
        except feeds_mod.NotAFeed:
            return result("That address isn't a podcast feed. Paste the show's "
                          "RSS link, or search for it by name.")
        except feeds_mod.FeedError as exc:
            return result(str(exc))
        except Exception as exc:
            return result(f"could not add feed: {exc}")
        return result()

    @app.post("/feeds/bulk")
    def feeds_bulk():
        """One action over a selection of stations: {"ids": [...], "action":
        "on" | "off" | "category" | "delete"}. "category" files them under
        "category_id", or under none when it is null."""
        body = request.get_json(silent=True)
        body = body if isinstance(body, dict) else {}
        action = body.get("action")
        if action not in FEED_BULK_ACTIONS:
            return result(f"action must be one of {FEED_BULK_ACTIONS}")
        try:
            ids = [int(i) for i in (body.get("ids") or [])]
            category_id = None if body.get("category_id") in (None, "") else int(body["category_id"])
        except (TypeError, ValueError):
            return result("ids and category_id must be integers")
        if action == "category" and category_id is not None and db.get_category(category_id) is None:
            return result("no such category")
        return jsonify({"ok": True, "error": None,
                        "moved": db.bulk_feeds(ids, action, category_id)})

    @app.post("/feeds/<int:feed_id>/backfill")
    def feed_backfill(feed_id: int):
        """Re-cut an existing station's rotation the way Add station cuts a
        new one: the same include/count body, applied to what is unplayed."""
        if db.get_feed(feed_id) is None:
            return result("no such feed"), 404
        body = request.get_json(silent=True) or {}
        include = body.get("include") or ""
        if include not in feeds_mod.INCLUDE_MODES:
            return result(f"include must be one of {feeds_mod.INCLUDE_MODES}")
        try:
            last_n = int(body.get("count") or 0) or None
        except (TypeError, ValueError):
            return result("count must be a number")
        db.set_rotation_depth(feed_id, feeds_mod.rotation_depth(include, last_n),
                              decided=True)
        return result()

    @app.post("/feeds/<int:feed_id>/<action>")
    def feed_action(feed_id: int, action: str):
        feed = db.get_feed(feed_id)
        if feed is None:
            return result("no such feed"), 404
        if action == "delete":
            db.delete_feed(feed_id)
        elif action == "toggle":
            db.toggle_feed(feed_id)
        elif action == "news":
            db.set_feed_news(feed_id, not feed["is_news"])
        elif action == "kind":
            # through the DJ: a new Series leaves Up Next and the speaker
            return result(dj.set_station_kind(
                feed_id, "station" if feed["kind"] == "series" else "series"))
        elif action == "unarchive":
            db.unarchive_feed(feed_id)
        else:
            return result(f"unknown action: {action}"), 404
        return result()

    @app.post("/categories")
    def add_category():
        body = request.get_json(silent=True) or {}
        name = (body.get("name") or "").strip()
        if not name:
            return result("name required")
        try:
            db.add_category(name)
        except Exception as exc:
            return result(f"could not add category: {exc}")
        return result()

    @app.post("/categories/<int:category_id>/<action>")
    def category_action(category_id: int, action: str):
        category = db.get_category(category_id)
        if category is None:
            return result("no such category"), 404
        if action == "toggle":
            db.toggle_category_rotation(category_id)
        elif action == "delete":
            db.delete_category(category_id)
        elif action == "rename":
            body = request.get_json(silent=True) or {}
            name = (body.get("name") or "").strip()
            if not name:
                return result("name required")
            try:
                db.rename_category(category_id, name)
            except Exception as exc:
                return result(f"could not rename category: {exc}")
        else:
            return result(f"unknown action: {action}"), 404
        return result()

    @app.post("/feeds/<int:feed_id>/category")
    def set_feed_category(feed_id: int):
        if db.get_feed(feed_id) is None:
            return result("no such feed"), 404
        body = request.get_json(silent=True) or {}
        raw = body.get("category_id")
        try:
            category_id = int(raw) if raw not in (None, "") else None
        except (TypeError, ValueError):
            return result("category_id must be an integer or null")
        try:
            db.set_feed_category(feed_id, category_id)
        except Exception as exc:
            return result(f"could not set category: {exc}")
        return result()

    @app.post("/feeds/<int:feed_id>/skip_titles")
    def set_feed_skip_titles(feed_id: int):
        if db.get_feed(feed_id) is None:
            return result("no such feed"), 404
        titles = (request.get_json(silent=True) or {}).get("titles")
        if not (isinstance(titles, list) and all(isinstance(t, str) for t in titles)):
            return result("titles must be a list of strings")
        return jsonify({"ok": True, "error": None,
                        "moved": db.set_feed_skip_titles(feed_id, titles)})

    @app.get("/api/feeds/<int:feed_id>/episodes")
    def api_feed_episodes(feed_id: int):
        feed = db.get_feed(feed_id)
        if feed is None:
            return jsonify({"error": "no such feed"}), 404
        q = (request.args.get("q") or "").strip() or None
        page = _page_arg()
        shelf = request.args.get("shelf")
        if shelf not in (None, *FEED_SHELVES):
            return jsonify({"error": f"shelf must be one of {sorted(FEED_SHELVES)}"}), 400
        total = db.count_episodes_for_feed(feed_id, q, shelf)
        episodes = db.episodes_for_feed_page(feed_id, page, EPISODES_PAGE_SIZE, q, shelf)
        return jsonify({
            "episodes": [_episode_json(e, feed["title"], feed["kind"])
                         for e in episodes],
            "page": page, "page_size": EPISODES_PAGE_SIZE, "total": total,
        })

    @app.get("/api/episodes/search")
    def api_episode_search():
        q = (request.args.get("q") or "").strip()
        if not q:
            return jsonify({"episodes": [], "page": 1,
                            "page_size": EPISODES_PAGE_SIZE, "total": 0})
        page = _page_arg()
        total = db.count_search_episodes(q)
        episodes = db.search_episodes(q, page, EPISODES_PAGE_SIZE)
        return jsonify({
            "episodes": [_episode_json(e, e["feed_title"], e["feed_kind"]) for e in episodes],
            "page": page, "page_size": EPISODES_PAGE_SIZE, "total": total,
        })

    @app.post("/episodes/<int:episode_id>/release")
    def release_episode(episode_id: int):
        if db.get_episode(episode_id) is None:
            return result("no such episode"), 404
        db.release_episode(episode_id)
        return result()

    @app.post("/episodes/<int:episode_id>/unrelease")
    def unrelease_episode(episode_id: int):
        if db.get_episode(episode_id) is None:
            return result("no such episode"), 404
        if not db.unrelease_episode(episode_id):
            return result("only an unplayed episode can be archived")
        return result()

    @app.post("/episodes/<int:episode_id>/unheard")
    def mark_episode_unheard(episode_id: int):
        if db.get_episode(episode_id) is None:
            return result("no such episode"), 404
        if not db.mark_unheard(episode_id):
            return result("only a heard episode can be marked unheard")
        return result()

    @app.post("/episodes/<int:episode_id>/done")
    def drop_episode_for_good(episode_id: int):
        if db.get_episode(episode_id) is None:
            return result("no such episode"), 404
        return result(dj.drop_for_good(episode_id))

    @app.post("/episodes/<int:episode_id>/start_over")
    def start_over_episode(episode_id: int):
        if db.get_episode(episode_id) is None:
            return result("no such episode"), 404
        return call_player(lambda: dj.start_over(episode_id))

    @app.post("/episodes/release")
    def release_episodes_bulk():
        body = request.get_json(silent=True) or {}
        try:
            ids = [int(i) for i in (body.get("ids") or [])]
        except (TypeError, ValueError):
            return result("ids must be a list of integers")
        db.release_episodes(ids)
        return result()

    @app.get("/api/review")
    def api_review():
        view = request.args.get("view")
        if view not in REVIEW_VIEWS:
            return jsonify({"error": f"view must be one of {sorted(REVIEW_VIEWS)}"}), 400
        feed_id, q = _review_filter_args()
        page = _page_arg()
        counts = db.review_counts(feed_id, q)
        return jsonify({
            "episodes": [_episode_json(e, e["feed_title"], e["feed_kind"])
                         for e in db.review_page(view, page, EPISODES_PAGE_SIZE, feed_id, q)],
            "page": page, "page_size": EPISODES_PAGE_SIZE,
            "total": counts[view], "counts": counts,
        })

    @app.get("/api/review/ids")
    def api_review_ids():
        view = request.args.get("view")
        if view not in REVIEW_VIEWS:
            return jsonify({"error": f"view must be one of {sorted(REVIEW_VIEWS)}"}), 400
        return jsonify({"ids": db.review_ids(view, *_review_filter_args())})

    @app.get("/api/review/shows")
    def api_review_shows():
        shows = [_review_show_json(r) for r in db.review_shows()]
        return jsonify({"shows": sorted(
            shows, key=lambda s: (-s["skip_percent"], -(s["back_catalog"] + s["never"]),
                                  s["show"].lower()))})

    @app.post("/episodes/review")
    def review_episodes():
        body = request.get_json(silent=True) or {}
        decision = body.get("decision")
        if decision not in REVIEW_WRITES:
            return result(f"decision must be one of {sorted(REVIEW_WRITES)}")
        try:
            ids = [int(i) for i in (body.get("ids") or [])]
        except (TypeError, ValueError):
            return result("ids must be a list of integers")
        moved, held = dj.review_episodes(ids, decision)
        return jsonify({"ok": True, "error": None, "moved": moved, "held": held})

    @app.post("/episodes/<int:episode_id>/play_next")
    def play_episode_next(episode_id: int):
        if db.get_episode(episode_id) is None:
            return result("no such episode"), 404
        return call_player(lambda: dj.play_episode(episode_id, "next"))

    @app.post("/episodes/<int:episode_id>/play_now")
    def play_episode_now(episode_id: int):
        """{"resume": seconds} picks the episode up there instead of at its
        start: Undo after a skip sends where the episode had got to."""
        if db.get_episode(episode_id) is None:
            return result("no such episode"), 404
        resume = (request.get_json(silent=True) or {}).get("resume")
        if resume is not None:
            try:
                resume = int(resume)
            except (TypeError, ValueError):
                return result("resume (int) required")
        return call_player(lambda: dj.play_episode(episode_id, "now", resume))

    @app.post("/episodes/<int:episode_id>/play_last")
    def play_episode_last(episode_id: int):
        if db.get_episode(episode_id) is None:
            return result("no such episode"), 404
        return call_player(lambda: dj.play_episode(episode_id, "last"))

    @app.post("/episodes/<int:episode_id>/pin")
    def pin_episode(episode_id: int):
        """Toggle whether this row survives "Refresh all". Body may carry
        {"pinned": bool} to set it outright; without one this flips whatever
        is stored, which is what a tapped pin wants."""
        episode = db.get_episode(episode_id)
        if episode is None:
            return result("no such episode"), 404
        body = request.get_json(silent=True) or {}
        want = body.get("pinned")
        return result(dj.pin_episode(
            episode_id, not episode["pinned"] if want is None else bool(want)))

    @app.post("/queue/refresh")
    def refresh_queue():
        return call_player(dj.refresh_queue)

    @app.post("/episodes/<int:episode_id>/queue_arc")
    def queue_story(episode_id: int):
        if db.get_episode(episode_id) is None:
            return result("no such episode"), 404
        return call_player(lambda: dj.queue_story(episode_id))

    @app.get("/api/episodes/<int:episode_id>/arc")
    def api_episode_story(episode_id: int):
        """What "Queue story" would enqueue, so the button can name the count
        before the user commits to it."""
        episode = db.get_episode(episode_id)
        if episode is None:
            return jsonify({"error": "no such episode"}), 404
        feed = db.get_feed(episode["feed_id"])
        parts = dj.story_parts(episode)
        return jsonify({"parts": [_episode_json(e, feed["title"] if feed else "",
                                                feed["kind"] if feed else "station")
                                  for e in parts]})

    @app.post("/queue/reorder")
    def reorder_queue():
        """to_position is an index within Up Next, not the Sonos queue —
        finished tracks stay on the queue, so the client's view and the raw
        indices diverge."""
        body = request.get_json(silent=True) or {}
        try:
            episode_id = int(body["episode_id"])
            to_position = int(body["to_position"])
        except (KeyError, TypeError, ValueError):
            return result("episode_id and to_position (ints) required")
        if db.get_episode(episode_id) is None:
            return result("no such episode"), 404
        return call_player(lambda: dj.move_in_queue(episode_id, to_position))

    @app.post("/episodes/<int:episode_id>/drop")
    def drop_episode(episode_id: int):
        if db.get_episode(episode_id) is None:
            return result("no such episode"), 404
        body = request.get_json(silent=True) or {}
        disposition = body.get("disposition", "later")
        if disposition not in ("later", "archive", "done"):
            return result("disposition must be later, archive, or done")
        return call_player(lambda: dj.drop_from_queue(episode_id, disposition))

    @app.post("/schedules")
    def add_schedule():
        body = request.get_json(silent=True) or {}
        time_str = (body.get("time") or "").strip()
        days = body.get("days") or []
        if not TIME_RE.match(time_str):
            return result("time must be HH:MM")
        try:
            day_ints = sorted({int(d) for d in days})
        except (TypeError, ValueError):
            day_ints = []
        if not day_ints or not all(0 <= d <= 6 for d in day_ints):
            return result("pick at least one day")
        db.add_schedule(time_str, day_ints)
        return result()

    @app.post("/schedules/<int:schedule_id>/<action>")
    def schedule_action(schedule_id: int, action: str):
        if not any(s["id"] == schedule_id for s in db.list_schedules()):
            return result("no such schedule"), 404
        if action == "toggle":
            db.toggle_schedule(schedule_id)
        elif action == "delete":
            db.delete_schedule(schedule_id)
        else:
            return result(f"unknown action: {action}"), 404
        return result()

    @app.get("/media/<path:filename>")
    def media(filename: str):
        # conditional=True serves HTTP Range requests — what makes Sonos
        # seeking work on local files in download mode
        resp = send_from_directory(cfg.media_dir, filename, conditional=True)
        # Names here are ep<id> plus an extension from audio.AUDIO_MIME, so
        # the guessed type is already audio; nosniff keeps a browser from
        # promoting a body back to HTML on this app's own origin.
        resp.headers["X-Content-Type-Options"] = "nosniff"
        return resp

    @app.get("/stream/<int:episode_id>.mp3")
    def stream(episode_id: int):
        """Pipe a CDN episode through to Sonos, or to a browser.

        For hosts whose signed URLs run past what Sonos will store (see
        audio.SONOS_URI_LIMIT) the speaker gets this address instead, and a
        browser playing on its own device (Play on this device) always does:
        one same-origin address, whatever the CDN or download mode. Range
        headers pass both ways so seeking still works, and the body streams —
        a full episode is tens of megabytes and must never be buffered whole.
        """
        episode = db.get_episode(episode_id)
        if episode is None:
            return result("no such episode"), 404
        try:
            upstream, headers = audio.open_upstream(
                episode["audio_url"], cfg.user_agent, request.headers.get("Range"))
        except Exception:
            logger.exception("upstream fetch failed for episode %s", episode_id)
            return result("could not fetch that episode"), 502

        def pump():
            try:
                for chunk in upstream.iter_content(chunk_size=1 << 16):
                    yield chunk
            finally:
                upstream.close()

        return Response(stream_with_context(pump()), status=upstream.status_code,
                        headers=headers)

    # gpodder phone sync — only when both credentials are configured, so a
    # stock install has no /api/2/* routes at all.
    if cfg.gpodder_user and cfg.gpodder_password:
        app.register_blueprint(gpodder.create_blueprint(db, dj, cfg))

    return app
