"""Opt-in sharing of starter deck results with the website's winrate page.

What leaves the machine, and nothing else
-----------------------------------------
One small JSON report per batch::

    {"v": 1, "id": "<64 hex>", "day": "2026-12-19", "batch": "<uuid4>",
     "mode": "starter", "decks": {"WB": {"w": 2, "l": 1}}}

* ``decks`` -- wins and losses per starter deck colour code. Only the ten codes
  in :data:`STARTER_CODES`; a match with an empty or unknown deck label is never
  counted.
* ``id`` -- a daily ID: SHA-256 of a random secret that never leaves this machine
  plus the UTC date. It changes every day and cannot be linked across days. The
  server only uses it for a per-day report limit and deletes it afterwards.
* ``batch`` -- a random ID so a retried report is never counted twice.

No account names, no cards, no concede data, no historic matches.

The same switch also uploads full session reports, which do carry cards and
concede data; that is a separate payload, see :mod:`analytics.session_upload`.

Why it is built this way
------------------------
* **Its own opt-in.** ``stats_sharing_enabled`` in ``calibration_config.json``,
  off by default. It is deliberately independent of the local data log: local
  logging alone never sends anything, and sharing does not need local logging.
  It has no fallback to the old ``data_logging_enabled`` flag.
* **Batched.** The website runs on Cloudflare's free tier (100k requests a day,
  shared with the whole site), so matches are summed into one open batch per UTC
  day and sent at most every :data:`BATCH_MAX_AGE_SEC`, when the day ends, or
  when the bot starts again (a batch left over from the previous run is sealed
  and sent).
* **Outbox on disk.** ``runtime/analytics/stats_outbox.json`` survives a crash or
  a restart; a sealed batch keeps its batch ID through every retry.
* **It can never break a match.** Recording only updates a small file under a
  lock; sending runs on its own daemon thread with a timeout. Every entry point
  swallows its own errors.
* **Polite on failure.** A network error retries with exponential backoff; a
  429, 503 or any other 5xx stops sending until the next UTC midnight; a 4xx
  drops the batch (it would never be accepted). Batches older than yesterday
  (UTC) are dropped because the server no longer accepts them.
* **Switching off clears it.** When the flag is off the sender deletes the
  outbox, so nothing recorded earlier is sent later.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

#: The ten Arena starter decks, as the bot spells their colour codes.
STARTER_CODES = ("WU", "WG", "UB", "UG", "WR", "BG", "RG", "BR", "WB", "UR")

FLAG_KEY = "stats_sharing_enabled"
ENDPOINT = "https://burninglotusbot.com/api/stats"
OUTBOX_FILE = "stats_outbox.json"
SECRET_FILE = "stats_share_secret"

#: Upper bound per counter per batch; the server rejects anything larger. A batch
#: that reaches it is sealed and a new one opened.
MAX_PER_FIELD = 100
#: An open batch is sealed this long after its first match.
BATCH_MAX_AGE_SEC = 2 * 3600
#: The sender wakes this often.
TICK_SEC = 60.0
REQUEST_TIMEOUT_SEC = 10.0
BACKOFF_BASE_SEC = 300.0
BACKOFF_MAX_SEC = 4 * 3600.0
#: Match IDs remembered against double counting.
SEEN_LIMIT = 200

Sender = Callable[[dict], int]

_LOCK = threading.RLock()
#: Guards reading or creating the secret; both upload threads use it.
_SECRET_LOCK = threading.Lock()
_FLAG_CACHE: dict[str, object] = {"path": None, "mtime": None, "value": False}
_LAST_ERROR_AT = 0.0
_THREAD: threading.Thread | None = None
_WAKE = threading.Event()

# Seams for the tests: a directory instead of runtime/, a fake sender, a clock.
_DIR_OVERRIDE: Path | None = None
_SENDER_OVERRIDE: Sender | None = None
_CLOCK: Callable[[], float] = time.time


# --------------------------------------------------------------------------
# Paths and the flag
# --------------------------------------------------------------------------
def _dir() -> Path:
    if _DIR_OVERRIDE is not None:
        _DIR_OVERRIDE.mkdir(parents=True, exist_ok=True)
        return _DIR_OVERRIDE
    from runtime_paths import get_runtime_root

    path = Path(get_runtime_root()) / "analytics"
    path.mkdir(parents=True, exist_ok=True)
    return path


def outbox_path() -> Path:
    return _dir() / OUTBOX_FILE


def _secret_path() -> Path:
    return _dir() / SECRET_FILE


def _config_path() -> Path:
    if _DIR_OVERRIDE is not None:
        return _DIR_OVERRIDE / "calibration_config.json"
    from runtime_paths import runtime_file

    return Path(runtime_file("config", "calibration_config.json"))


def _flag_state() -> bool | None:
    """True/False as read from the config; None when it could not be read.

    The UI rewrites the config in place, so a read can land on a half-written
    file. That must never count as "switched off" (which deletes the outbox),
    and it is not cached, so the next read sees the finished file.
    Cached by the config's mtime. No fallback to any data logging flag.
    """
    path = _config_path()
    try:
        mtime = path.stat().st_mtime
    except FileNotFoundError:
        return False
    except OSError:
        return None
    if _FLAG_CACHE["path"] == str(path) and _FLAG_CACHE["mtime"] == mtime:
        return bool(_FLAG_CACHE["value"])
    try:
        with open(path, "r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except Exception:
        return None
    value = isinstance(raw, dict) and raw.get(FLAG_KEY) is True
    _FLAG_CACHE.update({"path": str(path), "mtime": mtime, "value": value})
    return value


def is_enabled() -> bool:
    """True only when ``stats_sharing_enabled`` is literally true in the config."""
    return _flag_state() is True


def _note(message: str, *, error: bool = False) -> None:
    """Log a line; errors at most once a minute. Never raises."""
    global _LAST_ERROR_AT
    try:
        import bot_logger

        if error:
            now = time.time()
            if now - _LAST_ERROR_AT < 60.0:
                return
            _LAST_ERROR_AT = now
            bot_logger.log_error(f"STATS_SHARE: {message}")
        else:
            bot_logger.log_info(f"STATS_SHARE: {message}")
    except Exception:
        pass


# --------------------------------------------------------------------------
# Time and the daily ID (always UTC)
# --------------------------------------------------------------------------
def _utc_day(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%d")


def _yesterday(epoch: float) -> str:
    return (datetime.fromtimestamp(epoch, tz=timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")


def _next_utc_midnight(epoch: float) -> float:
    day = datetime.fromtimestamp(epoch, tz=timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0)
    return (day + timedelta(days=1)).timestamp()


def _secret() -> str:
    """A random secret, created once, that never leaves this machine.

    Only a missing (or damaged) file creates a new one. Any other read error is
    raised, so a briefly locked file never replaces the existing secret.
    """
    path = _secret_path()
    with _SECRET_LOCK:
        try:
            value = path.read_text(encoding="utf-8").strip()
            if len(value) >= 32:
                return value
        except FileNotFoundError:
            pass
        value = secrets.token_hex(32)
        path.write_text(value, encoding="utf-8")
        return value


def daily_id(day: str) -> str:
    """SHA-256 of the local secret plus the UTC date: new every day."""
    return hashlib.sha256(f"{_secret()}:{day}".encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------
# Outbox
# --------------------------------------------------------------------------
def _empty_outbox() -> dict:
    return {"v": 1, "open": None, "pending": [], "seen": [], "paused_until": 0.0,
            "loaded_by": None}


def _load() -> dict:
    try:
        with open(outbox_path(), "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict):
            raise ValueError("outbox is not an object")
    except FileNotFoundError:
        return _empty_outbox()
    except OSError:
        raise  # locked right now: an empty outbox would overwrite the queue
    except Exception:
        # A damaged outbox holds a few counters at most; start clean.
        return _empty_outbox()
    box = _empty_outbox()
    box.update({key: data.get(key, box[key]) for key in box})
    if not isinstance(box["pending"], list):
        box["pending"] = []
    if not isinstance(box["seen"], list):
        box["seen"] = []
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
        if _flag_state() is not False:
            return False
        _clear()
        return True


#: Identifies the current bot session; a batch opened under another token
#: belongs to an earlier session. Renewed by :func:`start_session`.
_PROCESS_TOKEN = uuid.uuid4().hex


def _seal(box: dict) -> None:
    """Close the open batch into a pending one with its own batch ID."""
    current = box.get("open")
    box["open"] = None
    if not isinstance(current, dict) or not current.get("decks"):
        return
    box["pending"].append({
        "batch": str(uuid.uuid4()),
        "day": current.get("day"),
        "decks": current.get("decks"),
        "attempts": 0,
        "next_try": 0.0,
    })


def _seal_due(box: dict, now: float) -> None:
    current = box.get("open")
    # A batch written by an earlier run of the bot belongs to that session.
    if box.get("loaded_by") != _PROCESS_TOKEN:
        box["loaded_by"] = _PROCESS_TOKEN
        if isinstance(current, dict):
            _seal(box)
            return
    if not isinstance(current, dict):
        return
    if current.get("day") != _utc_day(now):
        _seal(box)
    elif now - float(current.get("started") or now) >= BATCH_MAX_AGE_SEC:
        _seal(box)


# --------------------------------------------------------------------------
# Recording (called from the match-end hook)
# --------------------------------------------------------------------------
def record_match(*, match_id: str | None, mode: str, deck: str, result: str) -> bool:
    """Count one finished starter match. True when it was counted.

    Never raises. Does nothing unless sharing is switched on.
    """
    try:
        if not is_enabled():
            return False
        if str(mode or "").strip().lower() != "starter":
            return False
        code = str(deck or "").strip().upper()
        if code not in STARTER_CODES:
            return False
        if result not in ("won", "lost"):
            return False
        now = _CLOCK()
        with _LOCK:
            if not is_enabled():
                return False  # switched off meanwhile: do not recreate the outbox
            box = _load()
            if match_id:
                if match_id in box["seen"]:
                    return False
                box["seen"] = (box["seen"] + [match_id])[-SEEN_LIMIT:]
            _seal_due(box, now)
            current = box.get("open")
            if not isinstance(current, dict):
                current = {"day": _utc_day(now), "started": now, "decks": {}}
                box["open"] = current
            counts = current["decks"].setdefault(code, {"w": 0, "l": 0})
            counts["w" if result == "won" else "l"] += 1
            if counts["w"] >= MAX_PER_FIELD or counts["l"] >= MAX_PER_FIELD:
                _seal(box)
            _save(box)
        ensure_started()
        return True
    except Exception as exc:
        _note(f"record failed: {type(exc).__name__}: {exc}", error=True)
        return False


# --------------------------------------------------------------------------
# Sending
# --------------------------------------------------------------------------
def _http_send(payload: dict) -> int:
    """POST one report. Returns the HTTP status; raises on a network error."""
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


def build_payload(batch: dict) -> dict:
    return {
        "v": 1,
        "id": daily_id(str(batch["day"])),
        "day": batch["day"],
        "batch": batch["batch"],
        "mode": "starter",
        "decks": batch["decks"],
    }


def _still_wanted(batch_id: str) -> bool:
    """Whether a captured batch may still be sent.

    The sender works on copies. Switching sharing off deletes the outbox, so a
    batch that is no longer in it must not be sent, even when sharing is back on.
    """
    with _LOCK:
        return is_enabled() and any(b.get("batch") == batch_id for b in _load()["pending"])


def process_once() -> None:
    """One pass of the sender: seal what is due, send what may be sent."""
    state = _flag_state()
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
        _seal_due(box, now)
        oldest_ok = _yesterday(now)
        box["pending"] = [b for b in box["pending"]
                          if isinstance(b, dict) and str(b.get("day") or "") >= oldest_ok]
        _save(box)
        if float(box.get("paused_until") or 0.0) > now:
            return
        due = [dict(b) for b in box["pending"] if float(b.get("next_try") or 0.0) <= now]
    for batch in due:
        try:
            payload = build_payload(batch)
            if not _still_wanted(batch["batch"]):
                continue
            status = sender(payload)
            error = None
        except Exception as exc:
            status, error = None, exc
        with _LOCK:
            box = _load()
            entry = next((b for b in box["pending"] if b.get("batch") == batch["batch"]), None)
            if entry is None:
                continue
            if status is not None and 200 <= status < 300:
                box["pending"].remove(entry)
                _save(box)
                continue
            if status is not None and (status == 429 or status >= 500):
                # The website is at its limit or down: stop for the UTC day.
                box["paused_until"] = _next_utc_midnight(_CLOCK())
                _save(box)
                _note(f"server answered {status}, pausing until next UTC day")
                return
            if status is not None and status >= 400:
                # Any other 4xx will never be accepted.
                box["pending"].remove(entry)
                _save(box)
                _note(f"report rejected with {status}, dropped", error=True)
                continue
            # Network error, timeout or an unexpected 1xx/3xx: retry later with
            # the same batch ID. The other pending batches wait for the next
            # pass, which is fine: they are retried after this one's backoff.
            entry["attempts"] = int(entry.get("attempts") or 0) + 1
            delay = min(BACKOFF_BASE_SEC * (2 ** (entry["attempts"] - 1)), BACKOFF_MAX_SEC)
            entry["next_try"] = _CLOCK() + delay
            _save(box)
            reason = type(error).__name__ if error is not None else f"HTTP {status}"
            _note(f"send failed ({reason}), retry in {int(delay)} s", error=True)
            return


def _run() -> None:
    while True:
        try:
            process_once()
        except Exception as exc:
            _note(f"sender failed: {type(exc).__name__}: {exc}", error=True)
        _WAKE.wait(TICK_SEC)
        _WAKE.clear()


def ensure_started() -> None:
    """Start the background sender once per process. Never raises."""
    global _THREAD
    try:
        with _LOCK:
            if _THREAD is not None and _THREAD.is_alive():
                return
            _THREAD = threading.Thread(target=_run, name="stats-share", daemon=True)
            _THREAD.start()
    except Exception as exc:
        _note(f"could not start sender: {exc}", error=True)


def start_session() -> None:
    """At every bot start: a new session begins.

    The batch the previous session left open is sealed on the next pass and sent,
    which gives "one report per session" without needing a clean shutdown.
    """
    global _PROCESS_TOKEN
    try:
        with _LOCK:
            _PROCESS_TOKEN = uuid.uuid4().hex
        if is_enabled() and outbox_path().exists():
            ensure_started()
            _WAKE.set()
    except Exception:
        pass
