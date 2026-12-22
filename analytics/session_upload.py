"""Opt-in upload of full session reports to the website's admin analytics.

Part of the same switch as the starter deck winrates (``stats_sharing_enabled``,
Settings -> Data Logging -> Share my statistics). While it is on, the bot sends
one report per bot session: the match and safety-concede records the local
"Both" HTML report is built from, plus that report's summary.

What is sent
------------
::

    {"v": 1, "install": "<32 hex>", "session": "<uuid4>",
     "started": "<ISO>", "ended": "<ISO>", "bot_version": "1.14.1",
     "report": {"matches": [...], "concedes": [...], "summary": {...}, ...}}

* ``install`` -- SHA-256 of the local secret (``stats_share_secret``, which never
  leaves this machine), cut to 32 hex. The same for every session of this
  install, so the admin page can group them, but not an account name.
* ``session`` -- random, new at every bot start.
* Match ids are replaced by a hash with the local secret, so matches and their
  safety concedes still join up but the Arena id is not sent.
* No account names, screen names, file paths or log lines.

How it is sent
--------------
* At every bot start the previous session is closed and queued
  (``session_outbox.json``), so a crash loses nothing.
* A running session is also sent every :data:`LIVE_INTERVAL_SEC`; the server
  replaces the stored copy, so a long run shows up before it ends.
* Its own background thread, 15 s timeout, retry with backoff; ``429``/``5xx``
  pauses sending until the next UTC day; a queued session older than
  :data:`MAX_PENDING_AGE_SEC` is dropped. Switching sharing off deletes the queue,
  and nothing captured before that is sent afterwards.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from analytics import stats_share

ENDPOINT = "https://burninglotusbot.com/api/sessions"
OUTBOX_FILE = "session_outbox.json"
LIVE_INTERVAL_SEC = 2 * 3600
TICK_SEC = 60.0
REQUEST_TIMEOUT_SEC = 15.0
BACKOFF_BASE_SEC = 300.0
BACKOFF_MAX_SEC = 4 * 3600.0
MAX_PENDING_AGE_SEC = 7 * 86400
#: Stay under the server's 1 MB body limit.
MAX_BODY_BYTES = 950_000

_LOCK = threading.RLock()
_WAKE = threading.Event()
_THREAD: threading.Thread | None = None

# Test seams.
_SENDER_OVERRIDE = None
_CLOCK = time.time
_RECORDS_OVERRIDE = None  # callable -> (matches, concedes)


def is_enabled() -> bool:
    return stats_share.is_enabled()


def outbox_path() -> Path:
    return stats_share._dir() / OUTBOX_FILE


def install_id() -> str:
    return hashlib.sha256(f"install:{stats_share._secret()}".encode("utf-8")).hexdigest()[:32]


def _match_hash(match_id) -> str | None:
    if not match_id:
        return None
    raw = f"{stats_share._secret()}:match:{match_id}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat(timespec="seconds")


def _bot_version() -> str:
    try:
        from version import __version__

        return str(__version__)
    except Exception:
        return ""


# --------------------------------------------------------------------------
# Outbox
# --------------------------------------------------------------------------
def _empty() -> dict:
    return {"v": 1, "current": None, "pending": [], "paused_until": 0.0, "last_live": 0.0}


def _load() -> dict:
    try:
        with open(outbox_path(), "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict):
            raise ValueError("not an object")
    except FileNotFoundError:
        return _empty()
    except OSError:
        raise  # locked right now: an empty outbox would overwrite the queue
    except Exception:
        return _empty()
    box = _empty()
    box.update({key: data.get(key, box[key]) for key in box})
    if not isinstance(box["pending"], list):
        box["pending"] = []
    if box["current"] is not None and not isinstance(box["current"], dict):
        box["current"] = None
    return box


def _save(box: dict) -> None:
    path = outbox_path()
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(box, handle, separators=(",", ":"))
        handle.flush()
        try:
            os.fsync(handle.fileno())
        except OSError:
            pass
    os.replace(tmp, path)


def _clear() -> None:
    try:
        os.unlink(outbox_path())
    except FileNotFoundError:
        pass


def discard_if_off() -> bool:
    """Delete the outbox while sharing is off. True when none is left.

    The flag is read under the lock, so an outbox created after sharing was
    switched back on is never deleted. An unreadable flag deletes nothing.
    """
    with _LOCK:
        if stats_share._flag_state() is not False:
            return False
        _clear()
        return True


def _new_current(now: float) -> dict:
    return {"session": str(uuid.uuid4()), "started": now}


def _back_off(entry: dict) -> None:
    """Count one failed attempt and set when the entry may be tried again."""
    entry["attempts"] = int(entry.get("attempts") or 0) + 1
    delay = min(BACKOFF_BASE_SEC * (2 ** (entry["attempts"] - 1)), BACKOFF_MAX_SEC)
    entry["next_try"] = _CLOCK() + delay


# --------------------------------------------------------------------------
# Payload
# --------------------------------------------------------------------------
def _read_records() -> tuple[list[dict], list[dict]]:
    if _RECORDS_OVERRIDE is not None:
        return _RECORDS_OVERRIDE()
    import analytics.data_log as data_log

    # strict: a failed read must not look like an empty session.
    return data_log.read_matches(strict=True), data_log.read_safety_concedes(strict=True)


def _in_window(record: dict, started: float, ended: float) -> bool:
    try:
        epoch = float(record.get("epoch"))
    except (TypeError, ValueError):
        return False
    return started <= epoch <= ended


def _scrub(record: dict) -> dict:
    out = dict(record)
    if "match_id" in out:
        out["match_id"] = _match_hash(out.get("match_id"))
    return out


def build_payload(session: str, started: float, ended: float) -> dict | None:
    """The upload for one session window, or None when it holds no records."""
    from analytics import report

    all_matches, all_concedes = _read_records()
    matches = [_scrub(r) for r in all_matches if _in_window(r, started, ended)]
    concedes = [_scrub(r) for r in all_concedes if _in_window(r, started, ended)]
    if not matches and not concedes:
        return None

    def assemble() -> dict:
        return {
            "v": 1,
            "install": install_id(),
            "session": session,
            "started": _iso(started),
            "ended": _iso(ended),
            "bot_version": _bot_version(),
            "report": {
                "generated": _iso(ended),
                "range": {"from": _iso(started)[:10], "to": _iso(ended)[:10]},
                "dataset": "both",
                "show": {"matches": True, "concedes": True},
                "matches": matches,
                "concedes": concedes,
                "summary": {
                    "matches": report.summarise_matches(matches),
                    "concedes": report.summarise_concedes(concedes),
                },
            },
        }

    payload = assemble()
    # A very long session: drop the oldest concede snapshots first (the largest
    # records), then the oldest matches, until it fits the server's limit.
    while len(json.dumps(payload, separators=(",", ":")).encode("utf-8")) > MAX_BODY_BYTES:
        if concedes:
            del concedes[: max(1, len(concedes) // 4)]
        elif len(matches) > 1:
            del matches[: max(1, len(matches) // 4)]
        else:
            return None
        payload = assemble()
    return payload


def _http_send(payload: dict) -> int:
    import urllib.error
    import urllib.request

    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(
        ENDPOINT, data=body, method="POST",
        headers={"content-type": "application/json", "user-agent": "BurningLotusBot"},
    )
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SEC) as response:
            return int(response.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code)


# --------------------------------------------------------------------------
# Sender
# --------------------------------------------------------------------------
def _still_wanted(session: str) -> bool:
    """Whether a captured session may still be sent.

    The sender works on copies. Switching sharing off deletes the outbox, so a
    session that is no longer in it must not be sent, even when sharing is back
    on. A live session that was queued meanwhile still counts.
    """
    with _LOCK:
        if not is_enabled():
            return False
        box = _load()
        return any(isinstance(e, dict) and e.get("session") == session
                   for e in [box["current"], *box["pending"]])


def _send(sender, entry: dict) -> str:
    """'ok', 'drop', 'pause', 'retry' or 'stale' for one session window."""
    try:
        payload = build_payload(str(entry["session"]), float(entry["started"]), float(entry["ended"]))
    except OSError as exc:
        # The records or the secret could not be read right now.
        stats_share._note(f"session report could not be read: {type(exc).__name__}: {exc}", error=True)
        return "retry"
    except Exception as exc:
        stats_share._note(f"session report could not be built: {type(exc).__name__}: {exc}", error=True)
        return "drop"
    if payload is None:
        return "ok"  # nothing recorded in that window: nothing to send
    try:
        if not _still_wanted(str(entry["session"])):
            return "stale"
    except OSError as exc:
        # Without the outbox there is no consent check, so nothing is sent.
        stats_share._note(f"session outbox could not be read: {type(exc).__name__}: {exc}", error=True)
        return "retry"
    try:
        status = sender(payload)
    except Exception:
        return "retry"
    if 200 <= status < 300:
        return "ok"
    if status == 429 or status >= 500:
        return "pause"
    if status >= 400:
        stats_share._note(f"session report rejected with {status}, dropped", error=True)
        return "drop"
    return "retry"


def process_once() -> None:
    state = stats_share._flag_state()
    if state is None:
        return  # config unreadable right now: neither send nor delete
    if state is False:
        discard_if_off()
        return
    sender = _SENDER_OVERRIDE or _http_send
    now = _CLOCK()
    with _LOCK:
        if not is_enabled():
            return  # switched off since the check above
        box = _load()
        if box["current"] is None:
            box["current"] = _new_current(now)
        box["pending"] = [p for p in box["pending"]
                          if isinstance(p, dict) and now - float(p.get("ended") or 0) <= MAX_PENDING_AGE_SEC]
        _save(box)
        if float(box.get("paused_until") or 0.0) > now:
            return
        due = [dict(p) for p in box["pending"] if float(p.get("next_try") or 0.0) <= now]
        live = None
        current = box["current"]
        if (now - float(box.get("last_live") or 0.0) >= LIVE_INTERVAL_SEC
                and float(current.get("next_try") or 0.0) <= now):
            live = {"session": current["session"], "started": current["started"], "ended": now}

    for entry in due:
        outcome = _send(sender, entry)
        if outcome == "stale":
            continue
        with _LOCK:
            box = _load()
            stored = next((p for p in box["pending"] if p.get("session") == entry["session"]), None)
            if stored is None:
                continue
            if outcome in ("ok", "drop"):
                box["pending"].remove(stored)
            elif outcome == "pause":
                box["paused_until"] = stats_share._next_utc_midnight(_CLOCK())
                _save(box)
                stats_share._note("session upload paused until next UTC day")
                return
            else:
                _back_off(stored)
                _save(box)
                return
            _save(box)

    if live is not None:
        outcome = _send(sender, live)
        if outcome == "stale":
            return
        with _LOCK:
            box = _load()
            current = box["current"]
            if current is None:
                return  # switched off during the send: leave the outbox deleted
            if outcome == "pause":
                box["paused_until"] = stats_share._next_utc_midnight(_CLOCK())
            elif current.get("session") != live["session"]:
                return  # a new session began meanwhile and has its own schedule
            elif outcome == "retry":
                _back_off(current)
            else:
                box["last_live"] = _CLOCK()
                current.pop("attempts", None)
                current.pop("next_try", None)
            _save(box)


def _run() -> None:
    while True:
        try:
            process_once()
        except Exception as exc:
            stats_share._note(f"session upload failed: {type(exc).__name__}: {exc}", error=True)
        _WAKE.wait(TICK_SEC)
        _WAKE.clear()


def ensure_started() -> None:
    global _THREAD
    try:
        with _LOCK:
            if _THREAD is not None and _THREAD.is_alive():
                return
            _THREAD = threading.Thread(target=_run, name="session-upload", daemon=True)
            _THREAD.start()
    except Exception:
        pass


def open_session() -> bool:
    """When sharing is switched on: open a session now, unless one is open.

    True when a session is open afterwards. On False the sender thread opens one
    on a later tick.

    The sender thread would only do so on its next tick, and a match recorded
    before that would lie outside every session.
    """
    opened = False
    try:
        with _LOCK:
            if is_enabled():
                box = _load()
                if box["current"] is None:
                    box["current"] = _new_current(_CLOCK())
                    _save(box)
                opened = True
    except Exception as exc:
        stats_share._note(f"could not open a session: {type(exc).__name__}: {exc}", error=True)
    ensure_started()
    return opened


def start_session() -> None:
    """At every bot start: close the previous session and open a new one."""
    try:
        if not is_enabled():
            return
        now = _CLOCK()
        with _LOCK:
            if not is_enabled():
                return  # switched off meanwhile: do not recreate the outbox
            box = _load()
            current = box.get("current")
            if isinstance(current, dict) and current.get("session"):
                box["pending"].append({"session": current["session"],
                                       "started": float(current.get("started") or now),
                                       "ended": now})
            box["current"] = _new_current(now)
            box["last_live"] = now  # the first live send is one interval in
            _save(box)
        ensure_started()
        _WAKE.set()
    except Exception:
        pass
