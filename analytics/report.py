"""Interactive HTML report over the local data log. Offline, no dependencies.

Two datasets, one page:

* **Matches** -- one row per match (mode, decks, duration, result, whether a safety
  concession fired), with win rate by mode and deck and a per-day series.
* **Safety concedes** -- every claimed concession with the board at that moment
  (hand, outside-hand cards, battlefield both sides, stack both sides, target and
  choice flags), summarised by reason and by deck.

The page is a single self-contained file: CSS and JavaScript are inline, fonts are
system fonts, and charts are hand-drawn SVG. Opening it needs no network.

Usage::

    python -m analytics.report --all
    python -m analytics.report --days 7
    python -m analytics.report --since 2026-11-25 --until 2026-12-02
    python -m analytics.report --all --out C:\\temp\\report.html
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

if __package__ in (None, ""):  # allow `python analytics/report.py`
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import analytics.data_log as data_log


# --------------------------------------------------------------------------
# Range filtering and statistics
# --------------------------------------------------------------------------
def _record_date(record: dict) -> date | None:
    stamp = str(record.get("ts") or "")
    try:
        return datetime.fromisoformat(stamp).date()
    except ValueError:
        try:
            return datetime.strptime(stamp[:10], "%Y-%m-%d").date()
        except ValueError:
            return None


def filter_range(records: list[dict], since: date | None = None,
                 until: date | None = None) -> list[dict]:
    kept = []
    for record in records:
        day = _record_date(record)
        if day is None:
            continue
        if since is not None and day < since:
            continue
        if until is not None and day > until:
            continue
        kept.append(record)
    return kept


def _percent(part: float, whole: float) -> float:
    return round(part / whole * 100.0, 1) if whole else 0.0


def _group(records: list[dict], key_fn) -> dict:
    groups: dict[str, list[dict]] = {}
    for record in records:
        try:
            key = key_fn(record) or "unknown"
        except Exception:
            key = "unknown"
        groups.setdefault(str(key), []).append(record)
    return groups


def _outcome(records: list[dict]) -> dict:
    won = sum(1 for r in records if r.get("result") == "won")
    lost = sum(1 for r in records if r.get("result") == "lost")
    unknown = len(records) - won - lost
    return {"matches": len(records), "won": won, "lost": lost, "unknown": unknown,
            "win_rate": _percent(won, won + lost) if (won + lost) else 0.0}


def _normalise_opponent(value) -> str:
    """Opponent deck as a short colour code: "inferred WU" -> "WU"."""
    text = str(value or "").strip()
    if not text or text.lower() == "unknown":
        return "unknown"
    low = text.lower()
    if low.startswith("inferred "):
        text = text.split(" ", 1)[1]
    return text.strip().upper() or "unknown"


def summarise_matchups(records: list[dict]) -> dict:
    """Your deck x opponent deck: win rate, game length and concede rate.

    Arena does not publish the opponent's list, so the columns are the colours of
    the cards actually seen (see data_log). Cells with no games are omitted rather
    than filled with zeros, and small samples are still shown -- the report marks
    them so an 0/2 does not read like a trend.
    """
    own_decks = sorted({str(r.get("deck") or "?") for r in records})
    opp_decks = sorted({_normalise_opponent(r.get("opponent_deck")) for r in records})
    cells: dict[str, dict[str, dict]] = {}
    for own in own_decks:
        cells[own] = {}
        for opp in opp_decks:
            subset = [r for r in records
                      if str(r.get("deck") or "?") == own
                      and _normalise_opponent(r.get("opponent_deck")) == opp]
            if not subset:
                continue
            won = sum(1 for r in subset if r.get("result") == "won")
            lost = sum(1 for r in subset if r.get("result") == "lost")
            durations = [float(r["duration_sec"]) for r in subset if r.get("duration_sec")]
            concedes = sum(1 for r in subset if r.get("safety_concede"))
            cells[own][opp] = {
                "n": len(subset),
                "won": won,
                "lost": lost,
                "win_rate": _percent(won, won + lost) if (won + lost) else None,
                "avg_min": round(statistics.mean(durations) / 60, 1) if durations else None,
                "median_min": round(statistics.median(durations) / 60, 1) if durations else None,
                "concedes": concedes,
                "concede_rate": _percent(concedes, len(subset)),
            }
    return {"own_decks": own_decks, "opp_decks": opp_decks, "cells": cells,
            "small_sample_below": 3}


def summarise_lengths(records: list[dict]) -> dict:
    """Game length, overall and split by result and by your deck."""
    def stats(rows):
        durations = [float(r["duration_sec"]) for r in rows if r.get("duration_sec")]
        if not durations:
            return {"n": 0, "avg_min": None, "median_min": None}
        return {"n": len(durations),
                "avg_min": round(statistics.mean(durations) / 60, 1),
                "median_min": round(statistics.median(durations) / 60, 1)}

    by_result = {result: stats([r for r in records if r.get("result") == result])
                 for result in ("won", "lost")}
    by_deck = []
    for deck in sorted({str(r.get("deck") or "?") for r in records}):
        row = stats([r for r in records if str(r.get("deck") or "?") == deck])
        if row["n"]:
            by_deck.append({"name": deck, **row})
    return {"by_result": by_result, "by_deck": by_deck}


def summarise_openings(records: list[dict]) -> dict:
    """On the play vs on the draw: volume, win rate and game length.

    ``on_play`` is None for a match the bot joined mid-game (no turn 1 seen), and
    those are reported separately rather than being folded into either side.
    """
    def stats(rows):
        won = sum(1 for r in rows if r.get("result") == "won")
        lost = sum(1 for r in rows if r.get("result") == "lost")
        durations = [float(r["duration_sec"]) for r in rows if r.get("duration_sec")]
        return {"n": len(rows), "won": won, "lost": lost,
                "win_rate": _percent(won, won + lost) if (won + lost) else None,
                "avg_min": round(statistics.mean(durations) / 60, 1) if durations else None}

    return {
        "play": stats([r for r in records if r.get("on_play") is True]),
        "draw": stats([r for r in records if r.get("on_play") is False]),
        "unknown": {"n": sum(1 for r in records if r.get("on_play") is None)},
    }


def summarise_matches(records: list[dict]) -> dict:
    """Enough statistics to be useful without pretending to be a thesis."""
    durations = [float(r.get("duration_sec") or 0) for r in records if r.get("duration_sec")]
    outcomes = _outcome(records)
    concedes = sum(1 for r in records if r.get("safety_concede"))
    by_day: dict[str, list[dict]] = _group(records, lambda r: r.get("ts", "")[:10])
    by_deck: dict[str, list[dict]] = _group(records, lambda r: r.get("deck"))
    by_mode: dict[str, list[dict]] = _group(records, lambda r: r.get("mode"))

    def table(groups: dict, min_n: int = 1) -> list[dict]:
        rows = []
        for name, items in groups.items():
            if len(items) < min_n:
                continue
            row = {"name": name, **_outcome(items)}
            rows.append(row)
        rows.sort(key=lambda r: (-r["matches"], r["name"]))
        return rows

    return {
        **outcomes,
        "safety_concedes": concedes,
        "concede_rate": _percent(concedes, len(records)),
        "avg_duration_min": round(statistics.mean(durations) / 60, 1) if durations else 0.0,
        "median_duration_min": round(statistics.median(durations) / 60, 1) if durations else 0.0,
        "total_play_hours": round(sum(durations) / 3600, 1),
        "days": len(by_day),
        "by_day": [{"name": day, **_outcome(items)} for day, items in sorted(by_day.items())],
        "by_deck": table(by_deck),
        "by_mode": table(by_mode),
        "matchups": summarise_matchups(records),
        "lengths": summarise_lengths(records),
        "openings": summarise_openings(records),
    }


def summarise_concedes(records: list[dict]) -> dict:
    by_reason = _group(records, lambda r: r.get("reason"))
    by_deck = _group(records, lambda r: r.get("deck"))
    hand_sizes = [len(r.get("hand") or []) for r in records]
    battle_sizes = [len(r.get("battlefield") or []) for r in records]
    targets = sum(1 for r in records if r.get("target_in_progress"))
    choices = sum(1 for r in records if r.get("choice_on_stack"))
    tops = sum(1 for r in records if r.get("top_revealed"))

    card_counts: dict[str, int] = {}
    for record in records:
        for card in record.get("hand") or []:
            name = card.get("name") if isinstance(card, dict) else None
            if name:
                card_counts[name] = card_counts.get(name, 0) + 1
    top_cards = sorted(card_counts.items(), key=lambda item: -item[1])[:10]

    return {
        "events": len(records),
        "by_reason": sorted(
            ({"name": name, "count": len(items), "share": _percent(len(items), len(records))}
             for name, items in by_reason.items()),
            key=lambda r: -r["count"]),
        "by_deck": sorted(
            ({"name": name, "count": len(items)} for name, items in by_deck.items()),
            key=lambda r: -r["count"]),
        "avg_hand": round(statistics.mean(hand_sizes), 1) if hand_sizes else 0.0,
        "avg_battlefield": round(statistics.mean(battle_sizes), 1) if battle_sizes else 0.0,
        "with_target": targets,
        "with_choice": choices,
        "with_top_revealed": tops,
        "top_hand_cards": [{"name": n, "count": c} for n, c in top_cards],
    }


# --------------------------------------------------------------------------
# HTML
# --------------------------------------------------------------------------
_TEMPLATE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<title>MTGA farm report - __RANGE__</title>
<style>
:root{--bg:#14161a;--panel:#1c1f25;--line:#2b2f38;--text:#e8eaed;--muted:#9aa0aa;
--win:#2ecc71;--loss:#e74c3c;--accent:#4aa3ff;--warn:#f1c40f}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:14px/1.5 system-ui,Segoe UI,Roboto,sans-serif}
header{padding:20px 24px;border-bottom:1px solid var(--line)}
h1{margin:0 0 4px;font-size:20px}
h2{margin:24px 0 8px;font-size:16px;color:var(--accent)}
.sub{color:var(--muted);font-size:12px}
.wrap{padding:0 24px 48px;max-width:1400px;margin:0 auto}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin:20px 0}
.kpi{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:12px 14px}
.kpi .n{font-size:24px;font-weight:600}
.kpi .l{color:var(--muted);font-size:12px}
.controls{display:flex;gap:12px;flex-wrap:wrap;align-items:end;background:var(--panel);
border:1px solid var(--line);border-radius:10px;padding:12px 14px}
.controls label{display:flex;flex-direction:column;gap:4px;font-size:12px;color:var(--muted)}
input,select{background:#0f1115;color:var(--text);border:1px solid var(--line);border-radius:6px;padding:6px 8px}
table{border-collapse:collapse;width:100%;margin-top:8px;font-size:13px}
th,td{padding:6px 8px;border-bottom:1px solid var(--line);text-align:left}
th{cursor:pointer;color:var(--muted);font-weight:600;user-select:none}
th:hover{color:var(--text)}
tbody tr:hover{background:#22262e}
td.num,th.num{text-align:right}
.win{color:var(--win)}.loss{color:var(--loss)}
.chip{display:inline-block;padding:1px 6px;border-radius:999px;background:#262b33;color:var(--muted);font-size:11px}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:20px}
@media(max-width:900px){.grid2{grid-template-columns:1fr}}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:12px}
.empty{color:var(--muted);padding:20px 0}
.cards{font-size:12px;color:var(--muted);margin-top:6px;line-height:1.7;max-width:520px}
.cards b{color:var(--text);font-weight:600}
td details summary{font-size:12px}
footer{color:var(--muted);font-size:12px;padding:20px 24px;border-top:1px solid var(--line)}
details summary{cursor:pointer;color:var(--accent)}
pre{margin:6px 0 0;white-space:pre-wrap;color:var(--muted);font-size:12px}
</style></head><body>
<header>
  <h1>MTGA farm report</h1>
  <div class="sub">Range: <b>__RANGE__</b> &middot; generated __GENERATED__ &middot; offline, from runtime/analytics</div>
</header>
<div class="wrap">
  <div class="controls">
    <label>From<input type="date" id="from"></label>
    <label>To<input type="date" id="to"></label>
    <label>Mode<select id="mode"><option value="">all</option></select></label>
    <label>Deck<select id="deck"><option value="">all</option></select></label>
    <label>&nbsp;<button id="reset" style="background:#262b33;color:var(--text);border:1px solid var(--line);border-radius:6px;padding:6px 10px;cursor:pointer">Reset</button></label>
  </div>
  <div class="kpis" id="kpis"></div>
  <div id="charts-section">
  <div class="grid2">
    <div class="panel"><h2>Matches per day</h2><div id="chart-day"></div></div>
    <div class="panel"><h2>Win rate by deck</h2><div id="chart-deck"></div></div>
  </div>
  <div id="matches-section">
    <h2>Matchups <span class="sub">your deck x the opponent's colours</span></h2>
    <div class="panel">
      <div class="controls" style="margin:0 0 8px">
        <label>Show<select id="matchup-metric">
          <option value="win_rate">win rate</option>
          <option value="avg_min">average game length</option>
          <option value="concede_rate">safety concede rate</option>
        </select></label>
      </div>
      <div style="overflow:auto"><table id="matchup-table"></table></div>
      <div class="sub" id="matchup-note" style="margin-top:8px"></div>
    </div>
    <h2>Play vs draw</h2>
    <div class="panel"><div id="opening-summary"></div>
      <div class="sub">On the play means you took turn 1. Matches joined mid-game are listed as unknown.</div></div>
    <h2>Game length</h2>
    <div class="panel"><div id="length-summary"></div></div>
    <h2>Matches <span class="sub" id="match-count"></span></h2>
    <div class="panel"><div style="overflow:auto"><table id="match-table"></table></div></div>
  </div>
  </div>
  <div id="concedes-section">
    <h2>Safety concedes <span class="sub" id="concede-count"></span></h2>
    <div class="panel"><div id="concede-summary"></div>
      <div style="overflow:auto"><table id="concede-table"></table></div></div>
  </div>
</div>
<footer>Generated by analytics/report.py &mdash; no network, no model, reads only the local JSON lines.</footer>
<script>
const DATA = __DATA__;
const $ = (id) => document.getElementById(id);
const pct = (part, total) => total ? Math.round((part / total) * 1000) / 10 : 0;
const esc = (value) => String(value ?? '').replace(/[&<>"']/g,
  (ch) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch]));
const fmt = (n, d = 1) => Number(n).toFixed(d);

function unique(rows, key) {
  return [...new Set(rows.map(r => (r[key] || "")).filter(Boolean))].sort();
}

function fillSelect(id, values) {
  const sel = $(id);
  const keep = sel.value;
  sel.innerHTML = '<option value="">all</option>' + values.map(v => `<option>${esc(v)}</option>`).join('');
  if (values.includes(keep)) sel.value = keep;
}

function filtered() {
  const from = $('from').value, to = $('to').value;
  const mode = $('mode').value, deck = $('deck').value;
  const keep = (r) => {
    const day = (r.ts || "").slice(0, 10);
    if (from && day < from) return false;
    if (to && day > to) return false;
    if (mode && (r.mode || "") !== mode) return false;
    if (deck && (r.deck || "") !== deck) return false;
    return true;
  };
  return { matches: DATA.matches.filter(keep), concedes: DATA.concedes.filter(keep) };
}

function outcome(rows) {
  const won = rows.filter(r => r.result === 'won').length;
  const lost = rows.filter(r => r.result === 'lost').length;
  return { won, lost, total: rows.length, rate: pct(won, won + lost) };
}

function concedeKpis(concedes) {
  // A concedes-only export carries no match rows, so match totals, win rate and
  // a concede *rate* cannot be known here. Show what the events themselves say
  // rather than a row of zeros next to a non-zero event count.
  const byReason = {};
  concedes.forEach(r => { const k = r.reason || 'unknown'; byReason[k] = (byReason[k] || 0) + 1; });
  const top = Object.entries(byReason).sort((a, b) => b[1] - a[1])[0];
  const days = new Set(concedes.map(r => (r.ts || '').slice(0, 10)).filter(Boolean)).size;
  const avgHand = concedes.length
    ? concedes.reduce((a, r) => a + (r.hand || []).length, 0) / concedes.length : 0;
  return [
    ['Concede events', concedes.length],
    ['Days', days],
    ['Per day', days ? fmt(concedes.length / days) : '0'],
    ['With target prompt', concedes.filter(r => r.target_in_progress).length],
    ['With choice prompt', concedes.filter(r => r.choice_on_stack).length],
    ['Avg hand', fmt(avgHand)],
    [top ? `Top reason: ${esc(top[0])}` : 'Top reason', top ? top[1] : '-'],
  ];
}

function kpis(matches, concedes) {
  if (!DATA.show.matches) {
    const cards = concedeKpis(concedes);
    $('kpis').innerHTML = cards.map(([l, n]) => `<div class="kpi"><div class="n">${n}</div><div class="l">${l}</div></div>`).join('');
    return;
  }
  const o = outcome(matches);
  const durations = matches.map(m => m.duration_sec).filter(Boolean);
  const avg = durations.length ? durations.reduce((a, b) => a + b, 0) / durations.length / 60 : 0;
  // Match flags and concede events are separate datasets: count the matches that
  // were marked as conceded for these cards, and keep the event total distinct.
  const flagged = matches.filter(m => m.safety_concede).length;
  const cards = [
    ['Matches', o.total], ['Win rate', o.rate + '%'], ['Won / lost', o.won + ' / ' + o.lost],
    ['Avg match', fmt(avg) + ' min'], ['Safety concedes', flagged],
    ['Concede rate', pct(flagged, o.total) + '%'], ['Play time', fmt(durations.reduce((a,b)=>a+b,0)/3600) + ' h'],
  ];
  if (DATA.show.concedes) cards.push(['Concede events', concedes.length]);
  $('kpis').innerHTML = cards.map(([l, n]) => `<div class="kpi"><div class="n">${n}</div><div class="l">${l}</div></div>`).join('');
}

function barChart(target, rows, labelKey, valueKey, colour, suffix = '') {
  if (!rows.length) { $(target).innerHTML = '<div class="empty">no data in range</div>'; return; }
  const w = 560, h = 200, pad = 30;
  const max = Math.max(...rows.map(r => r[valueKey]), 1);
  const bw = Math.min(48, (w - pad * 2) / rows.length - 8);
  const bars = rows.map((r, i) => {
    const x = pad + i * ((w - pad * 2) / rows.length) + 4;
    const bh = (h - pad * 2) * (r[valueKey] / max);
    return `<rect x="${x}" y="${h - pad - bh}" width="${bw}" height="${bh}" fill="${colour}" rx="3"></rect>
      <text x="${x + bw / 2}" y="${h - pad + 14}" font-size="10" fill="#9aa0aa" text-anchor="middle">${esc(r[labelKey])}</text>
      <text x="${x + bw / 2}" y="${h - pad - bh - 4}" font-size="10" fill="#e8eaed" text-anchor="middle">${r[valueKey]}${suffix}</text>`;
  }).join('');
  $(target).innerHTML = `<svg viewBox="0 0 ${w} ${h}" width="100%" height="${h}">${bars}</svg>`;
}

function daySeries(matches) {
  const by = {};
  matches.forEach(m => {
    const day = (m.ts || '').slice(0, 10);
    by[day] = by[day] || { day, won: 0, lost: 0 };
    if (m.result === 'won') by[day].won++;
    else if (m.result === 'lost') by[day].lost++;
  });
  return Object.values(by).sort((a, b) => a.day.localeCompare(b.day));
}

function dayChart(matches) {
  const rows = daySeries(matches);
  if (!rows.length) { $('chart-day').innerHTML = '<div class="empty">no data in range</div>'; return; }
  const w = 560, h = 200, pad = 30, n = rows.length;
  const max = Math.max(...rows.map(r => r.won + r.lost), 1);
  // Retained history can have more days than there is horizontal room; the
  // width must stay positive even when the per-day slot is tiny.
  const slot = (w - pad * 2) / n, bw = Math.max(2, Math.min(28, slot - 6));
  const bars = rows.map((r, i) => {
    const x = pad + i * slot + 3;
    const total = r.won + r.lost;
    const bh = (h - pad * 2) * (total / max);
    const winH = total ? bh * (r.won / total) : 0;
    return `<rect x="${x}" y="${h - pad - bh}" width="${bw}" height="${bh}" fill="#e74c3c" rx="2"></rect>
      <rect x="${x}" y="${h - pad - winH}" width="${bw}" height="${winH}" fill="#2ecc71" rx="2"></rect>
      <text x="${x + bw / 2}" y="${h - pad + 14}" font-size="9" fill="#9aa0aa" text-anchor="middle">${esc(r.day.slice(5))}</text>`;
  }).join('');
  $( 'chart-day' ).innerHTML = `<svg viewBox="0 0 ${w} ${h}" width="100%" height="${h}">${bars}</svg>
    <div class="sub">green = wins, red = losses</div>`;
}

function deckRows(matches) {
  const by = Object.create(null);
  matches.forEach(m => {
    const deck = m.deck || 'unknown';
    by[deck] = by[deck] || { deck, won: 0, lost: 0 };
    if (m.result === 'won') by[deck].won++;
    else if (m.result === 'lost') by[deck].lost++;
  });
  return Object.values(by)
    .map(r => ({ ...r, rate: pct(r.won, r.won + r.lost) }))
    .sort((a, b) => (b.won + b.lost) - (a.won + a.lost));
}

let matchSort = { key: 'ts', dir: -1 };
let matchRows = [];
function renderMatches(rows) {
  matchRows = [...rows].sort((a, b) => {
    const k = matchSort.key;
    let av = a[k], bv = b[k];
    if (k === 'ts') { av = a.ts || ''; bv = b.ts || ''; }
    if (typeof av === 'string' || typeof bv === 'string') return String(av ?? '').localeCompare(String(bv ?? '')) * matchSort.dir;
    return ((av ?? 0) - (bv ?? 0)) * matchSort.dir;
  });
  const head = ['ts:Date', 'mode:Mode', 'deck:Deck', 'opponent_deck:Opponent', 'on_play:Opening',
                'duration_sec:Minutes', 'result:Result', 'safety_concede:Conceded'];
  $('match-table').innerHTML = '<thead><tr>' + head.map(h => {
    const [k, label] = h.split(':');
    return `<th data-k="${k}">${label}</th>`;
  }).join('') + '</tr></thead><tbody>' + matchRows.map(m => {
    const cls = m.result === 'won' ? 'win' : m.result === 'lost' ? 'loss' : '';
    const mins = m.duration_sec ? fmt(m.duration_sec / 60) : '-';
    return `<tr><td>${esc((m.ts || '').replace('T', ' ').slice(0, 16))}</td><td>${esc(m.mode)}</td>
      <td>${esc(m.deck)}</td><td>${esc(m.opponent_deck)}</td>
      <td>${m.on_play === true ? 'play' : m.on_play === false ? 'draw' : '-'}</td><td class="num">${mins}</td>
      <td class="${cls}">${esc(m.result)}</td><td>${m.safety_concede ? 'yes' : ''}</td></tr>`;
  }).join('') + '</tbody>';
  $('match-count').textContent = `(${matchRows.length})`;
  document.querySelectorAll('#match-table th').forEach(th => {
    th.onclick = () => {
      const k = th.dataset.k;
      matchSort = { key: k, dir: matchSort.key === k ? -matchSort.dir : -1 };
      renderMatches(filtered().matches);
    };
  });
}

function cardNames(cards) {
  const counts = {};
  (cards || []).forEach(c => {
    const name = (c && c.name) ? c.name : '(unknown card)';
    counts[name] = (counts[name] || 0) + 1;
  });
  const names = Object.entries(counts).sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
  return names.map(([n, c]) => esc(c > 1 ? `${n} x${c}` : n)).join(', ') || '-';
}

function cardsCell(r) {
  const groups = [
    ['Hand', r.hand],
    ['Outside hand', r.outside_hand],
    ['Your board', r.battlefield],
    ['Opponent board', r.opponent_battlefield],
    ['Your stack', r.stack],
    ['Opponent stack', r.opponent_stack],
  ].filter(([, list]) => list && list.length);
  if (!groups.length) return '<span class="sub">no cards recorded</span>';
  const summary = groups.map(([n, l]) => `${l.length} ${n.toLowerCase()}`).join(' / ');
  const body = groups.map(([n, l]) => `<div><b>${n}:</b> ${cardNames(l)}</div>`).join('');
  return `<details><summary>${summary}</summary><div class="cards">${body}</div></details>`;
}

let concedeSort = { key: 'ts', dir: -1 };
function renderConcedes(rows) {
  const list = [...rows].sort((a, b) => {
    const k = concedeSort.key;
    const av = k === 'ts' ? (a.ts || '') : (a[k] ?? '');
    const bv = k === 'ts' ? (b.ts || '') : (b[k] ?? '');
    if (typeof av === 'string' || typeof bv === 'string') return String(av).localeCompare(String(bv)) * concedeSort.dir;
    return (av - bv) * concedeSort.dir;
  });
  const head = ['ts:When', 'reason:Reason', 'deck:Deck', 'opponent_deck:Opponent',
                'hand:Hand', 'battlefield:Board', 'opponent_battlefield:Foe board',
                'target_in_progress:Target', 'choice_on_stack:Choice', 'cards:Cards'];
  $('concede-table').innerHTML = '<thead><tr>' + head.map(h => {
    const [k, label] = h.split(':');
    return `<th data-k="${k}">${label}</th>`;
  }).join('') + '</tr></thead><tbody>' + list.map(r => `
    <tr><td>${esc((r.ts || '').replace('T', ' ').slice(0, 16))}</td><td>${esc(r.reason)}</td>
    <td>${esc(r.deck)}</td><td>${esc(r.opponent_deck)}</td>
    <td class="num">${(r.hand || []).length}</td><td class="num">${(r.battlefield || []).length}</td>
    <td class="num">${(r.opponent_battlefield || []).length}</td>
    <td>${r.target_in_progress ? 'yes' : ''}</td><td>${r.choice_on_stack ? 'yes' : ''}</td>
    <td>${cardsCell(r)}</td></tr>`).join('')
    + '</tbody>';
  $('concede-count').textContent = `(${list.length})`;
  document.querySelectorAll('#concede-table th').forEach(th => {
    th.onclick = () => {
      const k = th.dataset.k;
      concedeSort = { key: k, dir: concedeSort.key === k ? -concedeSort.dir : -1 };
      renderConcedes(filtered().concedes);
    };
  });

  const byReason = {};
  list.forEach(r => { byReason[r.reason || 'unknown'] = (byReason[r.reason || 'unknown'] || 0) + 1; });
  const reasons = Object.entries(byReason).sort((a, b) => b[1] - a[1]);
  const withTarget = list.filter(r => r.target_in_progress).length;
  const withChoice = list.filter(r => r.choice_on_stack).length;
  const avgHand = list.length ? list.reduce((a, r) => a + (r.hand || []).length, 0) / list.length : 0;
  $('concede-summary').innerHTML = `<div class="sub" style="margin-bottom:8px">
    ${list.length} event(s) &middot; avg hand ${fmt(avgHand)} &middot;
    ${withTarget} with a target prompt &middot; ${withChoice} with a choice prompt</div>
    <div>${reasons.map(([r, c]) => `<span class="chip">${esc(r)}: ${c}</span>`).join(' ')}</div>`;
}

function normOpp(value) {
  let text = String(value || 'unknown');
  if (text.toLowerCase().startsWith('inferred ')) text = text.slice(9);
  return text.toUpperCase() || 'UNKNOWN';
}

function median(values) {
  if (!values.length) return 0;
  const sorted = [...values].sort((a, b) => a - b);
  const mid = Math.floor(sorted.length / 2);
  return sorted.length % 2 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2;
}

function matchupMatrix(rows) {
  const cells = Object.create(null);
  const opps = new Set();
  rows.forEach(r => {
    const own = r.deck || '?';
    const opp = normOpp(r.opponent_deck);
    opps.add(opp);
    cells[own] = cells[own] || Object.create(null);
    const cell = cells[own][opp] = cells[own][opp] || { n: 0, won: 0, lost: 0, dur: 0, durN: 0, concedes: 0 };
    cell.n++;
    if (r.result === 'won') cell.won++;
    else if (r.result === 'lost') cell.lost++;
    if (r.duration_sec) { cell.dur += r.duration_sec; cell.durN++; }
    if (r.safety_concede) cell.concedes++;
  });
  return { own: Object.keys(cells).sort(), opp: [...opps].sort(), cells };
}

function heat(value, metric, maxMinutes) {
  if (value === null) return '';
  if (metric === 'win_rate') {
    const alpha = 0.15 + (Math.abs(value - 50) / 50) * 0.45;
    return `background:${value >= 50 ? 'rgba(46,204,113,' : 'rgba(231,76,60,'}${alpha.toFixed(2)})`;
  }
  if (metric === 'avg_min') {
    return `background:rgba(74,163,255,${(0.12 + (value / (maxMinutes || 1)) * 0.45).toFixed(2)})`;
  }
  return `background:rgba(241,196,15,${(0.10 + (value / 100) * 0.45).toFixed(2)})`;
}

function renderMatchup(rows) {
  const metric = $('matchup-metric').value;
  const matrix = matchupMatrix(rows);
  if (!rows.length) { $('matchup-table').innerHTML = '<div class="empty">no matches in range</div>'; return; }
  let maxMinutes = 1;
  Object.values(matrix.cells).forEach(byOpp => Object.values(byOpp).forEach(c => {
    if (c.durN) maxMinutes = Math.max(maxMinutes, c.dur / c.durN / 60);
  }));
  const head = '<thead><tr><th>Your deck vs their colours</th>' +
    matrix.opp.map(o => {
      const n = matrix.own.reduce((sum, d) => sum + ((matrix.cells[d][o] || {}).n || 0), 0);
      return `<th class="num">${esc(o)}<div class="sub">${n}</div></th>`;
    }).join('') + '</tr></thead>';
  const body = matrix.own.map(d => {
    const cellsHtml = matrix.opp.map(o => {
      const c = matrix.cells[d][o];
      if (!c) return '<td class="num sub">-</td>';
      let value, text;
      if (metric === 'win_rate') {
        value = (c.won + c.lost) ? (c.won / (c.won + c.lost)) * 100 : null;
        text = value === null ? '-' : `${Math.round(value)}%`;
      } else if (metric === 'avg_min') {
        value = c.durN ? (c.dur / c.durN) / 60 : null;
        text = value === null ? '-' : `${fmt(value)}m`;
      } else {
        value = (c.concedes / c.n) * 100;
        text = `${Math.round(value)}%`;
      }
      const small = c.n < 3 ? ' sub' : '';
      return `<td class="num${small}" style="${heat(value, metric, maxMinutes)}">${text}<div class="sub">${c.n}</div></td>`;
    }).join('');
    const totals = rows.filter(r => (r.deck || '?') === d);
    const won = totals.filter(r => r.result === 'won').length;
    const lost = totals.filter(r => r.result === 'lost').length;
    const rate = (won + lost) ? Math.round(won / (won + lost) * 100) : 0;
    return `<tr><td><b>${esc(d)}</b><div class="sub">${won}W/${lost}L ${rate}%</div></td>${cellsHtml}</tr>`;
  }).join('');
  $('matchup-table').innerHTML = head + '<tbody>' + body + '</tbody>';
  $('matchup-note').textContent =
    'Cells: value with the number of games below it. Muted values are fewer than 3 games. ' +
    'Opponent colours are inferred from the cards actually seen.';
}

function renderOpenings(rows) {
  const groups = [
    ['on the play', rows.filter(r => r.on_play === true)],
    ['on the draw', rows.filter(r => r.on_play === false)],
    ['unknown', rows.filter(r => r.on_play === null || r.on_play === undefined)],
  ];
  if (!rows.length) { $('opening-summary').innerHTML = '<div class="empty">no matches in range</div>'; return; }
  const line = ([label, subset]) => {
    const won = subset.filter(r => r.result === 'won').length;
    const lost = subset.filter(r => r.result === 'lost').length;
    const rate = (won + lost) ? Math.round((won / (won + lost)) * 100) : null;
    const durs = subset.map(r => r.duration_sec).filter(Boolean).map(s => s / 60);
    const avg = durs.length ? durs.reduce((a, b) => a + b, 0) / durs.length : null;
    const cls = rate === null ? 'sub' : (rate >= 50 ? 'win' : 'loss');
    return `<tr><td>${label}</td><td class="num">${subset.length}</td>
      <td class="num">${won}W/${lost}L</td>
      <td class="num ${cls}">${rate === null ? '-' : rate + '%'}</td>
      <td class="num">${avg === null ? '-' : fmt(avg) + 'm'}</td></tr>`;
  };
  $('opening-summary').innerHTML = `<table><thead><tr><th>Group</th><th class="num">n</th>
    <th class="num">record</th><th class="num">win rate</th><th class="num">avg length</th></tr></thead>
    <tbody>${groups.filter(g => g[1].length).map(line).join('')}</tbody></table>`;
}

function renderLengths(rows) {
  const all = rows.map(r => r.duration_sec).filter(Boolean).map(s => s / 60);
  if (!all.length) { $('length-summary').innerHTML = '<div class="empty">no matches in range</div>'; return; }
  const byResult = {};
  rows.forEach(r => {
    if (!r.duration_sec) return;
    byResult[r.result] = byResult[r.result] || [];
    byResult[r.result].push(r.duration_sec / 60);
  });
  const byDeck = Object.create(null);
  rows.forEach(r => {
    if (!r.duration_sec) return;
    const d = r.deck || '?';
    byDeck[d] = byDeck[d] || [];
    byDeck[d].push(r.duration_sec / 60);
  });
  const line = (label, values) =>
    `<tr><td>${esc(label)}</td><td class="num">${values.length}</td>
     <td class="num">${fmt(values.reduce((a, b) => a + b, 0) / values.length)}m</td>
     <td class="num">${fmt(median(values))}m</td></tr>`;
  const rowsHtml = [line('all matches', all)];
  ['won', 'lost'].forEach(k => { if (byResult[k]) rowsHtml.push(line(k, byResult[k])); });
  Object.keys(byDeck).sort().forEach(d => rowsHtml.push(line('deck ' + d, byDeck[d])));
  $('length-summary').innerHTML = `<table><thead><tr><th>Group</th><th class="num">n</th>
    <th class="num">mean</th><th class="num">median</th></tr></thead><tbody>${rowsHtml.join('')}</tbody></table>`;
}

function renderAll() {
  const { matches, concedes } = filtered();
  kpis(matches, concedes);
  dayChart(matches);
  barChart('chart-deck', deckRows(matches).slice(0, 12), 'deck', 'rate', '#4aa3ff', '%');
  renderMatchup(matches);
  renderOpenings(matches);
  renderLengths(matches);
  renderMatches(matches);
  renderConcedes(concedes);
}

function init() {
  // A dataset-specific export hides the other half of the page entirely.
  if (!DATA.show.matches) {
    ['charts-section', 'matches-section'].forEach(id => $(id).style.display = 'none');
  }
  if (!DATA.show.concedes) { $('concedes-section').style.display = 'none'; }
  const dates = [...DATA.matches, ...DATA.concedes].map(r => (r.ts || '').slice(0, 10)).filter(Boolean).sort();
  if (dates.length) { $('from').value = DATA.range.from || dates[0]; $('to').value = DATA.range.to || dates[dates.length - 1]; }
  // Filters cover every dataset on the page, so a concedes-only export still
  // offers the modes and decks that appear in its records.
  const allRows = [...DATA.matches, ...DATA.concedes];
  fillSelect('mode', unique(allRows, 'mode'));
  fillSelect('deck', unique(allRows, 'deck'));
  ['from', 'to', 'mode', 'deck'].forEach(id => $(id).addEventListener('change', renderAll));
  $('matchup-metric').addEventListener('change', () => renderMatchup(filtered().matches));
  $('reset').onclick = () => {
    ['from', 'to'].forEach(id => $(id).value = '');
    ['mode', 'deck'].forEach(id => $(id).value = '');
    renderAll();
  };
  renderAll();
}
init();
</script></body></html>
"""


def build_report(since: date | None = None, until: date | None = None,
                 title_range: str | None = None, dataset: str = "both") -> str:
    """Render the page. ``dataset`` selects matches, safety concedes, or both."""
    dataset = (dataset or "both").lower()
    if dataset not in ("both", "matches", "concedes"):
        dataset = "both"
    want_matches = dataset in ("both", "matches")
    want_concedes = dataset in ("both", "concedes")
    matches = filter_range(data_log.read_matches(), since, until) if want_matches else []
    concedes = (filter_range(data_log.read_safety_concedes(), since, until)
                if want_concedes else [])
    label = title_range or _range_label(since, until)
    if dataset != "both":
        label += f" ({'matches' if dataset == 'matches' else 'safety concedes'})"
    payload = {
        "generated": datetime.now().astimezone().isoformat(timespec="seconds"),
        "range": {
            "from": since.isoformat() if since else None,
            "to": until.isoformat() if until else None,
        },
        "dataset": dataset,
        "show": {"matches": want_matches, "concedes": want_concedes},
        "matches": matches,
        "concedes": concedes,
        "summary": {
            "matches": summarise_matches(matches),
            "concedes": summarise_concedes(concedes),
        },
    }
    # Keep recorded labels from closing the inline <script> (or being read as
    # markup): the JSON is data, not HTML, so escape the characters that change
    # how a browser parses it. \u003c and friends decode back to the same text in JS.
    data = (json.dumps(payload, ensure_ascii=False)
            .replace("<", "\\u003c")
            .replace(">", "\\u003e")
            .replace("&", "\\u0026"))
    return (_TEMPLATE
            .replace("__RANGE__", label)
            .replace("__GENERATED__", payload["generated"])
            .replace("__DATA__", data))


def _range_label(since: date | None, until: date | None) -> str:
    if since and until:
        return f"{since.isoformat()} to {until.isoformat()}"
    if since:
        return f"from {since.isoformat()}"
    if until:
        return f"up to {until.isoformat()}"
    return "all recorded data"


def write_report(since: date | None = None, until: date | None = None,
                 out: Path | None = None, dataset: str = "both") -> Path:
    html = build_report(since, until, dataset=dataset)
    if out is None:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        suffix = "" if (dataset or "both") == "both" else f"-{dataset}"
        out = data_log.reports_dir() / f"farm-report{suffix}-{stamp}.html"
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Generate the local farm report.")
    parser.add_argument("--days", type=int, help="last N days (including today)")
    parser.add_argument("--since", type=str, help="YYYY-MM-DD")
    parser.add_argument("--until", type=str, help="YYYY-MM-DD")
    parser.add_argument("--all", action="store_true", help="everything recorded")
    parser.add_argument("--out", type=str, help="output .html path")
    parser.add_argument("--dataset", choices=["both", "matches", "concedes"], default="both",
                        help="which dataset the report covers (default both)")
    args = parser.parse_args(argv)

    since = date.fromisoformat(args.since) if args.since else None
    until = date.fromisoformat(args.until) if args.until else None
    if args.days:
        since = date.today() - timedelta(days=max(0, args.days - 1))
        until = date.today()
    if not (args.all or args.days or args.since or args.until):
        args.all = True

    path = write_report(since, until, Path(args.out) if args.out else None,
                        dataset=args.dataset)
    counts = []
    if args.dataset in ("both", "matches"):
        counts.append(f"{len(filter_range(data_log.read_matches(), since, until))} match(es)")
    if args.dataset in ("both", "concedes"):
        counts.append(f"{len(filter_range(data_log.read_safety_concedes(), since, until))} safety concede(s)")
    print(f"Report written: {path}")
    print(f"  {', '.join(counts)}, range {_range_label(since, until)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
