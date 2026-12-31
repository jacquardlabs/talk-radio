"""Device sync API (/device/*) — shared by the Android app and the browser
player ("Play on this device")."""
from __future__ import annotations

from datetime import datetime, timezone

from flask import Blueprint, g, jsonify, request

from config import Config
from db import Database
from dj import DJ

DEVICE_EVENTS = frozenset({"progress", "ended", "skip", "heard", "start_over"})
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


def create_blueprint(db: Database, dj: DJ, cfg: Config) -> Blueprint:
    bp = Blueprint("device", __name__)

    def result(error: str | None = None):
        return jsonify({"ok": error is None, "error": error})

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

    @bp.post("/device/next")
    def device_next():
        return result(dj.queue_rotation_pick())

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

    return bp
