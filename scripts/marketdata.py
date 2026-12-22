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
INTRADAY = ROOT / "state" / "intraday"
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
    result = _yahoo_chart(symbol, dict(
        period1=int(datetime(start.year, start.month, start.day, tzinfo=timezone.utc).timestamp()),
        period2=int(datetime(end.year, end.month, end.day, tzinfo=timezone.utc).timestamp()),
        interval="1d", events="div,split", includeAdjustedClose="true"), currency)
    return _daily_rows(symbol, result)


def _yahoo_chart(symbol, params, currency=None):
    """One chart API result, checked for granularity and currency; query1 then query2."""
    query = urllib.parse.urlencode(params)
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
    if meta.get("dataGranularity") != params["interval"]:
        raise RuntimeError(f"Yahoo returned granularity {meta.get('dataGranularity')}, not {params['interval']}")
    if currency and meta.get("currency") != currency:
        raise RuntimeError(f"Currency {meta.get('currency')} differs from watchlist {currency}")
    return result


def _daily_rows(symbol, result):
    meta = result["meta"]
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


def yahoo_intraday_days(symbol, days, currency=None):
    """OHLC composed from Yahoo 5-minute bars for completed past sessions. {date: record}

    An approximation: the opening/closing auction can be missing, so values may differ slightly from the official
    daily bar. Callers must label it and must not archive it as an official close. Yahoo keeps about 60 days.
    """
    wanted = {d for d in days if 0 < (date.today() - date.fromisoformat(d)).days <= 55}
    if not wanted:
        return {}
    first, last = date.fromisoformat(min(wanted)), date.fromisoformat(max(wanted))
    result = _yahoo_chart(symbol, dict(
        period1=int(datetime(first.year, first.month, first.day, tzinfo=timezone.utc).timestamp()) - 86400,
        period2=int(datetime(last.year, last.month, last.day, tzinfo=timezone.utc).timestamp()) + 2 * 86400,
        interval="5m", includePrePost="false"), currency)
    quote, offset = result["indicators"]["quote"][0], result["meta"].get("gmtoffset", 0)
    out = {}
    for i, stamp in enumerate(result.get("timestamp") or []):
        o, h, l, c = (quote[k][i] for k in ("open", "high", "low", "close"))
        day = datetime.fromtimestamp(stamp + offset, timezone.utc).date().isoformat()
        if day not in wanted or None in (o, h, l, c):
            continue
        rec = out.setdefault(day, dict(date=day, open=o, high=h, low=l, close=c, bars_5m=0))
        rec.update(high=max(rec["high"], h), low=min(rec["low"], l), close=c, bars_5m=rec["bars_5m"] + 1)
    for rec in out.values():
        rec.update({k: _num(rec[k]) for k in ("open", "high", "low", "close")})
        rec.update(source="Yahoo 5m composite", approximate=True, currency=result["meta"].get("currency"),
                   url=f"https://finance.yahoo.com/quote/{symbol}/")
    return out


def gap_bars(instrument_id, symbol, days, currency=None):
    """5-minute composites for `days`, kept in state/intraday/ because the vendor drops them after ~60 days."""
    folder, out, todo = INTRADAY / instrument_id, {}, []
    for day in sorted(days):
        path = folder / f"{day}.json"
        if path.exists():
            out[day] = json.loads(path.read_text(encoding="utf-8"))
        else:
            todo.append(day)
    for day, rec in yahoo_intraday_days(symbol, todo, currency).items() if todo else ():
        rec["fetched_at"] = datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{day}.json").write_text(json.dumps(rec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        out[day] = rec
    return out


def yahoo_last(symbol):
    """Latest traded price of an instrument that is still trading (futures). Reference only."""
    meta = _yahoo_chart(symbol, dict(range="1d", interval="5m"))["meta"]
    price, prev = meta["regularMarketPrice"], meta.get("previousClose") or meta.get("chartPreviousClose")
    return dict(price=price, as_of=datetime.fromtimestamp(meta["regularMarketTime"], timezone.utc).isoformat(timespec="seconds"),
                previous_close=prev, chg_pct=None if not prev else round((price / prev - 1) * 100, 2),
                url=f"https://finance.yahoo.com/quote/{urllib.parse.quote(symbol)}/")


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
