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
     "target_in_progress": false, "choice_on_stack": false,
     "schema": 2, "my_seat": 1,
     "prompt": {"decision": "select_n", "evidence": "local SelectNReq",
                "reason": "...", "age_sec": 30.0},
     "turn": {"turn_number": 7, "phase": "Phase_Main1", "step": null,
              "active_player": 1, "priority_player": 1, "decision_player": 1},
     "life": {"me": 14, "opponent": 9},
     "pending_request": {"type": "SelectNReq", "msg_id": 140, "game_state_id": 100,
                         "prompt_id": 10, "body": {...}, "objects": {"291": {...}}}}

Schema 3 (also 2026-12-16) breaks "outside the hand" down per zone, for both
players (the opponent's keys are prefixed ``opponent_``)::

     "game_state_id": 101,
     "zones": {"graveyard": [...], "exile": [...],
               "library_known": [{..., "position": 0, "visibility": "Public"}],
               "revealed": [...], "pending": [{..., "seat": 1}], "command": [...],
               "opponent_graveyard": [...], ...},
     "zone_counts": {"hand": 3, "library": 41, "graveyard": 6, "exile": 0,
                     "battlefield": 9, "opponent_hand": 4, ...},
     "castable": [{..., "zone": "graveyard", "can": ["Cast"]}, ...]}

``castable`` is Arena's own list of what our seat may do right now (mana
abilities left out), from any zone; zone entries carry the same ``"can"`` list.
``library_known`` holds only library cards someone can see -- a revealed or
looked-at card -- with position 0 the top. ``pending`` holds what is mid-cast.
``outside_hand`` (graveyard + exile, unsplit) is kept for older reports.

The fields from ``schema`` on were added on 2026-12-16; older lines lack them.
Join a line to its screenshot in ``runtime/concedes/*/incident.json`` by match_id.

Card entries are ``{"grp_id": 94126, "name": "Temple of Enlightenment",
"instance_id": 312}``; a card missing from the local database keeps its grpId and
gets ``"name": null``. Abilities on the stack add ``"kind": "ability"`` and
``"source_grp_id"`` and are named after their source card; tokens add
``"kind": "token"`` and are named from their subtypes and stats.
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


def _value(field):
    """Arena writes power/toughness as {"value": 3}; older payloads as a bare int."""
    if isinstance(field, dict):
        field = field.get("value")
    return field if isinstance(field, int) else None


def _token_name(obj: dict) -> str:
    """"Cat token 1/1" from the token's own subtypes and stats.

    Tokens are not in the local card database and their ``name`` field is a
    localisation number, but every token object carries its subtypes and stats.
    """
    subtypes = [str(s).replace("SubType_", "") for s in obj.get("subtypes") or []]
    if not subtypes:
        subtypes = [str(t).replace("CardType_", "") for t in obj.get("cardTypes") or []]
    label = " ".join(subtypes) or "Unknown"
    power, toughness = _value(obj.get("power")), _value(obj.get("toughness"))
    stats = f" {power}/{toughness}" if power is not None and toughness is not None else ""
    return f"{label} token{stats}"


def object_label(obj: dict) -> dict:
    """A card entry for one game object, naming abilities and tokens too.

    * Cards: ``{"grp_id", "name", "instance_id"}`` as before.
    * Abilities on the stack (``GameObjectType_Ability``): ``grpId`` is an ability
      id the card database does not know -- every opponent stack entry recorded
      6-16 Dec came out unnamed for that reason. They are named after the card
      in ``objectSourceGrpId``: ``"Ajani's Pridemate (ability)"``.
    * Tokens: named from their subtypes and stats, plus the source card.
    """
    entry = card_label(obj.get("grpId"))
    try:
        entry["instance_id"] = int(obj["instanceId"])
    except (KeyError, TypeError, ValueError):
        entry["instance_id"] = None
    kind = str(obj.get("type") or "")
    source = card_label(obj.get("objectSourceGrpId")) if obj.get("objectSourceGrpId") else None
    if kind == "GameObjectType_Ability":
        entry["kind"] = "ability"
        if source and source["grp_id"] is not None:
            entry["source_grp_id"] = source["grp_id"]
            entry["name"] = f"{source['name']} (ability)" if source["name"] else None
    elif kind == "GameObjectType_Token":
        entry["kind"] = "token"
        if not entry["name"]:
            entry["name"] = _token_name(obj)
        if source and source["grp_id"] is not None:
            entry["source_grp_id"] = source["grp_id"]
            if source["name"]:
                entry["name"] += f" (from {source['name']})"
    return entry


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
        cards.append(object_label(obj))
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


# Zones broken out individually (schema 3). Hand, battlefield and stack keep
# their own top-level fields; limbo, sideboard and suppressed are noise for
# stall analysis (limbo alone holds every card that ever left play).
_ZONE_KEYS = {
    "ZoneType_Graveyard": "graveyard",
    "ZoneType_Exile": "exile",
    "ZoneType_Library": "library_known",
    "ZoneType_Revealed": "revealed",
    "ZoneType_Pending": "pending",
    "ZoneType_Command": "command",
}
# Zones Arena shares between both players, split here by each object's owner.
_OWNER_SPLIT_ZONES = {"ZoneType_Battlefield", "ZoneType_Exile", "ZoneType_Command"}
_COUNTED_ZONES = {
    "ZoneType_Hand": "hand", "ZoneType_Library": "library", "ZoneType_Graveyard": "graveyard",
    "ZoneType_Exile": "exile", "ZoneType_Battlefield": "battlefield",
}
# Mana abilities are offered for every untapped land on every priority; they say
# nothing about a stall and would bury the rest.
_SKIPPED_ACTIONS = {"ActionType_Activate_Mana", "ActionType_Pass", "ActionType_FloatMana"}


def _zones_by_id(state) -> dict:
    try:
        zones = state.get_full_state().get("zones") or []
    except Exception:
        return {}
    by_id = {}
    for zone in zones:
        if isinstance(zone, dict) and zone.get("zoneId") is not None:
            try:
                by_id[int(zone["zoneId"])] = zone
            except (TypeError, ValueError):
                continue
    return by_id


def _available_actions(state, seat) -> tuple[dict, dict]:
    """({instance_id: ["Cast", "Activate", ...]}, {instance_id: grpId}) for our seat.

    This is the state's ``actions`` list -- Arena's verdict on what each seat may
    do -- so a card in the graveyard or exile that shows up here really is
    castable from there right now (flashback, escape, adventure, foretell...).
    """
    try:
        actions = state.get_actions() or []
    except Exception:
        return {}, {}
    found: dict[int, list[str]] = {}
    grp_ids: dict[int, int] = {}
    for entry in actions:
        if not isinstance(entry, dict):
            continue
        if seat is not None and entry.get("seatId") not in (None, seat):
            continue
        action = entry.get("action") if isinstance(entry.get("action"), dict) else entry
        kind = str(action.get("actionType") or "")
        instance_id = action.get("instanceId")
        if kind in _SKIPPED_ACTIONS or not isinstance(instance_id, int):
            continue
        label = kind.replace("ActionType_", "")
        if label not in found.setdefault(instance_id, []):
            found[instance_id].append(label)
        if action.get("grpId") is not None:
            grp_ids.setdefault(instance_id, action.get("grpId"))
    return found, grp_ids


def _zone_breakdown(state, seat, opponent, index: dict) -> tuple[dict, dict, list]:
    """(zones, zone_counts, castable) -- see the module docstring for the shape."""
    zones_by_id = _zones_by_id(state)
    actions, action_grp_ids = _available_actions(state, seat)
    zones: dict[str, list] = {}
    counts: dict[str, int] = {}
    zone_of: dict[int, str] = {}

    def _prefix(owner) -> str | None:
        if owner is None:
            return ""          # shared zone (pending, stack)
        if seat is not None and owner == seat:
            return ""
        if opponent is not None and owner == opponent:
            return "opponent_"
        return None            # a seat we cannot place

    def _emit(kind: str, zone_id, prefix: str, ids: list) -> None:
        if kind in _COUNTED_ZONES:
            counts[prefix + _COUNTED_ZONES[kind]] = len(ids)
        short = kind.replace("ZoneType_", "").lower()
        for instance_id in ids:
            zone_of[instance_id] = prefix + short
        key = _ZONE_KEYS.get(kind)
        if not key:
            return
        entries = []
        if kind == "ZoneType_Library":
            # Library objects are only sent when someone can see them: a revealed
            # top card, a looked-at card. Position 0 is the top; None means Arena
            # sent the object without placing it in the library's order.
            for obj in index.values():
                if obj.get("zoneId") != zone_id:
                    continue
                if str(obj.get("visibility", "")) == "Visibility_Hidden":
                    continue
                entry = object_label(obj)
                entry["position"] = ids.index(obj["instanceId"]) if obj.get("instanceId") in ids else None
                entry["visibility"] = str(obj.get("visibility", "")).replace("Visibility_", "") or None
                entries.append(entry)
            entries.sort(key=lambda e: (e["position"] is None, e["position"] or 0))
        else:
            for instance_id in ids:
                obj = index.get(instance_id)
                if isinstance(obj, dict):
                    entry = object_label(obj)
                    if kind == "ZoneType_Pending":
                        entry["seat"] = obj.get("controllerSeatId", obj.get("ownerSeatId"))
                    entries.append(entry)
        for entry in entries:
            if entry.get("instance_id") in actions:
                entry["can"] = actions[entry["instance_id"]]
        if entries:
            zones[prefix + key] = entries[:_MAX_CARDS_PER_ZONE]

    for zone_id, zone in zones_by_id.items():
        kind = str(zone.get("type") or "")
        ids = [i for i in (zone.get("objectInstanceIds") or []) if isinstance(i, int)]
        owner = zone.get("ownerSeatId")
        if owner is None and kind in _OWNER_SPLIT_ZONES:
            # Arena keeps one battlefield and one exile for both players
            # (zones 28 and 29 carry no ownerSeatId), so each object decides
            # whose count and list it belongs to: the battlefield by who
            # controls it (a stolen creature fights for its controller), exile
            # and command by who owns it.
            first, second = (("controllerSeatId", "ownerSeatId")
                             if kind == "ZoneType_Battlefield"
                             else ("ownerSeatId", "controllerSeatId"))
            groups: dict[str, list] = {}
            unplaced = 0
            for instance_id in ids:
                obj = index.get(instance_id)
                seat_of = (obj.get(first, obj.get(second))
                           if isinstance(obj, dict) else None)
                prefix = _prefix(seat_of) if seat_of is not None else None
                if prefix is None:
                    unplaced += 1
                    continue
                groups.setdefault(prefix, []).append(instance_id)
            for prefix in ("", "opponent_"):
                _emit(kind, zone_id, prefix, groups.get(prefix, []))
            if unplaced and kind in _COUNTED_ZONES:
                # Face-down or hidden objects Arena did not describe.
                counts[_COUNTED_ZONES[kind] + "_unknown_owner"] = unplaced
            continue
        prefix = _prefix(owner)
        if prefix is None:
            continue
        _emit(kind, zone_id, prefix, ids)

    castable = []
    for instance_id, kinds in actions.items():
        obj = index.get(instance_id)
        entry = object_label(obj) if isinstance(obj, dict) else card_label(action_grp_ids.get(instance_id))
        entry["instance_id"] = instance_id
        entry["zone"] = zone_of.get(instance_id)
        entry["can"] = kinds
        castable.append(entry)
        if len(castable) >= _MAX_CARDS_PER_ZONE:
            break
    return zones, counts, castable


def _colours_of(cards: list[dict]) -> str:
    """Rough colour identity of a card list, from the local database when known."""
    letters = []
    for card in cards:
        name = card.get("name")
        if not name:
            continue
        try:
            from AI.Utilities.CardInfo import get_card_info_local

            # An ability's own grp_id is not a card; its source card has the colours.
            info = get_card_info_local(card.get("source_grp_id") or card.get("grp_id")) or {}
            for colour in info.get("colors") or []:
                letter = str(colour).replace("CardColor_", "")[:1].upper()
                if letter and letter not in letters:
                    letters.append(letter)
        except Exception:
            continue
    order = "WUBRG"
    return "".join(sorted(letters, key=order.find))


def _turn_snapshot(state) -> dict | None:
    """Turn number, phase, step and whose decision it is, as Arena reports them."""
    try:
        turn = state.get_turn_info() or {}
    except Exception:
        return None
    if not isinstance(turn, dict) or not turn:
        return None
    number = turn.get("turnNumber")
    if number is None:
        # The merged state can carry turnNumber on the player entries only
        # (see OnPlayTest in tests/test_data_log.py).
        try:
            numbers = [p.get("turnNumber") for p in state.get_players() or []
                       if isinstance(p, dict) and isinstance(p.get("turnNumber"), int)]
            number = max(numbers) if numbers else None
        except Exception:
            number = None
    return {
        "turn_number": number,
        "phase": turn.get("phase"),
        "step": turn.get("step"),
        "active_player": turn.get("activePlayer"),
        "priority_player": turn.get("priorityPlayer"),
        "decision_player": turn.get("decisionPlayer"),
    }


def _life_totals(state, seat, opponent) -> dict | None:
    try:
        players = state.get_players() or []
    except Exception:
        return None
    life = {}
    for player in players:
        if not isinstance(player, dict):
            continue
        number = player.get("systemSeatNumber")
        if number is None or player.get("lifeTotal") is None:
            continue
        if seat is not None and number == seat:
            life["me"] = player.get("lifeTotal")
        elif opponent is not None and number == opponent:
            life["opponent"] = player.get("lifeTotal")
    return life or None


# A pending request is kept for "what was the bot asked and failed to answer".
# Requests vary a lot in size (ActionsAvailableReq lists every castable card with
# its mana cost), so they are trimmed: no deeper than _REQ_MAX_DEPTH, no list
# longer than _REQ_MAX_ITEMS, and dropped to a keys-only outline past _REQ_MAX_BYTES.
_REQ_MAX_DEPTH = 8
_REQ_MAX_ITEMS = 30
_REQ_MAX_BYTES = 12000
_REQ_DROP_KEYS = {"manaCost", "manaPaymentOptions", "autoTapSolution", "manaSolution",
                  "highlight", "facetId", "shouldStop"}
_INSTANCE_KEYS = ("instanceId", "targetInstanceId", "sourceId", "attackerInstanceId",
                  "blockerInstanceId", "ids", "attackerInstanceIds", "selectedAttackerInstanceIds")


def _trim(value, depth=0):
    if depth >= _REQ_MAX_DEPTH:
        return "..."
    if isinstance(value, dict):
        return {k: _trim(v, depth + 1) for k, v in value.items() if k not in _REQ_DROP_KEYS}
    if isinstance(value, list):
        items = [_trim(v, depth + 1) for v in value[:_REQ_MAX_ITEMS]]
        if len(value) > _REQ_MAX_ITEMS:
            items.append(f"... {len(value) - _REQ_MAX_ITEMS} more")
        return items
    if isinstance(value, str) and len(value) > 200:
        return value[:200] + "..."
    return value


def _instance_ids(value, found: set) -> None:
    """Every instance id the request mentions, so they can be named."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key in _INSTANCE_KEYS:
                for candidate in item if isinstance(item, list) else [item]:
                    if isinstance(candidate, int):
                        found.add(candidate)
            if isinstance(item, (dict, list)):
                _instance_ids(item, found)
    elif isinstance(value, list):
        for item in value:
            _instance_ids(item, found)


def summarize_request(message, index: dict | None = None) -> dict | None:
    """A trimmed copy of one GRE request, with the objects it names labelled.

    ``objects`` maps each instance id the request mentions (targets, choices,
    the source of an ability) to its card entry, because the request itself
    only carries numbers.
    """
    if not isinstance(message, dict):
        return None
    kind = str(message.get("type") or "").removeprefix("GREMessageType_")
    body_key = kind[:1].lower() + kind[1:] if kind else ""
    if kind == "PromptReq":
        # A PromptReq has no promptReq body: everything it asks is its prompt
        # (promptId and parameters), measured in a live Player.log.
        body_key = "prompt"
    body = message.get(body_key) if body_key else None
    summary = {
        "type": kind or None,
        "msg_id": message.get("msgId"),
        "game_state_id": message.get("gameStateId"),
        "prompt_id": (message.get("prompt") or {}).get("promptId"),
        "body": _trim(body) if body is not None else None,
    }
    if isinstance(body, dict) and kind == "ActionsAvailableReq":
        # The actions list is the whole point here; name each castable card.
        summary["body"] = {"actions": [
            {"action": str(a.get("actionType", "")).replace("ActionType_", ""),
             "instance_id": a.get("instanceId"),
             "ability_grp_id": a.get("abilityGrpId"),
             **card_label(a.get("grpId"))}
            for a in (body.get("actions") or [])[:_REQ_MAX_ITEMS] if isinstance(a, dict)
        ]}
    try:
        if len(json.dumps(summary, ensure_ascii=False)) > _REQ_MAX_BYTES:
            summary["body"] = {"truncated": True,
                               "keys": sorted(body.keys()) if isinstance(body, dict) else None}
    except (TypeError, ValueError):
        summary["body"] = None
    if index:
        found: set = set()
        _instance_ids(body, found)
        named = {}
        for instance_id in sorted(found)[:_REQ_MAX_ITEMS]:
            obj = index.get(instance_id)
            if isinstance(obj, dict):
                label = object_label(obj)
                label["seat"] = obj.get("controllerSeatId", obj.get("ownerSeatId"))
                named[str(instance_id)] = label
        if named:
            summary["objects"] = named
    return summary


def _watchdog_summary(watchdog) -> dict | None:
    if not isinstance(watchdog, dict):
        return None
    age = watchdog.get("age_sec")
    return {
        "decision": watchdog.get("decision"),
        "evidence": watchdog.get("evidence"),
        "reason": watchdog.get("reason"),
        "age_sec": round(float(age), 1) if isinstance(age, (int, float)) else None,
    }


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
    watchdog=None,
    pending_request=None,
) -> bool:
    """Snapshot the board and write one concession line. Never raises.

    ``watchdog`` is the stall watchdog's ``describe()`` taken before the
    concession cleared it; ``pending_request`` is the last GRE request sent to
    our seat. Both are optional, so callers without them still work.
    """
    try:
        cards = {"battlefield": [], "opponent_battlefield": [], "hand": [],
                 "outside_hand": [], "stack": [], "opponent_stack": []}
        opponent = None
        top_revealed = False
        turn = life = None
        request = None
        zones: dict = {}
        zone_counts: dict = {}
        castable: list = []
        game_state_id = None
        seat = int(my_seat) if my_seat is not None else None
        index: dict = {}
        if state is not None:
            index = _object_index(state)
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
            turn = _turn_snapshot(state)
            life = _life_totals(state, seat, opponent)
            try:
                zones, zone_counts, castable = _zone_breakdown(state, seat, opponent, index)
            except Exception as exc:
                _note_error(exc)
            if any(card.get("position") == 0 for card in zones.get("library_known", [])):
                top_revealed = True
            try:
                game_state_id = state.get_full_state().get("gameStateId")
            except Exception:
                game_state_id = None
        try:
            request = summarize_request(pending_request, index)
        except Exception as exc:  # a strange request must not cost the whole record
            _note_error(exc)
            request = None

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
            # Added 16 Dec 2026 (schemas 2 and 3). Older lines lack these keys.
            "schema": 3,
            "my_seat": seat,
            "game_state_id": game_state_id,
            "prompt": _watchdog_summary(watchdog),
            "turn": turn,
            "life": life,
            "pending_request": request,
            "zones": zones,
            "zone_counts": zone_counts,
            "castable": castable,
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
