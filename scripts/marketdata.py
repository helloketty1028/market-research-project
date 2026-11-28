"""Daily-bar fetchers, trading-calendar helpers and the quote fallback chain. Standard library only.

Sources are tried in the order configured in config/watchlist.csv: the primary `source`, then
each entry of `fallback_sources` ("Name=vendor_symbol;Name=vendor_symbol"). A source whose newest
bar is older than the expected session (from history/<id>/sessions.csv) counts as stale and the
next source is tried. Every attempt is kept so a report can show why each source failed.
"""
import csv
import io
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UA = {"User-Agent": "Mozilla/5.0 (research script)"}
YAHOO_HOSTS = ("query1.finance.yahoo.com", "query2.finance.yahoo.com")


def _get(url, timeout=30):
    request = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8", "replace")


def _num(value):
    """Yahoo returns floats such as 14.649999618530273; keep a short decimal string."""
    if value is None:
        return None
    return format(Decimal(repr(float(value))).quantize(Decimal("0.0001")).normalize(), "f")


def yahoo_bars(symbol, start=None, end=None, currency=None):
    """Daily bars from the Yahoo Finance chart API. close is split-adjusted, adjclose also dividend-adjusted."""
    start = start or date.today() - timedelta(days=45)
    end = end or date.today() + timedelta(days=1)
    query = urllib.parse.urlencode(dict(
        period1=int(datetime(start.year, start.month, start.day, tzinfo=timezone.utc).timestamp()),
        period2=int(datetime(end.year, end.month, end.day, tzinfo=timezone.utc).timestamp()),
        interval="1d", events="div,split", includeAdjustedClose="true"))
    errors = []
    for host in YAHOO_HOSTS:
        url = f"https://{host}/v8/finance/chart/{urllib.parse.quote(symbol)}?{query}"
        try:
            payload = json.loads(_get(url))
            break
        except (urllib.error.URLError, OSError, ValueError) as exc:
            errors.append(f"{host}: {exc}")
            time.sleep(1.5)
    else:
        raise RuntimeError("; ".join(errors))
    chart = payload.get("chart") or {}
    if chart.get("error") or not chart.get("result"):
        raise RuntimeError(f"Yahoo error: {chart.get('error')}")
    result = chart["result"][0]
    meta = result["meta"]
    if meta.get("dataGranularity") != "1d":
        raise RuntimeError(f"Yahoo returned granularity {meta.get('dataGranularity')}, not 1d")
    if currency and meta.get("currency") != currency:
        raise RuntimeError(f"Currency {meta.get('currency')} differs from watchlist {currency}")
    quote = result["indicators"]["quote"][0]
    adj = (result["indicators"].get("adjclose") or [{}])[0].get("adjclose")
    offset = meta.get("gmtoffset", 0)
    bars, placeholders = [], []
    for i, stamp in enumerate(result.get("timestamp") or []):
        row = {k: quote[k][i] for k in ("open", "high", "low", "close", "volume")}
        day = datetime.fromtimestamp(stamp + offset, timezone.utc).date().isoformat()
        if row["close"] is None or row["low"] is None:
            placeholders.append(day)  # row exists but the vendor has not filled the close yet
            continue
        bars.append(dict(date=day, open=_num(row["open"]), high=_num(row["high"]), low=_num(row["low"]),
                         close=_num(row["close"]), adjclose=_num(adj[i]) if adj and adj[i] is not None else None,
                         volume=str(int(row["volume"] or 0))))
    # A live, unfinished session can appear as the last row; Yahoo uses the session's own date.
    regular = (meta.get("currentTradingPeriod") or {}).get("regular") or {}
    if bars and regular.get("end") and time.time() < regular["end"]:
        today_local = datetime.fromtimestamp(regular["end"] + offset, timezone.utc).date().isoformat()
        if bars[-1]["date"] == today_local:
            bars.pop()
    return dedupe(bars), dict(url=f"https://finance.yahoo.com/quote/{symbol}/history/", currency=meta.get("currency"),
                              name=meta.get("longName") or meta.get("shortName"), exchange=meta.get("fullExchangeName"),
                              placeholders=placeholders)


def stooq_bars(symbol, **_):
    """Daily bars from stooq CSV (split-adjusted, no dividend adjustment)."""
    url = f"https://stooq.com/q/d/l/?s={urllib.parse.quote(symbol.lower())}&i=d"
    text = _get(url)
    if not text.startswith("Date,"):
        hint = "anti-bot challenge page" if "<html" in text.lower() else text[:80].strip()
        raise RuntimeError(f"stooq did not return CSV ({hint})")
    bars = [dict(date=r["Date"], open=r["Open"], high=r["High"], low=r["Low"], close=r["Close"],
                 adjclose=None, volume=r.get("Volume") or "0") for r in csv.DictReader(io.StringIO(text))]
    return dedupe(bars), dict(url=url, currency=None, name=None, exchange=None, placeholders=[])


FETCHERS = {"Yahoo Finance": yahoo_bars, "Stooq": stooq_bars}


def dedupe(bars):
    by_day = {}
    for bar in bars:
        by_day[bar["date"]] = bar  # last write for a date wins inside one response
    return [by_day[d] for d in sorted(by_day)]


def read_sessions(instrument_id):
    path = ROOT / "history" / instrument_id / "sessions.csv"
    if not path.exists():
        return None
    with path.open(encoding="utf-8-sig", newline="") as f:
        return [date.fromisoformat(r["date"]) for r in csv.DictReader(f)]


def expected_session(sessions, batch_day):
    """Last exchange session strictly before the SGT batch date (same rule as daily.py)."""
    if not sessions or sessions[-1] < batch_day:
        return None
    earlier = [d for d in sessions if d < batch_day]
    return earlier[-1] if earlier else None


def chain(instrument):
    """[(source name, vendor symbol)] in configured order."""
    order = [(instrument["source"], instrument["quote_symbol"])]
    for item in filter(None, (instrument.get("fallback_sources") or "").split(";")):
        name, _, symbol = item.partition("=")
        order.append((name.strip(), symbol.strip()))
    return order


def fetch_quote(instrument, batch_day, history_symbol=False):
    """Walk the fallback chain. Returns (batch row, bars from the source used or None)."""
    key = instrument["id"]
    sessions = read_sessions(key)
    expected = expected_session(sessions, batch_day)
    attempts, best = [], None
    sources = chain(instrument)
    if history_symbol and instrument.get("history_symbol"):
        sources = [("Yahoo Finance", instrument["history_symbol"])] + sources[1:]
    for name, symbol in sources:
        fetcher = FETCHERS.get(name)
        if fetcher is None:
            attempts.append(dict(source=name, result="skipped", error="no scripted fetcher; query via connector"))
            continue
        try:
            bars, meta = fetcher(symbol, currency=instrument["currency"])
            bars = [b for b in bars if date.fromisoformat(b["date"]) < batch_day]
            if not bars:
                raise RuntimeError("no completed sessions returned")
        except Exception as exc:  # keep going: each source failure is recorded
            attempts.append(dict(source=name, symbol=symbol, result="error", error=str(exc)[:300]))
            continue
        latest = date.fromisoformat(bars[-1]["date"])
        fresh = expected is not None and latest >= expected
        attempt = dict(source=name, symbol=symbol, result="fresh" if fresh else "stale",
                       latest=latest.isoformat(), url=meta["url"])
        pending = [d for d in meta.get("placeholders", []) if d > latest.isoformat() and date.fromisoformat(d) < batch_day]
        if pending:
            attempt["error"] = f"{', '.join(pending)} 行存在但收盘价为空（供应商未更新），最新有效 {latest}"
        attempts.append(attempt)
        candidate = (latest, name, bars, meta)
        if best is None or latest > best[0]:
            best = candidate
        if fresh:
            break
    base = dict(id=key, symbol=instrument["symbol"], currency=instrument["currency"],
                expected=expected.isoformat() if expected else None,
                checked_at=datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds"),
                attempts=attempts)
    if best is None:
        return dict(base, status="unavailable", reason=summarize(attempts)), None
    latest, name, bars, meta = best
    stale = expected is None or latest < expected
    row = dict(base, status="stale" if stale else "ok", date=latest.isoformat(), close=bars[-1]["close"],
               source=name, as_of=latest.isoformat(), stale=stale, url=meta["url"])
    if stale:
        row["reason"] = ("交易日历缺失或过期，无法确认新鲜度" if expected is None
                         else f"应有 {expected}，最新可用 {latest}") + "；" + summarize(attempts)
    return row, dict(source=name, bars=bars)


def summarize(attempts):
    parts = []
    for a in attempts:
        detail = a.get("error") or f"最新 {a.get('latest')}"
        parts.append(f"{a['source']}: {a['result']} ({detail})")
    return "; ".join(parts)
