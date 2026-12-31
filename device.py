"""Device sync API (/device/*) — shared by the Android app and the browser
player ("Play on this device")."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import logging

from flask import Blueprint, Response, g, jsonify, request

import feeds as feeds_mod
from config import Config
from db import Database
from dj import DJ

logger = logging.getLogger(__name__)
DEVICE_EVENTS = frozenset({"progress", "ended", "skip", "heard", "start_over"})
UP_NEXT_ACTIONS = frozenset({"next", "last", "move"})
_ISO_Z_FMT = "%Y-%m-%dT%H:%M:%SZ"


def parse_timestamp(value, *, require_tz: bool = True) -> datetime:
    """Parse an ISO 8601 timestamp into aware UTC. Rejects non-strings,
    date-only values, and (when require_tz is True) zoneless timestamps."""
    if not isinstance(value, str):
        raise ValueError("timestamp must be a string")
    text = value.strip()
    if not text or ":" not in text or not any(sep in text for sep in ("T", "t", " ")):
        raise ValueError("timestamp must include date and time")
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        if require_tz:
            raise ValueError("timestamp must include a timezone offset or Z")
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_iso_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime(_ISO_Z_FMT)


def iso_z(value) -> str | None:
    """Normalize a timestamp (including gpodder's bare UTC form, Z, offsets,
    and fractional seconds) to our second-granular '...Z' form, or None."""
    try:
        return format_iso_z(parse_timestamp(value, require_tz=False))
    except (TypeError, ValueError):
        return None


def _parse_int(value) -> int:
    if isinstance(value, bool) or value is None:
        raise ValueError("int required")
    return int(value)


def _validate_report(entry) -> tuple[tuple[int, int, str, datetime | None, int | None] | None, str | None]:
    if not isinstance(entry, dict):
        return None, "report must be a JSON object"
    event = entry.get("event")
    if event not in DEVICE_EVENTS:
        return None, f"event must be one of {sorted(DEVICE_EVENTS)}"
    try:
        episode_id = _parse_int(entry["episode_id"])
        position = _parse_int(entry["position"])
    except (KeyError, TypeError, ValueError):
        return None, "episode_id and position (ints) required"
    duration = None
    if "duration" in entry and entry["duration"] is not None:
        try:
            duration = _parse_int(entry["duration"])
        except (TypeError, ValueError):
            return None, "duration must be an integer"
        if duration < 0:
            return None, "duration must be non-negative"
    parsed_at = None
    if "at" in entry and entry["at"] is not None:
        try:
            parsed_at = parse_timestamp(entry["at"], require_tz=True)
        except ValueError as exc:
            return None, f"invalid at: {exc}"
    return (episode_id, position, event, parsed_at, duration), None


def episode_json(e, feed_title: str, kind: str, is_news: bool = False) -> dict:
    """Single Episode serializer shared by every API route."""
    return {
        "id": e["id"],
        "feed_id": e["feed_id"],
        "show": feed_title,
        "title": e["title"],
        "kind": kind,
        "is_news": bool(is_news),
        "status": e["status"],
        "published_at": e["published_at"],
        "duration": e["duration_seconds"],
        "description": e["description"],
        "image": e["image_url"],
        "chapters": json.loads(e["chapters_json"]) if e["chapters_json"] else None,
        "pinned": bool(e["pinned"]),
        "story": feeds_mod.story_key(e["title"]),
        "failures": e["failure_count"],
        "audio_url": e["audio_url"],
        "place": e["resume_seconds"],
        "place_at": e["resume_at"],
    }


def _etag_matches(header: str | None, etag: str) -> bool:
    if not header:
        return False
    return any(tag.strip() in (etag, "*") for tag in header.split(","))


def create_blueprint(db: Database, dj: DJ, cfg: Config) -> Blueprint:
    bp = Blueprint("device", __name__)

    def result(error: str | None = None):
        return jsonify({"ok": error is None, "error": error})

    @bp.get("/device/snapshot")
    def device_snapshot():
        """Everything a Device shows, read from the database alone, with a
        strong ETag and 304 on If-None-Match."""
        speakers, up_next, in_progress, series, feeds_by_id = dj.snapshot_rows()

        def serialize(ep) -> dict:
            f = feeds_by_id.get(ep["feed_id"])
            return episode_json(
                ep, f["title"] if f else "",
                f["kind"] if f else "station",
                bool(f["is_news"]) if f else False,
            )

        payload = {
            "ok": True,
            "error": None,
            "speakers": speakers,
            "up_next": [serialize(ep) for ep in up_next],
            "in_progress": [
                episode_json(ep, ep["feed_title"], ep["feed_kind"], bool(ep["feed_is_news"]))
                for ep in in_progress
            ],
            "series": [
                {
                    "feed_id": f["id"],
                    "title": f["title"],
                    "books": [
                        episode_json(b, f["title"], f["kind"], bool(f["is_news"]))
                        for b in books
                    ],
                }
                for f, books in series
            ],
        }
        raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        etag = f'"{hashlib.sha256(raw).hexdigest()}"'
        if _etag_matches(request.headers.get("If-None-Match"), etag):
            return Response(status=304, headers={"ETag": etag})
        return Response(raw, status=200, mimetype="application/json",
                        headers={"ETag": etag})

    @bp.post("/device/report")
    def device_report():
        """Single report or offline batch. Timestamps are normalized and
        clamped to server now at this boundary; batches apply oldest first
        by the parsed (pre-clamp) timestamp."""
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return result("JSON object required"), 400
        now = datetime.now(timezone.utc)
        if "reports" in body:
            raw_reports = body["reports"]
            if not isinstance(raw_reports, list):
                return result("reports must be a list"), 400
            failed: list[dict] = []
            valid: list[tuple[datetime, int, int, int, str, bool, int | None]] = []
            for idx, entry in enumerate(raw_reports):
                parsed, err = _validate_report(entry)
                if err is not None:
                    failed.append({"index": idx, "error": err})
                    continue
                episode_id, position, event, parsed_at, duration = parsed
                if db.get_episode(episode_id) is None:
                    failed.append({"index": idx, "error": "no such episode"})
                    continue
                valid.append((
                    parsed_at if parsed_at is not None else now,
                    idx, episode_id, position, event, parsed_at is not None, duration,
                ))
            valid.sort(key=lambda item: (item[0], item[1]))
            skips = 0
            for sort_dt, _idx, episode_id, position, event, has_at, duration in valid:
                at_str = format_iso_z(min(sort_dt, now)) if has_at else None
                dj.report_from_device(episode_id, position, event,
                                      at=at_str, duration=duration)
                if event == "skip":
                    skips += 1
            g.device_batch_skips = skips
            return jsonify({"ok": True, "error": None, "failed": failed})

        parsed, err = _validate_report(body)
        if err is not None:
            return result(err), 400
        episode_id, position, event, parsed_at, duration = parsed
        if db.get_episode(episode_id) is None:
            return result("no such episode"), 404
        at_str = format_iso_z(min(parsed_at, now)) if parsed_at is not None else None
        dj.report_from_device(episode_id, position, event,
                              at=at_str, duration=duration)
        return result()

    def _serialize_episodes(episodes: list) -> list[dict]:
        feeds_by_id = {f["id"]: f for f in db.list_feeds()}
        out = []
        for ep in episodes:
            f = feeds_by_id.get(ep["feed_id"])
            out.append(episode_json(
                ep, f["title"] if f else "",
                f["kind"] if f else "station",
                bool(f["is_news"]) if f else False,
            ))
        return out

    @bp.post("/device/next")
    def device_next():
        body = request.get_json(silent=True)
        if body is None:
            count = 1
        elif not isinstance(body, dict):
            return result("JSON object required"), 400
        elif "count" in body and body["count"] is not None:
            try:
                count = _parse_int(body["count"])
            except (TypeError, ValueError):
                return result("count must be a positive integer"), 400
            if count < 1:
                return result("count must be a positive integer"), 400
        else:
            count = 1
        episodes, error = dj.next_for_device(count)
        if error is not None:
            return jsonify({"ok": False, "error": error, "episodes": []})
        return jsonify({"ok": True, "error": None,
                        "episodes": _serialize_episodes(episodes)})

    @bp.post("/device/unskip")
    def device_unskip():
        """{"episode_id", "position"}: Undo after a Skip here."""
        body = request.get_json(silent=True) or {}
        try:
            episode_id = _parse_int(body["episode_id"])
            position = _parse_int(body["position"])
        except (KeyError, TypeError, ValueError):
            return result("episode_id and position (ints) required")
        if db.get_episode(episode_id) is None:
            return result("no such episode"), 404
        return result(dj.unskip_on_device(episode_id, position))

    @bp.post("/device/up_next")
    def device_up_next():
        """Edit Up Next from a Device: next, last, or move. Silent off air."""
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return result("JSON object required"), 400
        action = body.get("action")
        if action not in UP_NEXT_ACTIONS:
            return result(f"action must be one of {sorted(UP_NEXT_ACTIONS)}"), 400
        try:
            episode_id = _parse_int(body["episode_id"])
        except (KeyError, TypeError, ValueError):
            return result("episode_id (int) required"), 400
        playing_id = None
        if "playing_id" in body and body["playing_id"] is not None:
            try:
                playing_id = _parse_int(body["playing_id"])
            except (TypeError, ValueError):
                return result("playing_id must be an integer"), 400
        to = None
        if action == "move":
            try:
                to = _parse_int(body["to"])
            except (KeyError, TypeError, ValueError):
                return result("to (int) required for move"), 400
        if db.get_episode(episode_id) is None:
            return result("no such episode"), 404
        try:
            return result(dj.edit_up_next_from_device(
                action, episode_id, playing_id=playing_id, to=to))
        except Exception:
            logger.exception("device up_next action failed")
            invalidate = getattr(dj.get_player, "invalidate", None)
            if invalidate:
                invalidate()
            return result("Speaker unreachable")

    @bp.post("/device/to_speakers")
    def device_to_speakers():
        """Move listening from a Device to the speakers in one request."""
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return result("JSON object required"), 400
        try:
            episode_id = _parse_int(body["episode_id"])
            position = _parse_int(body["position"])
        except (KeyError, TypeError, ValueError):
            return result("episode_id and position (ints) required"), 400
        at_str = None
        if "at" in body and body["at"] is not None:
            try:
                parsed_at = parse_timestamp(body["at"], require_tz=True)
            except ValueError as exc:
                return result(f"invalid at: {exc}"), 400
            now = datetime.now(timezone.utc)
            at_str = format_iso_z(min(parsed_at, now))
        if db.get_episode(episode_id) is None:
            return result("no such episode"), 404
        try:
            return result(dj.to_speakers(episode_id, position, at=at_str))
        except Exception:
            logger.exception("device to_speakers failed")
            invalidate = getattr(dj.get_player, "invalidate", None)
            if invalidate:
                invalidate()
            return result("Speaker unreachable")

    @bp.post("/device/take_over")
    def device_take_over():
        """Continue here: pause the speakers (if on air) and return the
        Episode, its banked Place, and the server's UTC clock."""
        try:
            episode, position, now_iso, error = dj.take_over()
        except Exception:
            logger.exception("device take_over failed")
            invalidate = getattr(dj.get_player, "invalidate", None)
            if invalidate:
                invalidate()
            return result("Speaker unreachable")
        if error is not None:
            return result(error)
        ep_dict = None
        if episode is not None:
            f = db.get_feed(episode["feed_id"])
            ep_dict = episode_json(
                episode, f["title"] if f else "",
                f["kind"] if f else "station",
                bool(f["is_news"]) if f else False,
            )
        return jsonify({
            "ok": True, "error": None,
            "episode": ep_dict, "position": position, "now": now_iso,
        })

    return bp
