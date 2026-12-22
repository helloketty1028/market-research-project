"""Multi-horizon price ranges, support/resistance, ATR stop, staged-buy reference and market-risk tier (rng-v1).

  python scripts/ranges.py issue --ids US-QQQ             # AM: seal after the US close
  python scripts/ranges.py issue --markets HK,SG,CN       # PM: seal after the Asian close
  python scripts/ranges.py score --markets US             # AM: score every expired US horizon
  python scripts/ranges.py score --markets HK,SG,CN       # PM: score every expired Asian horizon
  python scripts/ranges.py card --id HK-02899 --input notes.json   # weekly risk card (adds event/fundamental/sentiment)
  python scripts/ranges.py stats [--last 120]             # weekly / monthly: coverage, width, stops, card tiers

Standard library only. Inputs: history/<id>/risk_bars.csv (split-adjusted OHLC) and sessions.csv, extended in
memory with newer Yahoo bars for the same symbol (history/ itself is only appended by daily.py). A newer vendor
bar that disagrees with an archived date by more than 0.5% stops the run for that id.

Model rng-v1 (fixed; changing any constant means rng-v2):
  sigma  = sqrt(0.5*EWMA(lambda=0.94)^2 + 0.5*SD(252)^2) of daily log close returns
  80% band for h sessions = close * exp(+/-1.2816 * sigma * sqrt(h)), h = 5, 21, 63 (about 1 week / 1 month / 3 months)
  ATR14 (Wilder), stop = close - 2*ATR14; support = 20/60-session lowest low, resistance = highest high; SMA50/200
  staged buys (reference only): 30% at 20-session support, 30% one ATR lower, 40% two ATR lower
  market tier: red if vol percentile >= 80 and (drawdown from 252-session high <= -20% or below SMA200);
               yellow if vol percentile >= 60 or drawdown <= -10% or below SMA200; else green
Sealed files are never overwritten; scores are written once per horizon.
"""
import argparse
import csv
import json
import math
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import marketdata  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SGT = timezone(timedelta(hours=8))
VERSION = "rng-v1"
CARD_VERSION = "risk-v1"
HORIZONS = (5, 21, 63)
Z80 = 1.2816
NOMINAL = 0.80
ISSUED = ROOT / "state" / "ranges"
SCORED = ROOT / "state" / "range-scores"
CARDS = ROOT / "state" / "riskcards"
TIER_RANK = {"green": 0, "yellow": 1, "red": 2}


def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def watchlist():
    rows = read_csv(ROOT / "config" / "watchlist.csv")
    return {r["id"]: r for r in rows if r["enabled"] == "yes"}


def load_bars(asset, fetch=True):
    """Archived bars plus newer vendor bars (same symbol, same split basis). Returns bars, sessions, notes."""
    key = asset["id"]
    folder = ROOT / "history" / key
    bars = [dict(date=r["date"], open=float(r["open"]), high=float(r["high"]), low=float(r["low"]), close=float(r["close"]))
            for r in read_csv(folder / "risk_bars.csv")]
    sessions = [r["date"] for r in read_csv(folder / "sessions.csv")]
    notes = dict(archived_last=bars[-1]["date"], vendor=None, url=None)
    if fetch:
        symbol = asset.get("history_symbol") or asset["quote_symbol"]
        fresh, meta = marketdata.yahoo_bars(symbol, start=date.fromisoformat(bars[-1]["date"]) - timedelta(days=10),
                                            currency=asset["currency"])
        notes.update(vendor=f"Yahoo Finance {symbol}", url=meta["url"])
        archived = {b["date"]: b for b in bars}
        for b in fresh:
            if b["date"] in archived:
                old = archived[b["date"]]["close"]
                if abs(float(b["close"]) / old - 1) > 0.005:
                    raise RuntimeError(f"{key} {b['date']}: vendor close {b['close']} vs archived {old}")
            elif b["date"] > bars[-1]["date"]:
                if b["date"] not in sessions:
                    raise RuntimeError(f"{key} {b['date']}: vendor bar is not in sessions.csv")
                bars.append(dict(date=b["date"], open=float(b["open"]), high=float(b["high"]),
                                 low=float(b["low"]), close=float(b["close"])))
        # Days inside the series with no official daily bar: use a labelled 5-minute composite, in memory only.
        # The newest bar is never composed, so an origin close is always an official one.
        have = {b["date"] for b in bars}
        recent = bars[-15:][0]["date"]
        gaps = {d for d in list(sessions) + meta.get("placeholders", []) if recent < d < bars[-1]["date"] and d not in have}
        gaps |= {p.stem for p in (marketdata.INTRADAY / key).glob("*.json")
                 if bars[0]["date"] < p.stem < bars[-1]["date"] and p.stem not in have}
        if gaps:
            try:
                filled = marketdata.gap_bars(key, symbol, gaps, asset["currency"])
            except Exception as exc:  # the gap stays listed under missing_sessions
                filled, notes["composite_error"] = {}, str(exc)[:200]
            for d, rec in filled.items():
                bars.append(dict(date=d, composite=True, **{k: float(rec[k]) for k in ("open", "high", "low", "close")}))
            bars.sort(key=lambda b: b["date"])
            if filled:
                notes["composite_5m_sessions"] = sorted(filled)
    expected = [d for d in sessions if bars[0]["date"] <= d <= bars[-1]["date"]]
    have = {b["date"] for b in bars}
    missing = [d for d in expected if d not in have]
    if missing[-5:]:
        notes["missing_sessions"] = missing[-5:]
    return bars, sessions, notes


def log_returns(closes):
    return [math.log(b / a) for a, b in zip(closes, closes[1:])]


def sigma_blend(rets):
    var = rets[0] ** 2
    for r in rets[1:]:
        var = 0.94 * var + 0.06 * r * r
    tail = rets[-252:]
    mean = sum(tail) / len(tail)
    sd = math.sqrt(sum((r - mean) ** 2 for r in tail) / (len(tail) - 1))
    return math.sqrt(0.5 * var + 0.5 * sd * sd), math.sqrt(var), sd


def atr14(bars):
    trs = [max(b["high"] - b["low"], abs(b["high"] - a["close"]), abs(b["low"] - a["close"])) for a, b in zip(bars, bars[1:])]
    value = sum(trs[:14]) / 14
    for tr in trs[14:]:
        value = (value * 13 + tr) / 14
    return value


def vol_percentile(closes, years=3):
    rets = log_returns(closes[-(252 * years + 22):])
    vols = [math.sqrt(sum(r * r for r in rets[i - 21:i]) / 21) for i in range(21, len(rets) + 1)]
    now = vols[-1]
    return round(100 * sum(1 for v in vols if v <= now) / len(vols)), now


def market_tier(close, sma200, dd, vpct):
    below = sma200 is not None and close < sma200
    if vpct >= 80 and (dd <= -20 or below):
        return "red"
    if vpct >= 60 or dd <= -10 or below:
        return "yellow"
    return "green"


def compute(asset, bars, sessions):
    if len(bars) < 260:
        raise RuntimeError(f"only {len(bars)} bars; rng-v1 needs 260")
    closes = [b["close"] for b in bars]
    close, origin = closes[-1], bars[-1]["date"]
    sigma, ewma, sd = sigma_blend(log_returns(closes))
    atr = atr14(bars[-120:])
    idx = sessions.index(origin) if origin in sessions else None
    bands = {}
    for h in HORIZONS:
        half = Z80 * sigma * math.sqrt(h)
        expiry = sessions[idx + h] if idx is not None and idx + h < len(sessions) else None
        bands[f"h{h}"] = dict(sessions=h, expiry=expiry, low=round(close * math.exp(-half), 4),
                              high=round(close * math.exp(half), 4), width_pct=round((math.exp(half) - math.exp(-half)) * 100, 2),
                              note=None if expiry else "sessions.csv 未覆盖到期日，需运行 history.py calendar")
    sma = lambda n: round(sum(closes[-n:]) / n, 4)  # noqa: E731
    high252 = max(b["high"] for b in bars[-252:])
    dd = round((close / high252 - 1) * 100, 2)
    vpct, vnow = vol_percentile(closes)
    sup20 = min(b["low"] for b in bars[-20:])
    tranches = [dict(weight=w, price=round(sup20 - k * atr, 4)) for w, k in ((0.3, 0), (0.3, 1), (0.4, 2))]
    return dict(version=VERSION, id=asset["id"], market=asset["market"], currency=asset["currency"], origin=origin,
                close=close, sigma_daily=round(sigma, 5), sigma_ewma=round(ewma, 5), sigma_252=round(sd, 5),
                confidence=NOMINAL, bands=bands, atr14=round(atr, 4), stop=round(close - 2 * atr, 4),
                support={"s20": round(sup20, 4), "s60": round(min(b["low"] for b in bars[-60:]), 4)},
                resistance={"r20": round(max(b["high"] for b in bars[-20:]), 4), "r60": round(max(b["high"] for b in bars[-60:]), 4)},
                sma50=sma(50), sma200=sma(200), dd_252=dd, vol_pct_3y=vpct, vol_21d_daily=round(vnow, 5),
                staged_buys=[t for t in tranches if t["price"] < close],
                market_tier=market_tier(close, sma(200), dd, vpct),
                disclaimer="区间基于历史波动率，是统计参考，不是买卖建议；价位可能被跌穿或突破。")


def selected(args):
    assets = watchlist()
    if args.ids:
        return [assets[i] for i in args.ids.split(",")]
    markets = set(args.markets.split(","))
    return [a for a in assets.values() if a["market"] in markets]


def issue(args):
    out = []
    for asset in selected(args):
        try:
            bars, sessions, notes = load_bars(asset)
            rec = compute(asset, bars, sessions)
            path = ISSUED / rec["origin"] / f"{asset['id']}.json"
            if path.exists():
                out.append(dict(id=asset["id"], status="exists", path=str(path.relative_to(ROOT))))
                continue
            rec.update(issued_at=datetime.now(SGT).isoformat(timespec="seconds"), data=notes)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(rec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            out.append(dict(id=asset["id"], status="sealed", origin=rec["origin"], close=rec["close"], tier=rec["market_tier"],
                            **{k: [v["low"], v["high"]] for k, v in rec["bands"].items()}, stop=rec["stop"],
                            path=str(path.relative_to(ROOT))))
        except Exception as exc:
            out.append(dict(id=asset["id"], status="unavailable", reason=str(exc)[:300]))
    print(json.dumps(out, ensure_ascii=False, indent=2))


def score(args):
    ids = {a["id"]: a for a in selected(args)}
    cache, done, pending = {}, [], []
    for path in sorted(ISSUED.glob("*/*.json")) if ISSUED.exists() else []:
        rec = json.loads(path.read_text(encoding="utf-8"))
        if rec["id"] not in ids or rec.get("version") != VERSION:
            continue
        for key, band in rec["bands"].items():
            out = SCORED / rec["origin"] / f"{rec['id']}-{key}.json"
            if out.exists():
                continue
            if rec["id"] not in cache:
                try:
                    cache[rec["id"]] = load_bars(ids[rec["id"]])
                except Exception as exc:
                    cache[rec["id"]] = exc
            got = cache[rec["id"]]
            if isinstance(got, Exception):
                pending.append(dict(id=rec["id"], origin=rec["origin"], horizon=key, reason=str(got)[:200]))
                continue
            bars, sessions, notes = got
            by = {b["date"]: b for b in bars}
            expiry = band["expiry"]
            if not expiry:  # sealed before sessions.csv reached the expiry: count sessions now, file untouched
                n = sessions.index(rec["origin"]) + band["sessions"] if rec["origin"] in sessions else len(sessions)
                if n >= len(sessions):
                    pending.append(dict(id=rec["id"], origin=rec["origin"], horizon=key, reason="sessions.csv 未覆盖到期日"))
                    continue
                expiry = sessions[n]
            if expiry > bars[-1]["date"]:
                continue  # not expired yet
            window = [b for b in bars if rec["origin"] < b["date"] <= expiry]
            composite = [b["date"] for b in window if b.get("composite")]
            if expiry in composite:
                pending.append(dict(id=rec["id"], origin=rec["origin"], horizon=key, reason="到期日只有 5 分钟合成价，待正式日线"))
                continue
            if expiry not in by or len(window) != band["sessions"]:
                pending.append(dict(id=rec["id"], origin=rec["origin"], horizon=key, reason="到期日或区间内行情缺失，待补评"))
                continue
            end = by[expiry]["close"]
            lo, hi = min(b["low"] for b in window), max(b["high"] for b in window)
            stop_hit = lo <= rec["stop"]
            result = dict(version=VERSION, id=rec["id"], market=rec["market"], origin=rec["origin"], horizon=key,
                          expiry=expiry, band=[band["low"], band["high"]], width_pct=band["width_pct"],
                          close_at_expiry=end, covered=band["low"] <= end <= band["high"],
                          miss_side=None if band["low"] <= end <= band["high"] else ("below" if end < band["low"] else "above"),
                          touched_low=lo <= band["low"], touched_high=hi >= band["high"],
                          support_s20=rec["support"]["s20"], support_touched=lo <= rec["support"]["s20"],
                          support_held=end >= rec["support"]["s20"],
                          stop=rec["stop"], stop_triggered=stop_hit,
                          after_stop=None if not stop_hit else ("继续下跌（止损有效）" if end < rec["stop"] else "收回止损位（被洗出）"),
                          tier_at_issue=rec["market_tier"], fwd_return_pct=round((end / rec["close"] - 1) * 100, 2),
                          max_drawdown_pct=min(0.0, round((lo / rec["close"] - 1) * 100, 2)),
                          scored_at=datetime.now(SGT).isoformat(timespec="seconds"), source=notes.get("url"))
            if not band["expiry"]:
                result["expiry_note"] = "封存时日历未覆盖，到期日按 sessions.csv 场次数推算"
            if composite:
                result["composite_5m_sessions"] = composite  # touch/drawdown fields use approximate highs and lows
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            done.append(dict(id=rec["id"], origin=rec["origin"], horizon=key, covered=result["covered"],
                             stop_triggered=stop_hit, path=str(out.relative_to(ROOT))))
    print(json.dumps(dict(scored=done, pending=pending), ensure_ascii=False, indent=2))


def card(args):
    asset = watchlist()[args.id]
    notes = json.loads(Path(args.input).read_text(encoding="utf-8")) if args.input else {}
    bars, sessions, data = load_bars(asset)
    rec = compute(asset, bars, sessions)
    dims = {"market": dict(tier=rec["market_tier"], reason=f"波动率3年分位 {rec['vol_pct_3y']}，距252日高点 {rec['dd_252']}%，"
                                                       f"{'低于' if rec['close'] < rec['sma200'] else '高于'}200日线",
                           source=data.get("url"))}
    for dim in ("fundamental", "event", "sentiment"):
        item = notes.get(dim)
        if not item or item.get("tier") not in TIER_RANK:
            dims[dim] = dict(tier=None, reason="未完成核查", source=None)
        else:
            dims[dim] = dict(tier=item["tier"], reason=item.get("reason"), source=item.get("source"))
    tiers = [d["tier"] for d in dims.values() if d["tier"]]
    yellow = sum(1 for t in tiers if t == "yellow")
    overall = "red" if "red" in tiers or yellow >= 2 else ("yellow" if yellow else "green")
    path = CARDS / rec["origin"] / f"{args.id}.json"
    if path.exists():
        print(json.dumps(dict(status="exists", path=str(path.relative_to(ROOT))), ensure_ascii=False))
        return
    out = dict(version=CARD_VERSION, id=args.id, origin=rec["origin"], close=rec["close"], overall=overall, dimensions=dims,
               unchecked=[k for k, v in dims.items() if not v["tier"]],
               issued_at=datetime.now(SGT).isoformat(timespec="seconds"),
               rule="任一维度红或两个及以上黄 → 红；一个黄 → 黄；否则绿。未核查的维度不计入，须在报告中写明。")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(out, ensure_ascii=False, indent=2))


def stats(args):
    rows = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(SCORED.glob("*/*.json"))] if SCORED.exists() else []
    report = {}
    for key in (f"h{h}" for h in HORIZONS):
        for market in sorted({r["market"] for r in rows}) + ["ALL"]:
            items = [r for r in rows if r["horizon"] == key and market in (r["market"], "ALL")][-args.last:]
            if not items:
                continue
            n = len(items)
            cov = sum(r["covered"] for r in items) / n
            stops = [r for r in items if r["stop_triggered"]]
            entry = dict(n=n, coverage=round(cov, 3), nominal=NOMINAL, avg_width_pct=round(sum(r["width_pct"] for r in items) / n, 2),
                         miss_below=sum(1 for r in items if r["miss_side"] == "below"),
                         miss_above=sum(1 for r in items if r["miss_side"] == "above"),
                         stops_triggered=len(stops),
                         stops_effective=sum(1 for r in stops if r["close_at_expiry"] < r["stop"]),
                         support_touched=sum(r["support_touched"] for r in items),
                         support_held_after_touch=sum(1 for r in items if r["support_touched"] and r["support_held"]))
            h = int(key[1:])
            entry["effective_independent_n"] = max(1, round(n / h))
            if entry["effective_independent_n"] >= 20 and abs(cov - NOMINAL) > 0.10:
                # suggestion only: the z that would have matched 80% if misses scale like a normal tail
                entry["suggestion"] = (f"覆盖率 {cov:.0%} 偏离 80% 超过 10 个百分点，建议评估把 z 从 {Z80} 调整为"
                                       f" {'更大' if cov < NOMINAL else '更小'}的值，并另起 rng-v2 并行测试；是否修改由用户决定。")
            report[f"{market}-{key}"] = entry
    tiers = {}
    for r in rows:
        if r["horizon"] == "h21":
            t = tiers.setdefault(r["tier_at_issue"], [])
            t.append(r["max_drawdown_pct"])
    report["tier_check_h21"] = {k: dict(n=len(v), avg_max_drawdown_pct=round(sum(v) / len(v), 2)) for k, v in tiers.items()}
    report["note"] = ("每天都会发布新的区间，相邻发布高度重叠，effective_independent_n≈n/期限；"
                      "头 1–2 个月样本太少，结论只作参考。规则不会被自动修改。")
    print(json.dumps(report, ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["issue", "score", "card", "stats"])
    parser.add_argument("--ids")
    parser.add_argument("--markets", default="US,HK,SG,CN")
    parser.add_argument("--id")
    parser.add_argument("--input")
    parser.add_argument("--last", type=int, default=120)
    args = parser.parse_args()
    {"issue": issue, "score": score, "card": card, "stats": stats}[args.command](args)


if __name__ == "__main__":
    main()
