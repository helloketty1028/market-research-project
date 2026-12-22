"""Build and maintain history/<id>/ for forecast.py and downside.py.

  python scripts/history.py backfill [--id ID] [--years 10]   # one-off, needs exchange_calendars
  python scripts/history.py calendar [--id ID]                # extend sessions.csv, needs exchange_calendars
  python scripts/history.py update [--id ID]                  # daily increment, standard library only

Files per instrument (formats from setup/model.md and setup/research.md):
  risk_bars.csv     date,open,high,low,close,volume,source  (split-adjusted price, no dividend adjustment)
  total_return.csv  date,level  (vendor dividend+split adjusted series, chained day by day after backfill)
  sessions.csv      date  (independent exchange calendar, to at least 60 sessions ahead)
  source.json       basis, sources, calendar source, gaps and coverage
Existing dates are never rewritten; a later vendor value that differs is reported as a conflict.
"""
import argparse
import csv
import json
import sys
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from daily import ROOT, SGT, read_watchlist  # noqa: E402
import marketdata  # noqa: E402

CALENDARS = {"US": "XNYS", "HK": "XHKG", "SG": "XSES", "CN": "XSHG"}
BAR_FIELDS = ["date", "open", "high", "low", "close", "volume", "source"]
AHEAD_DAYS = 400


def folder(key):
    return ROOT / "history" / key


def read_rows(path):
    if not path.exists():
        return []
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def write_rows(path, fields, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields, lineterminator="\n", extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    tmp.replace(path)


def write_json(path, value):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def exchange_sessions(market, start, end):
    import exchange_calendars as xcals  # setup-time dependency only
    cal = xcals.get_calendar(CALENDARS[market], start=max(start, date(1990, 1, 1)).isoformat())
    last = cal.last_session.date()
    days = [d.date() for d in cal.sessions_in_range(start.isoformat(), min(end, last).isoformat())]
    source = f"exchange_calendars {xcals.__version__} {CALENDARS[market]}"
    extra, note = supplement(market, last, end)
    return days + extra, source + note


def supplement(market, after, end, path=None):
    """Weekdays minus the closures in config/calendar-supplement.json, only for years the library does not cover."""
    path = path or ROOT / "config" / "calendar-supplement.json"
    entry = json.loads(path.read_text(encoding="utf-8")).get(market, {}) if path.exists() else {}
    days, used = [], []
    for year in range(after.year + (after.month == 12), end.year + 1):
        info = entry.get(str(year))
        if not info:
            break  # never guess a year without a listed source
        closed = set(info["closed"])
        d = max(after + timedelta(days=1), date(year, 1, 1))
        while d <= min(end, date(year, 12, 31)):
            if d.weekday() < 5 and d.isoformat() not in closed:
                days.append(d)
            d += timedelta(days=1)
        used.append(f"{year} {info['status']}")
    return days, f"; config/calendar-supplement.json ({', '.join(used)})" if used else ""


def history_symbol(asset):
    return asset.get("history_symbol") or asset["quote_symbol"]


MAX_GAP_RUN = 2  # consecutive vendor-missing sessions that may be excluded instead of cutting history


def align(bars, sessions, max_run=MAX_GAP_RUN):
    """Match vendor bars to the exchange calendar.

    A run of at most `max_run` consecutive calendar sessions with no vendor bar, between two sessions
    that do have bars, is excluded from sessions.csv and listed in source.json (never filled in).
    A longer run (suspension, vendor outage) cuts the history: only data after it is kept.
    Vendor rows on non-calendar days are dropped and listed.
    """
    calendar = set(sessions)
    extra = [b["date"] for b in bars if date.fromisoformat(b["date"]) not in calendar]
    have = {b["date"]: b for b in bars if date.fromisoformat(b["date"]) in calendar}
    info = dict(extra_vendor_rows=extra, excluded_sessions=[], dropped_before=None, max_gap_run=max_run)
    if not have:
        return [], [], info
    first, last = min(have), max(have)
    span = [d.isoformat() for d in sessions if first <= d.isoformat() <= last]
    runs, run = [], []
    for d in span:
        if d in have:
            if run:
                runs.append(run)
            run = []
        else:
            run.append(d)
    cut = max((r[-1] for r in runs if len(r) > max_run), default=None)
    excluded = [d for r in runs if len(r) <= max_run for d in r if cut is None or d > cut]
    kept = [have[d] for d in span if d in have and (cut is None or d > cut)]
    info.update(excluded_sessions=excluded, dropped_before=cut)
    skip = set(excluded)
    start = date.fromisoformat(kept[0]["date"])
    out_sessions = [d for d in sessions if d >= start and d.isoformat() not in skip]
    return kept, out_sessions, info


def backfill(key, asset, years):
    today = datetime.now(SGT).date()
    start = today - timedelta(days=int(365.25 * years))
    symbol = history_symbol(asset)
    bars, meta = marketdata.yahoo_bars(symbol, start, today + timedelta(days=1), currency=asset["currency"])
    bars = [b for b in bars if date.fromisoformat(b["date"]) < today and b["adjclose"]]
    sessions, cal_source = exchange_sessions(asset["market"], start, today + timedelta(days=AHEAD_DAYS))
    kept, sessions, gaps = align(bars, sessions)
    if not kept:
        raise ValueError(f"{key}: no usable bars from Yahoo {symbol}")
    for b in kept:
        b["source"] = "Yahoo Finance"
    d = folder(key)
    write_rows(d / "risk_bars.csv", BAR_FIELDS, kept)
    write_rows(d / "total_return.csv", ["date", "level"], [dict(date=b["date"], level=b["adjclose"]) for b in kept])
    write_rows(d / "sessions.csv", ["date"], [dict(date=s.isoformat()) for s in sessions])
    write_json(d / "source.json", dict(
        basis="total_return",
        source=f"Yahoo Finance chart API v8, {symbol}, adjclose (vendor dividend+split adjustment, "
               "not independently verified); daily increments chained from same-response adjclose ratios",
        price_source=f"Yahoo Finance chart API v8, {symbol}, close/low (split-adjusted, not dividend-adjusted)",
        calendar_source=cal_source, currency=asset["currency"], vendor_name=meta["name"],
        vendor_exchange=meta["exchange"], backfilled_at=datetime.now(SGT).isoformat(timespec="seconds"),
        requested_start=start.isoformat(), first_date=kept[0]["date"], last_date=kept[-1]["date"],
        sessions=len(kept), gaps=gaps,
        gap_policy=f"Calendar sessions with no vendor bar, in runs of at most {MAX_GAP_RUN}, are excluded from "
                   "sessions.csv (the close-to-close move across them is kept); longer runs cut the history. "
                   "No bar is filled in or estimated.",
        note="history/ is research input; quotes in state/ stay the archive of record."))
    return f"{key}: {len(kept)} sessions {kept[0]['date']}..{kept[-1]['date']}, " \
           f"excluded {gaps['excluded_sessions'] or 'none'}, cut before {gaps['dropped_before'] or 'none'}"


def extend_calendar(key, asset):
    d = folder(key)
    rows = read_rows(d / "sessions.csv")
    if not rows:
        raise ValueError(f"{key}: run backfill first")
    first = date.fromisoformat(rows[0]["date"])
    today = datetime.now(SGT).date()
    sessions, cal_source = exchange_sessions(asset["market"], first, today + timedelta(days=AHEAD_DAYS))
    meta = json.loads((d / "source.json").read_text(encoding="utf-8"))
    skip = set(meta.get("gaps", {}).get("excluded_sessions", []))
    sessions = [s for s in sessions if s.isoformat() not in skip]
    old = [date.fromisoformat(r["date"]) for r in rows]
    past_old = [s for s in old if s < today]
    past_new = [s for s in sessions if s < today]
    if past_old != past_new:
        raise ValueError(f"{key}: calendar library changed past sessions; review before replacing")
    write_rows(d / "sessions.csv", ["date"], [dict(date=s.isoformat()) for s in sessions])
    meta["calendar_source"] = cal_source
    meta["calendar_extended_at"] = datetime.now(SGT).isoformat(timespec="seconds")
    write_json(d / "source.json", meta)
    return f"{key}: calendar to {sessions[-1]}"


def append(key, fetched, archived_close=None):
    """Merge newer bars into history. fetched = {"source": name, "bars": [...]} from marketdata."""
    d = folder(key)
    bars_rows, levels = read_rows(d / "risk_bars.csv"), read_rows(d / "total_return.csv")
    sessions = marketdata.read_sessions(key)
    if not bars_rows or not sessions:
        return f"{key}: no history yet (run backfill)"
    last = bars_rows[-1]["date"]
    by_day = {b["date"]: b for b in fetched["bars"]}
    conflicts = [day for day, row in ((r["date"], r) for r in bars_rows[-30:])
                 if day in by_day and Decimal(by_day[day]["close"]) != Decimal(row["close"])]
    todo = [s.isoformat() for s in sessions if s.isoformat() > last and s < datetime.now(SGT).date()]
    fetched_bars = [b for b in fetched["bars"] if not b.get("placeholder")]
    by_day = {b["date"]: b for b in fetched_bars}
    added, notes, excluded = [], [], []
    for i, day in enumerate(todo):
        bar = by_day.get(day)
        if bar is None:
            later = [d for d in todo[i + 1:i + 1 + MAX_GAP_RUN + 1] if d in by_day]
            run = len(excluded) + 1 if excluded and excluded[-1] == todo[i - 1] else 1
            if later and run <= MAX_GAP_RUN:
                excluded.append(day)  # vendor skipped a session but has later ones: exclude, never fill
                continue
            notes.append(f"stop at missing session {day}")
            break
        if archived_close and day in archived_close and Decimal(bar["close"]) != Decimal(archived_close[day]):
            notes.append(f"{day} close {bar['close']} differs from archived {archived_close[day]}")
            break
        added.append(dict(bar, source=fetched["source"]))
    if not added:
        return f"{key}: up to date at {last}" + ("; " + "; ".join(notes) if notes else "") + \
            (f"; vendor differs on {conflicts}" if conflicts else "")
    write_rows(d / "risk_bars.csv", BAR_FIELDS, bars_rows + added)
    if excluded:
        skip = set(excluded)
        write_rows(d / "sessions.csv", ["date"], [dict(date=s.isoformat()) for s in sessions if s.isoformat() not in skip])
        meta = json.loads((d / "source.json").read_text(encoding="utf-8"))
        meta.setdefault("gaps", {}).setdefault("excluded_sessions", []).extend(excluded)
        write_json(d / "source.json", meta)
        notes.append(f"excluded vendor-missing sessions {excluded}")
    # Chain total-return levels with ratios from one response, so a vendor re-basing cannot break the series.
    level_note = ""
    if levels and levels[-1]["date"] == last and by_day.get(last, {}).get("adjclose"):
        prev_level, prev_adj, new_levels = Decimal(levels[-1]["level"]), Decimal(by_day[last]["adjclose"]), []
        for bar in added:
            if not bar.get("adjclose"):
                level_note = f"; total_return stops at {new_levels[-1]['date'] if new_levels else last} (no adjclose)"
                break
            prev_level = prev_level * Decimal(bar["adjclose"]) / prev_adj
            prev_adj = Decimal(bar["adjclose"])
            new_levels.append(dict(date=bar["date"], level=format(prev_level.quantize(Decimal("0.000001")).normalize(), "f")))
        write_rows(d / "total_return.csv", ["date", "level"], levels + new_levels)
    else:
        level_note = f"; total_return not extended ({fetched['source']} has no adjclose for {last})"
    return f"{key}: +{len(added)} to {added[-1]['date']} via {fetched['source']}" + level_note + \
        ("; " + "; ".join(notes) if notes else "") + (f"; vendor differs on {conflicts}" if conflicts else "")


def archived_closes(key):
    out = {}
    for path in (ROOT / "state" / key).glob("*.json"):
        try:
            out[path.stem] = json.loads(path.read_text(encoding="utf-8"))["close"]
        except (ValueError, KeyError):
            pass
    return out


def update(key, asset):
    row, fetched = marketdata.fetch_quote(dict(asset, id=key), datetime.now(SGT).date(), history_symbol=True)
    if fetched is None:
        return f"{key}: fetch failed: {row.get('reason')}"
    return append(key, fetched, archived_closes(key))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["backfill", "calendar", "update"])
    parser.add_argument("--id")
    parser.add_argument("--years", type=float, default=10)
    args = parser.parse_args()
    watch = read_watchlist()
    keys = [args.id] if args.id else list(watch)
    status = 0
    for key in keys:
        try:
            if args.command == "backfill":
                print(backfill(key, watch[key], args.years))
            elif args.command == "calendar":
                print(extend_calendar(key, watch[key]))
            else:
                print(update(key, watch[key]))
        except Exception as exc:
            status = 2
            print(f"{key}: {args.command} failed: {exc}")
    return status


if __name__ == "__main__":
    sys.exit(main())
