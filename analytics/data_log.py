"""Offline, append-only data logging for match reports and safety-concede events.

Why it is built this way
------------------------
* **Its own folder.** Everything lands in ``runtime/analytics/``. ``runtime/logs/bot.log``
  is truncated every time the bot starts and Arena's ``Player.log`` is recycled on
  each client launch -- on 2026-11-28 that destroyed a night of evidence before it
  could be read. These files are never touched by either.
* **Append, flush, fsync.** One JSON object per line. A crash costs at most the
  event in flight, and the file stays readable line by line. Events are rare
  (a match end, a concession), so the fsync cost is irrelevant.
* **Off by default.** The toggle lives in the bot's config (Settings -> Data
  Logging). A disabled logger does no file I/O at all.
* **No network, no model.** Card names come from the local card database
  (``AI.Utilities.CardInfo.get_card_info_local``); the report generator reads only
  these files.
* **It can never break a match.** Every public entry point swallows its own
  errors; a failure is reported at most once a minute and the bot carries on.

Schemas
-------
``matches.jsonl`` -- one line per match::

    {"ts": "...", "epoch": 1764..., "match_id": "...",
     "mode": "starter|historic", "deck": "WB", "opponent_deck": "inferred WU",
     "opponent_colours": "WU", "opponent_cards": ["..."], "duration_sec": 412.3,
     "result": "won|lost|unknown", "turns": 12, "safety_concede": false,
     "on_play": true}

``safety_concedes.jsonl`` -- one line per claimed concession, with the board at
that moment::

    {"ts": "...", "match_id": "...", "reason": "...",
     "mode": "starter", "deck": "WB", "opponent_deck": "inferred WU",
     "hand": [...], "outside_hand": [...], "top_revealed": false,
     "battlefield": [...], "opponent_battlefield": [...],
     "stack": [...], "opponent_stack": [...],
     "target_in_progress": false, "choice_on_stack": false}

Card entries are ``{"grp_id": 94126, "name": "Temple of Enlightenment"}``; a card
missing from the local database keeps its grpId and gets ``"name": null``.
Opponent decks are inferred from the colours of the cards actually seen -- Arena
does not publish the opponent's decklist, so the field is labelled "inferred".
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path

MATCHES_FILE = "matches.jsonl"
SAFETY_FILE = "safety_concedes.jsonl"
REPORTS_DIR = "reports"

_LOCK = threading.Lock()
_ENABLED_CACHE: dict[str, object] = {"path": None, "mtime": None, "value": {}}
_LAST_ERROR_AT = 0.0
_CARD_NAME_CACHE: dict[int, str | None] = {}

#: The two datasets are independent: each has its own config flag, its own file
#: and its own report, so one can be recorded, switched off and exported without
#: touching the other.
DATASET_MATCHES = "matches"
DATASET_SAFETY = "safety"
DATASETS = (DATASET_MATCHES, DATASET_SAFETY)
_FLAG_KEYS = {
    DATASET_MATCHES: "data_logging_matches_enabled",
    DATASET_SAFETY: "data_logging_safety_enabled",
}
#: The single flag this started with; when only it exists, it applies to both.
_LEGACY_FLAG = "data_logging_enabled"

# Zone names as Arena spells them in GRE payloads.
ZONE_HAND = "ZoneType_Hand"
ZONE_BATTLEFIELD = "ZoneType_Battlefield"
ZONE_STACK = "ZoneType_Stack"
ZONE_GRAVEYARD = "ZoneType_Graveyard"
ZONE_EXILE = "ZoneType_Exile"
ZONE_LIBRARY = "ZoneType_Library"

# Enough to characterise a board without writing a novel every concession.
_MAX_CARDS_PER_ZONE = 40


# --------------------------------------------------------------------------
# Paths and the enable flag
# --------------------------------------------------------------------------
def analytics_dir() -> Path:
    """The logger's own folder, created on demand.

    Resolved through runtime_paths so the test suite's redirect applies and the
    live bot writes under its own ``runtime/``.
    """
    from runtime_paths import get_runtime_root

    path = Path(get_runtime_root()) / "analytics"
    path.mkdir(parents=True, exist_ok=True)
    return path


def matches_path() -> Path:
    return analytics_dir() / MATCHES_FILE


def safety_path() -> Path:
    return analytics_dir() / SAFETY_FILE


def reports_dir() -> Path:
    path = analytics_dir() / REPORTS_DIR
    path.mkdir(parents=True, exist_ok=True)
    return path


def _config_path() -> Path:
    from runtime_paths import runtime_file

    return Path(runtime_file("config", "calibration_config.json"))


def _flags() -> dict:
    """Per-dataset on/off, cached by config mtime so the UI is instant.

    Falls back to the original single flag when the split keys are absent, so an
    install that had logging on keeps working after the update.
    """
    path = _config_path()
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return {dataset: False for dataset in DATASETS}
    if _ENABLED_CACHE["path"] == str(path) and _ENABLED_CACHE["mtime"] == mtime:
        return dict(_ENABLED_CACHE["value"])  # type: ignore[arg-type]
    raw = {}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            raw = json.load(handle) or {}
    except Exception:
        raw = {}
    legacy = bool(raw.get(_LEGACY_FLAG, False))
    flags = {}
    for dataset in DATASETS:
        key = _FLAG_KEYS[dataset]
        flags[dataset] = bool(raw[key]) if key in raw else legacy
    _ENABLED_CACHE.update({"path": str(path), "mtime": mtime, "value": dict(flags)})
    return flags


def is_enabled(dataset: str | None = None) -> bool:
    """True when that dataset is switched on.

    ``is_enabled()`` with no argument answers "any dataset", which is what the
    hot paths ask before doing any work.
    """
    flags = _flags()
    if dataset is None:
        on = any(flags.values())
    else:
        on = bool(flags.get(str(dataset), False))
    if on:
        return True
    # Sharing statistics uploads the session's records (analytics/session_upload.py),
    # so it records both datasets locally even with local logging off.
    try:
        from analytics import stats_share

        return dataset in (None, *DATASETS) and stats_share.is_enabled()
    except Exception:
        return False


def _note_error(exc: Exception) -> None:
    """Report a logging failure at most once a minute, and never raise."""
    global _LAST_ERROR_AT
    now = time.time()
    if now - _LAST_ERROR_AT < 60.0:
        return
    _LAST_ERROR_AT = now
    try:
        import bot_logger

        bot_logger.log_error(f"DATA_LOG_FAILED: {type(exc).__name__}: {exc}")
    except Exception:
        pass


def _append(filename: str, record: dict, dataset: str) -> bool:
    """Append one JSON line, flushed and fsynced. False when nothing was written."""
    try:
        if not is_enabled(dataset):
            return False
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        target = analytics_dir() / filename
        with _LOCK:
            with open(target, "a", encoding="utf-8", newline="\n") as handle:
                handle.write(line + "\n")
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError:
                    pass
        return True
    except Exception as exc:  # never let logging break a match
        _note_error(exc)
        return False


def _now() -> tuple[str, float]:
    now = time.time()
    return datetime.fromtimestamp(now).astimezone().isoformat(timespec="seconds"), now


# --------------------------------------------------------------------------
# Cards
# --------------------------------------------------------------------------
def card_label(grp_id) -> dict:
    """{"grp_id": int, "name": str|None} using the local card database only."""
    try:
        key = int(grp_id)
    except (TypeError, ValueError):
        return {"grp_id": None, "name": None}
    if key not in _CARD_NAME_CACHE:
        name = None
        try:
            from AI.Utilities.CardInfo import get_card_info_local

            info = get_card_info_local(key)
            if isinstance(info, dict):
                name = info.get("name") or None
        except Exception:
            name = None
        _CARD_NAME_CACHE[key] = name
    return {"grp_id": key, "name": _CARD_NAME_CACHE[key]}


def _object_index(state) -> dict:
    index = {}
    try:
        for obj in state.get_game_objects() or []:
            if isinstance(obj, dict) and obj.get("instanceId") is not None:
                index[int(obj["instanceId"])] = obj
    except Exception:
        return {}
    return index


def _zone_cards(state, zone_type: str, seat, index: dict) -> list[dict]:
    """One seat's cards in one zone.

    Arena's merged state can hold a single zone shared by both players -- on
    2026-12-02 the battlefield came back identical for both seats, 40 cards each
    -- so the seat filter has to be applied to the OBJECTS, not to the zone.
    """
    try:
        zone = state.get_zone(zone_type, seat)
    except Exception:
        return []
    if not isinstance(zone, dict):
        return []
    zone_id = zone.get("zoneId")
    cards = []
    for instance_id in zone.get("objectInstanceIds") or []:
        obj = index.get(int(instance_id)) if instance_id is not None else None
        if not isinstance(obj, dict):
            continue
        owner = obj.get("ownerSeatId")
        if seat is not None and owner is not None:
            try:
                if int(owner) != int(seat):
                    continue
            except (TypeError, ValueError):
                pass
        obj_zone = obj.get("zoneId")
        if zone_id is not None and obj_zone is not None:
            try:
                if int(obj_zone) != int(zone_id):
                    continue
            except (TypeError, ValueError):
                pass
        cards.append(card_label(obj.get("grpId")))
        if len(cards) >= _MAX_CARDS_PER_ZONE:
            break
    return cards


def _opponent_seat(state, my_seat) -> int | None:
    try:
        for player in state.get_players() or []:
            seat = player.get("systemSeatNumber")
            if seat is not None and seat != my_seat:
                return int(seat)
    except Exception:
        pass
    return None


def _top_of_library_revealed(state, seat) -> bool:
    """Best effort: is the top card of my library known to me?

    Arena marks revealed cards with ``visibility`` on the object; the zone itself
    does not carry it. Any visible object in my library means something is on top
    and known.
    """
    try:
        zone = state.get_zone(ZONE_LIBRARY, seat)
        if not isinstance(zone, dict):
            return False
        if str(zone.get("visibility", "")).lower().endswith("visible"):
            return True
        ids = zone.get("objectInstanceIds") or []
        if not ids:
            return False
        index = _object_index(state)
        obj = index.get(int(ids[0]))
        return isinstance(obj, dict) and "visible" in str(obj.get("visibility", "")).lower()
    except Exception:
        return False


def _colours_of(cards: list[dict]) -> str:
    """Rough colour identity of a card list, from the local database when known."""
    letters = []
    for card in cards:
        name = card.get("name")
        if not name:
            continue
        try:
            from AI.Utilities.CardInfo import get_card_info_local

            info = get_card_info_local(card.get("grp_id")) or {}
            for colour in info.get("colors") or []:
                letter = str(colour).replace("CardColor_", "")[:1].upper()
                if letter and letter not in letters:
                    letters.append(letter)
        except Exception:
            continue
    order = "WUBRG"
    return "".join(sorted(letters, key=order.find))


# --------------------------------------------------------------------------
# Records
# --------------------------------------------------------------------------
def record_match(
    *,
    match_id=None,
    mode="",
    deck="",
    duration_sec=0.0,
    result="unknown",
    turns=None,
    safety_concede=False,
    opponent_cards=None,
    on_play=None,
) -> bool:
    """Write one match line. Safe to call from any thread; never raises."""
    try:
        ts, epoch = _now()
        opponent_cards = list(opponent_cards or [])[:_MAX_CARDS_PER_ZONE]
        colours = _colours_of(opponent_cards)
        record = {
            "ts": ts,
            "epoch": epoch,
            "match_id": str(match_id) if match_id else None,
            "mode": str(mode or ""),
            "deck": str(deck or ""),
            "opponent_deck": f"inferred {colours}" if colours else "unknown",
            "opponent_colours": colours,
            "opponent_cards": [c.get("name") for c in opponent_cards if c.get("name")],
            "duration_sec": round(float(duration_sec or 0.0), 1),
            "result": str(result or "unknown"),
            "turns": turns,
            "safety_concede": bool(safety_concede),
            # True = took turn 1 (on the play), False = on the draw, None = unknown
            # (a match joined mid-game never shows turn 1).
            "on_play": None if on_play is None else bool(on_play),
        }
        return _append(MATCHES_FILE, record, DATASET_MATCHES)
    except Exception as exc:
        _note_error(exc)
        return False


def record_safety_concede(
    *,
    reason="",
    match_id=None,
    mode="",
    deck="",
    state=None,
    my_seat=None,
    target_in_progress=False,
    choice_on_stack=False,
) -> bool:
    """Snapshot the board and write one concession line. Never raises."""
    try:
        cards = {"battlefield": [], "opponent_battlefield": [], "hand": [],
                 "outside_hand": [], "stack": [], "opponent_stack": []}
        opponent = None
        top_revealed = False
        if state is not None:
            index = _object_index(state)
            seat = int(my_seat) if my_seat is not None else None
            opponent = _opponent_seat(state, seat)
            cards["hand"] = _zone_cards(state, ZONE_HAND, seat, index)
            cards["battlefield"] = _zone_cards(state, ZONE_BATTLEFIELD, seat, index)
            cards["stack"] = _zone_cards(state, ZONE_STACK, seat, index)
            cards["opponent_battlefield"] = _zone_cards(state, ZONE_BATTLEFIELD, opponent, index)
            cards["opponent_stack"] = _zone_cards(state, ZONE_STACK, opponent, index)
            # "Outside the hand": anything on the board of playable zones that is
            # not the hand -- graveyard and exile, in the order they are asked for.
            cards["outside_hand"] = (
                _zone_cards(state, ZONE_GRAVEYARD, seat, index)
                + _zone_cards(state, ZONE_EXILE, seat, index)
            )
            top_revealed = _top_of_library_revealed(state, seat)

        colours = _colours_of(cards["opponent_battlefield"] + cards["opponent_stack"])
        ts, epoch = _now()
        record = {
            "ts": ts,
            "epoch": epoch,
            "match_id": str(match_id) if match_id else None,
            "reason": str(reason or ""),
            "mode": str(mode or ""),
            "deck": str(deck or ""),
            "opponent_deck": f"inferred {colours}" if colours else "unknown",
            "hand": cards["hand"],
            "outside_hand": cards["outside_hand"],
            "top_revealed": bool(top_revealed),
            "battlefield": cards["battlefield"],
            "opponent_battlefield": cards["opponent_battlefield"],
            "stack": cards["stack"],
            "opponent_stack": cards["opponent_stack"],
            "target_in_progress": bool(target_in_progress),
            "choice_on_stack": bool(choice_on_stack),
        }
        return _append(SAFETY_FILE, record, DATASET_SAFETY)
    except Exception as exc:
        _note_error(exc)
        return False


# --------------------------------------------------------------------------
# Reading (used by the report generator)
# --------------------------------------------------------------------------
def read_jsonl(path: Path, *, strict: bool = False) -> list[dict]:
    """Every well-formed record in the file; bad lines are skipped, not fatal.

    A missing file is an empty dataset. Any other read error returns what was
    read so far, or is raised when ``strict`` is set, for callers that must not
    mistake a failed read for "nothing recorded".
    """
    records = []
    try:
        # errors="replace": one torn character costs at most its line.
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if isinstance(item, dict):
                    records.append(item)
    except FileNotFoundError:
        return []
    except OSError as exc:
        if strict:
            raise
        _note_error(exc)
    return records


def read_matches(*, strict: bool = False) -> list[dict]:
    return read_jsonl(matches_path(), strict=strict)


def read_safety_concedes(*, strict: bool = False) -> list[dict]:
    return read_jsonl(safety_path(), strict=strict)
