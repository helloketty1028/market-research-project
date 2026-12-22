"""US macro / sentiment indicators, five-scenario classification (scn-v1), sealing and forward scoring.

  python scripts/macro.py fetch   [--out state/macro/<SGT date>-<AM|PM>.json]   # pull indicators, print snapshot JSON
  python scripts/macro.py classify --snapshot FILE                                # scenario + criteria, prints JSON
  python scripts/macro.py seal --snapshot FILE --session YYYY-MM-DD               # PM: pre-open call for US session
  python scripts/macro.py score --snapshot FILE                                   # AM: score every due horizon
  python scripts/macro.py stats [--last 60]                                       # weekly / monthly summary

Standard library only. Sources (tried in this order, every failure is kept in the snapshot):
  Yahoo Finance chart API: ^GSPC ^VIX ^VIX3M HYG JNK IWM SPY RSP DX-Y.NYB ^TNX KRE + 11 SPDR sector ETFs
  FRED fredgraph.csv: BAMLH0A0HYM2 (HY OAS), DGS10, VIXCLS (cross-check / fallback)
  CNN Fear & Greed JSON (production.dataviz.cnn.io); often blocks scripts -> "Data unavailable"
A value that could not be fetched is null with its error. Nothing is estimated or filled in.
Rules and thresholds are fixed per version (setup/macro.md). Changing them means a new version (scn-v2).
"""
import argparse
import csv
import html
import io
import json
import math
import re
import statistics
import sys
import time
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import marketdata  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SGT = timezone(timedelta(hours=8))
VERSION = "scn-v1"
BROWSER_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                            "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
              "Accept": "application/json,text/csv,text/html;q=0.9,*/*;q=0.8"}
# FRED leaves requests with a browser-like User-Agent hanging (checked 2026-12-22); identify as a plain script.
FRED_UA = {"User-Agent": f"Python-urllib/{sys.version_info[0]}.{sys.version_info[1]}", "Accept": "text/csv"}
FUTURES = {"ES": "ES=F", "NQ": "NQ=F"}  # reference only, never read by criteria()
YAHOO = {"SPX": "^GSPC", "VIX": "^VIX", "VIX3M": "^VIX3M", "HYG": "HYG", "JNK": "JNK", "IWM": "IWM",
         "SPY": "SPY", "RSP": "RSP", "DXY": "DX-Y.NYB", "TNX": "^TNX", "KRE": "KRE"}
SECTORS = {"XLK": "科技", "XLF": "金融", "XLV": "医疗", "XLY": "可选消费", "XLC": "通信", "XLI": "工业",
           "XLP": "必需消费", "XLE": "能源", "XLU": "公用事业", "XLB": "材料", "XLRE": "地产"}
FRED = {"HY_OAS": "BAMLH0A0HYM2", "DGS10": "DGS10", "VIXCLS": "VIXCLS"}
CNN_URL = "https://production.dataviz.cnn.io/index/fearandgreed/graphdata/{start}"
# Third-party pages that republish CNN's score with a timestamp (user approved 2026-12-22). Public pages only, no APIs.
# name: (url, regex for the score, regex for the timestamp, timestamp format, timestamp zone)
FNG_PAGES = {
    "fgscore": ("https://fgscore.com/en/markets/sp500", r"CNN Provider index (\d{1,3}) (?:Extreme|Fear|Neutral|Greed)",
                r"Market timestamp ?: (\w{3} \d{1,2}, \d{4}, \d{1,2}:\d{2} [AP]M) E[SD]T", "%b %d, %Y, %I:%M %p", "America/New_York"),
    "finhacker": ("https://www.finhacker.cz/en/fear-and-greed-index-historical-data-and-chart/",
                  r"current value of the Fear & Greed Index as of [\w ,]+ is (\d{1,3}) \(",
                  r"Data updated: (\w{3} \d{1,2}, \d{4}, \d{1,2}:\d{2} [AP]M) ET", "%b %d, %Y, %I:%M %p", "America/New_York"),
    "worldmonitor": ("https://www.worldmonitor.app/tools/fear-and-greed-index/", r"CNN's Fear & Greed Index reads (\d{1,3})\b",
                     r"As of (\w{3} \d{1,2}, \d{4}, \d{1,2}:\d{2} [AP]M) UTC", "%b %d, %Y, %I:%M %p", "UTC")}
FNG_MAX_GAP = 5  # points; a wider disagreement between sources is reported as unavailable
US_SESSIONS = ROOT / "history" / "US-QQQ" / "sessions.csv"
CALLS = ROOT / "state" / "scenario-calls"
SCORES = ROOT / "state" / "scenario-scores"
HORIZONS = (1, 5, 20)

NAMES = {1: ("Normal Pullback", "正常回调，可以正常定投"),
         2: ("Panic Pullback", "恐慌回调，可以分批加仓"),
         3: ("Extreme Panic", "极端恐慌，强烈关注抄底机会"),
         4: ("Systemic Risk", "系统性风险信号（风萧萧），先防守"),
         5: ("Excessive Greed", "过度贪婪，考虑减仓")}
ACTIONS = {1: "继续常规定投，不追加杠杆。",
           2: "分批加仓：VIX>25 先投 30%，VIX 接近 30 再投 30%，VIX 回落且市场广度改善后投剩余 40%。",
           3: "逆向分批买入核心资产和现金流强的公司，不一次性满仓。",
           4: "先防守：保留现金、降杠杆、减高 beta 仓位，等信用市场企稳再考虑加仓。",
           5: "降低进攻性：减持涨幅过大的仓位，转向核心资产，保留现金，可考虑备兑看涨期权。"}
PRIORITY = (4, 3, 2, 5, 1)  # systemic risk is checked first; it overrides a "buy the dip" reading


# ---------------------------------------------------------------- fetch

def _get(url, headers=None, timeout=30):
    request = urllib.request.Request(url, headers=headers or BROWSER_UA)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8", "replace")


def fetch_yahoo(symbol, days=420):
    bars, meta = marketdata.yahoo_bars(symbol, start=date.today() - timedelta(days=days))
    if not bars:
        raise RuntimeError("no completed bars")
    return [dict(date=b["date"], close=float(b["close"]), low=float(b["low"]), high=float(b["high"])) for b in bars], meta["url"]


def fetch_fred(series, days=120):
    start = (date.today() - timedelta(days=days)).isoformat()
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series}&cosd={start}"
    try:
        text = _get(url, FRED_UA, timeout=15)
    except OSError:  # URLError and timeouts: one retry
        time.sleep(2)
        text = _get(url, FRED_UA, timeout=15)
    rows = list(csv.DictReader(io.StringIO(text)))
    if not rows or series not in rows[0]:
        raise RuntimeError(f"FRED did not return CSV ({text[:60].strip()!r})")
    values = [dict(date=r.get("observation_date") or r.get("DATE"), value=float(r[series]))
              for r in rows if r.get(series) not in (None, "", ".")]
    if not values:
        raise RuntimeError("FRED returned no observations")
    return values, f"https://fred.stlouisfed.org/series/{series}"


def fetch_cnn():
    start = (date.today() - timedelta(days=14)).isoformat()
    payload = json.loads(_get(CNN_URL.format(start=start)))
    fg = payload["fear_and_greed"]
    return dict(score=round(float(fg["score"]), 1), rating=fg["rating"], as_of=fg["timestamp"][:10],
                previous_close=_r(fg.get("previous_close")), previous_1_week=_r(fg.get("previous_1_week")),
                previous_1_month=_r(fg.get("previous_1_month")),
                url="https://edition.cnn.com/markets/fear-and-greed")


def page_text(raw):
    raw = re.sub(r"(?is)<(script|style)\b.*?</\1>|<!--.*?-->", " ", raw)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", raw)))


def parse_fng_page(raw, page):
    _, score_re, time_re, fmt, zone = page
    text = page_text(raw)
    score, stamp = re.search(score_re, text), re.search(time_re, text)
    if not score or not stamp:
        raise RuntimeError("page layout changed: score or timestamp not found")
    value = int(score[1])
    if value > 100:
        raise RuntimeError(f"score {value} out of range")
    return value, datetime.strptime(stamp[1], fmt).replace(tzinfo=ZoneInfo(zone)).astimezone(ZoneInfo("America/New_York"))


def fng_rating(score):
    return ("extreme fear" if score < 25 else "fear" if score < 45 else "neutral" if score <= 55
            else "greed" if score <= 75 else "extreme greed")


def fetch_fng_third_party(us_session, now=None):
    """Median of at least two agreeing third-party copies of CNN's score. Raises when they cannot confirm each other."""
    if not us_session:
        raise RuntimeError("no S&P session date to check freshness against")
    now = now or datetime.now(timezone.utc)
    # A reading must be from the last hour of the snapshot's US session or later, so a stale page is never used.
    earliest = datetime.fromisoformat(us_session + "T15:00").replace(tzinfo=ZoneInfo("America/New_York"))
    good, problems = [], []
    for name, page in FNG_PAGES.items():
        try:
            value, stamp = parse_fng_page(_get(page[0], {"User-Agent": "market-research-script/1.0"}, timeout=15), page)
            if not earliest <= stamp <= now + timedelta(minutes=10):
                raise RuntimeError(f"timestamp {stamp.isoformat()} outside the accepted window")
            good.append(dict(source=name, score=value, as_of=stamp.isoformat(), url=page[0]))
        except Exception as exc:
            problems.append(f"{name}: {str(exc)[:120]}")
    if len(good) < 2:
        raise RuntimeError(f"third-party: {len(good)} usable source(s), need 2 ({'; '.join(problems)})")
    scores = [r["score"] for r in good]
    if max(scores) - min(scores) > FNG_MAX_GAP:
        raise RuntimeError(f"third-party sources disagree: {', '.join(r['source'] + ' ' + str(r['score']) for r in good)}")
    score = round(float(statistics.median(scores)), 1)
    return dict(score=score, rating=fng_rating(score), as_of=max(r["as_of"] for r in good)[:10],
                source="third_party", note="第三方转载的 CNN 指数，非 CNN 原页；取至少两个来源的中位数",
                readings=good, problems=problems, spread=max(scores) - min(scores),
                # criteria() cuts at 15, 25, 45 and 75: flag when the sources fall on different sides of one
                threshold_sensitive=len({(s <= 15, s < 25, s <= 45, s > 75) for s in scores}) > 1,
                url=good[0]["url"])


def _r(value, digits=1):
    return None if value is None else round(float(value), digits)


def pct(a, b):
    return None if a is None or b is None or b == 0 else round((a / b - 1) * 100, 2)


def series_stats(bars):
    closes = [b["close"] for b in bars]
    last = closes[-1]

    def back(n):
        return closes[-1 - n] if len(closes) > n else None

    def sma(n):
        return sum(closes[-n:]) / n if len(closes) >= n else None
    high252 = max(b["high"] for b in bars[-252:])
    high60 = max(b["high"] for b in bars[-60:])
    return dict(as_of=bars[-1]["date"], close=round(last, 4), chg_1d=pct(last, back(1)), chg_5d=pct(last, back(5)),
                chg_20d=pct(last, back(20)), chg_3m=pct(last, back(63)), chg_1y=pct(last, back(252)),
                dd_52w=pct(last, high252), dd_60d=pct(last, high60),
                sma50=_r(sma(50), 4), sma200=_r(sma(200), 4),
                above_sma50=None if sma(50) is None else last > sma(50),
                above_sma200=None if sma(200) is None else last > sma(200),
                max_close_5d=round(max(closes[-5:]), 4), max_close_10d=round(max(closes[-10:]), 4),
                min_close_10d=round(min(closes[-10:]), 4))


def relative(a, b, n):
    """Relative performance a vs b over n sessions on common dates, in percentage points of ratio change."""
    common = sorted(set(x["date"] for x in a) & set(x["date"] for x in b))
    if len(common) <= n:
        return None
    ca = {x["date"]: x["close"] for x in a}
    cb = {x["date"]: x["close"] for x in b}
    end, start = common[-1], common[-1 - n]
    return round(((ca[end] / ca[start]) / (cb[end] / cb[start]) - 1) * 100, 2)


def fetch(args):
    started = datetime.now(SGT)
    snap = dict(version=VERSION, fetched_at=started.isoformat(timespec="seconds"), indicators={}, errors={}, sources={})
    raw = {}
    for key, symbol in list(YAHOO.items()) + [(k, k) for k in SECTORS]:
        try:
            raw[key], url = fetch_yahoo(symbol)
            snap["sources"][key] = url
        except Exception as exc:  # each failure kept, others continue
            snap["errors"][key] = f"Yahoo {symbol}: {str(exc)[:200]}"
        time.sleep(0.4)
    ind = snap["indicators"]
    for key in ("SPX", "VIX", "VIX3M", "HYG", "JNK", "IWM", "SPY", "RSP", "DXY", "TNX", "KRE"):
        if key in raw:
            ind[key] = series_stats(raw[key])
    if "TNX" in ind:  # Yahoo ^TNX is quoted in percent; express changes in basis points
        closes = [b["close"] for b in raw["TNX"]]
        ind["TNX"]["chg_5d_bp"] = round((closes[-1] - closes[-6]) * 100, 1) if len(closes) > 5 else None
        ind["TNX"]["chg_20d_bp"] = round((closes[-1] - closes[-21]) * 100, 1) if len(closes) > 20 else None
    if "VIX" in ind and "VIX3M" in ind and ind["VIX"]["as_of"] == ind["VIX3M"]["as_of"]:
        ind["VIX"]["term_ratio"] = round(ind["VIX"]["close"] / ind["VIX3M"]["close"], 3)
    if "RSP" in raw and "SPY" in raw:
        ind["RSP_vs_SPY"] = dict(rel_20d=relative(raw["RSP"], raw["SPY"], 20), rel_60d=relative(raw["RSP"], raw["SPY"], 60),
                                 as_of=raw["RSP"][-1]["date"])
    if "IWM" in raw and "SPY" in raw:
        ind["IWM_vs_SPY"] = dict(rel_20d=relative(raw["IWM"], raw["SPY"], 20), as_of=raw["IWM"][-1]["date"])
    sectors = {}
    for key, name in SECTORS.items():
        if key in raw:
            s = series_stats(raw[key])
            sectors[key] = dict(name=name, as_of=s["as_of"], chg_1d=s["chg_1d"], chg_5d=s["chg_5d"], chg_20d=s["chg_20d"],
                                above_sma50=s["above_sma50"])
    if sectors:
        known = [v["above_sma50"] for v in sectors.values() if v["above_sma50"] is not None]
        ind["sectors"] = sectors
        ind["breadth"] = dict(sectors_above_sma50=sum(known), sectors_known=len(known),
                              note="11 只 SPDR 板块 ETF 中收盘高于自身 50 日均线的数量（广度代理，不是个股广度）")
    for key, series in FRED.items():
        try:
            values, url = fetch_fred(series)
            snap["sources"][key] = url
            last = values[-1]
            item = dict(as_of=last["date"], value=last["value"])
            if key in ("HY_OAS", "DGS10"):
                for n in (5, 20):
                    item[f"chg_{n}d_bp"] = round((last["value"] - values[-1 - n]["value"]) * 100, 1) if len(values) > n else None
            ind[key] = item
        except Exception as exc:
            snap["errors"][key] = f"FRED {series}: {str(exc)[:200]}"
    try:
        ind["FNG"] = fetch_cnn()
        snap["sources"]["FNG"] = ind["FNG"]["url"]
    except Exception as exc:
        cnn_error = str(exc)[:200]
        try:
            ind["FNG"] = dict(fetch_fng_third_party(ind.get("SPX", {}).get("as_of")), cnn_error=cnn_error)
            snap["sources"]["FNG"] = "; ".join(r["url"] for r in ind["FNG"]["readings"])
        except Exception as exc2:
            snap["errors"]["FNG"] = (f"CNN Fear & Greed: {cnn_error}; {str(exc2)[:400]}"
                                     "（Data unavailable，可由任务用网页核对后手工补入 manual.FNG 并注明链接）")
    snap["reference"] = dict(note="期货为盘前参考，不参与 scn-v1 场景判断", futures={})
    for key, symbol in FUTURES.items():
        try:
            snap["reference"]["futures"][key] = marketdata.yahoo_last(symbol)
        except Exception as exc:
            snap["errors"][f"{key}_futures"] = f"Yahoo {symbol}: {str(exc)[:200]}"
    # Cross-checks: the scripted value wins only when its date is not older than the fallback's.
    if "VIX" not in ind and "VIXCLS" in ind:
        ind["VIX_fallback"] = dict(source="FRED VIXCLS", **ind["VIXCLS"])
    snap["us_session"] = ind.get("SPX", {}).get("as_of")
    stale = {k: v.get("as_of") for k, v in ind.items()
             if isinstance(v, dict) and v.get("as_of") and snap["us_session"] and v["as_of"] < snap["us_session"]}
    snap["lagging"] = stale  # FRED series usually lag one US session; listed rather than hidden
    text = json.dumps(snap, ensure_ascii=False, indent=2)
    if args.out:
        out = ROOT / args.out
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text + "\n", encoding="utf-8")
    print(text)
    return snap


# ---------------------------------------------------------------- classify

def g(snap, *path):
    value = snap.get("manual", {})
    for p in path:  # manual overrides (e.g. FNG typed from the CNN page with a link) are kept separate
        value = value.get(p) if isinstance(value, dict) else None
    if value is not None:
        return value
    value = snap.get("indicators", {})
    for p in path:
        value = value.get(p) if isinstance(value, dict) else None
    return value


def test(value, fn):
    return None if value is None else bool(fn(value))


def criteria(snap):
    vix = g(snap, "VIX", "close")
    vix_max5 = g(snap, "VIX", "max_close_5d")
    vix_max10 = g(snap, "VIX", "max_close_10d")
    fng = g(snap, "FNG", "score")
    dd = g(snap, "SPX", "dd_52w")
    oas5, oas20 = g(snap, "HY_OAS", "chg_5d_bp"), g(snap, "HY_OAS", "chg_20d_bp")
    hyg20, jnk20 = g(snap, "HYG", "chg_20d"), g(snap, "JNK", "chg_20d")
    kre20 = g(snap, "KRE", "chg_20d")
    dxy20 = g(snap, "DXY", "chg_20d")
    tnx5 = g(snap, "TNX", "chg_5d_bp")
    rsp20 = g(snap, "RSP_vs_SPY", "rel_20d")
    breadth = g(snap, "breadth", "sectors_above_sma50")
    worst_credit = min([x for x in (hyg20, jnk20) if x is not None], default=None)
    spread_fast = None if oas5 is None and oas20 is None else bool((oas5 or 0) >= 50 or (oas20 or 0) >= 100)
    credit_crash = test(worst_credit, lambda x: x <= -4)
    return {
        4: [("VIX 高位不回落（VIX≥25 且 ≥近5日最高的95%）", None if vix is None or vix_max5 is None else vix >= 25 and vix >= 0.95 * vix_max5),
            ("高收益利差快速走阔（5日≥50bp 或 20日≥100bp）", spread_fast),
            ("HYG/JNK 大跌（任一 20 日 ≤−4%）", credit_crash),
            ("银行股暴跌（KRE 20 日 ≤−15%）", test(kre20, lambda x: x <= -15)),
            ("美元飙升（DXY 20 日 ≥+3%）", test(dxy20, lambda x: x >= 3)),
            ("美债流动性异常（10Y 5 日变动 ≥40bp）", test(tnx5, lambda x: abs(x) >= 40))],
        3: [("VIX >35", test(vix, lambda x: x > 35)),
            ("恐慌贪婪指数 0–15", test(fng, lambda x: x <= 15)),
            ("情绪极度悲观（VIX/VIX3M >1 期限倒挂）", test(g(snap, "VIX", "term_ratio"), lambda x: x > 1)),
            ("信用市场未冻结（HYG/JNK 20 日 >−4% 且利差未快速走阔）", None if credit_crash is None or spread_fast is None else not credit_crash and not spread_fast),
            ("银行体系正常（KRE 20 日 >−15%）", test(kre20, lambda x: x > -15))],
        2: [("VIX >25 且接近 30（25–35）", test(vix, lambda x: 25 < x <= 35)),
            ("恐慌贪婪指数 <25", test(fng, lambda x: x < 25)),
            ("标普 500 回调 7%–10%（允许 6%–15%）", test(dd, lambda x: -15 <= x <= -6)),
            ("HYG/JNK 没有大跌（20 日 >−4%）", None if credit_crash is None else not credit_crash),
            ("美元未失控（DXY 20 日 <+3%）", test(dxy20, lambda x: x < 3))],
        5: [("VIX 持续 <15（近 10 日最高 <16 且当前 <15）", None if vix is None or vix_max10 is None else vix < 15 and vix_max10 < 16),
            ("恐慌贪婪指数 >75", test(fng, lambda x: x > 75)),
            ("指数接近新高（距 52 周高点 ≤2%）", test(dd, lambda x: x >= -2)),
            ("广度走弱（RSP 相对 SPY 20 日 ≤−1% 或 ≤6 个板块在 50 日线上）",
             None if rsp20 is None and breadth is None else bool((rsp20 is not None and rsp20 <= -1) or (breadth is not None and breadth <= 6))),
            ("估值偏高（脚本无数据，由任务写入 manual.valuation_stretched 并附来源）", (snap.get("manual") or {}).get("valuation_stretched"))],
        1: [("VIX 18–25", test(vix, lambda x: 18 <= x <= 25)),
            ("恐慌贪婪指数 25–45", test(fng, lambda x: 25 <= x <= 45)),
            ("标普 500 回调 3%–5%（允许 2%–7%）", test(dd, lambda x: -7 <= x <= -2)),
            ("信用市场稳定（利差 20 日 <50bp 且 HYG/JNK 20 日 >−2%）",
             None if oas20 is None or worst_credit is None else oas20 < 50 and worst_credit > -2)],
    }


def triggered(sid, items):
    flags = [v for _, v in items]
    met = sum(1 for v in flags if v)
    if sid == 4:  # 风萧萧: a credit signal plus at least 3 of 6
        return (flags[1] or flags[2]) and met >= 3
    if sid == 3:
        return bool(flags[0]) and flags[1] is not False and bool(flags[3]) and met >= 3
    if sid == 2:
        return bool(flags[0]) and flags[1] is not False and met >= 4
    if sid == 5:
        return bool(flags[0]) and flags[1] is not False and met >= 3
    return met >= 3


def classify(snap):
    table = criteria(snap)
    rows = []
    for sid in PRIORITY:
        items = table[sid]
        known = [v for _, v in items if v is not None]
        rows.append(dict(scenario=sid, met=sum(1 for v in known if v), known=len(known), total=len(items),
                         triggered=bool(triggered(sid, items)),
                         criteria=[dict(name=n, met=v) for n, v in items]))
    hit = next((r for r in rows if r["triggered"]), None)
    if hit:
        match = "triggered"
    else:  # exactly one scenario is required: take the highest share of criteria met, priority breaks ties
        # unknown criteria count as not met, so a scenario cannot win on missing data
        hit = max(rows, key=lambda r: (r["met"] / r["total"], -PRIORITY.index(r["scenario"])))
        match = "best_fit"
    sid = hit["scenario"]
    missing = sorted({c["name"] for r in rows for c in r["criteria"] if c["met"] is None})
    return dict(version=VERSION, scenario=sid, name_en=NAMES[sid][0], name_zh=NAMES[sid][1], match=match,
                action=ACTIONS[sid], data_as_of=snap.get("us_session"), all=rows, missing_criteria=missing,
                systemic_risk_flags=[c["name"] for c in rows[0]["criteria"] if c["met"]])


# ---------------------------------------------------------------- seal / score

def us_sessions():
    with US_SESSIONS.open(encoding="utf-8-sig", newline="") as f:
        return [r["date"] for r in csv.DictReader(f)]


def seal(args):
    snap = json.loads(Path(args.snapshot).read_text(encoding="utf-8"))
    path = CALLS / args.session / f"{VERSION}.json"
    if path.exists():
        print(json.dumps(dict(status="exists", path=str(path.relative_to(ROOT)),
                              note="首次封存不可覆盖；保留原记录"), ensure_ascii=False))
        return
    sessions = us_sessions()
    if args.session not in sessions:
        raise SystemExit(f"{args.session} 不是 XNYS 交易日（history/US-QQQ/sessions.csv）")
    origin = sessions[sessions.index(args.session) - 1]
    if snap.get("us_session") != origin:
        raise SystemExit(f"快照数据日 {snap.get('us_session')} 不是 {args.session} 的前一交易日 {origin}；不封存")
    call = classify(snap)
    record = dict(call, session=args.session, origin_session=origin, issued_at=datetime.now(SGT).isoformat(timespec="seconds"),
                  market_open=f"{args.session} 09:30 America/New_York", spx_origin_close=g(snap, "SPX", "close"),
                  vix_origin=g(snap, "VIX", "close"), snapshot=snap)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(dict(status="sealed", path=str(path.relative_to(ROOT)), scenario=call["scenario"],
                          name=call["name_zh"], match=call["match"]), ensure_ascii=False))


def action_hit(sid, fwd_return, max_dd):
    """Preset checks of whether the scenario's action would have helped over 20 sessions (fixed in scn-v1)."""
    if fwd_return is None or max_dd is None:
        return None
    return {1: max_dd > -7,          # 定投：后续没有再跌超 7%
            2: fwd_return > 0,       # 分批加仓：20 日后高于封存时
            3: fwd_return > 0,       # 抄底：20 日后高于封存时
            4: max_dd <= -5,         # 防守：后续确实出现 ≥5% 回撤
            5: fwd_return < 1}[sid]  # 减仓：20 日后涨幅不到 1%


def score(args):
    if not CALLS.exists():
        print(json.dumps(dict(status="no calls"), ensure_ascii=False))
        return
    spx, _ = fetch_yahoo("^GSPC", days=200)
    vix, _ = fetch_yahoo("^VIX", days=200)
    by_day = {b["date"]: b for b in spx}
    vix_day = {b["date"]: b["close"] for b in vix}
    sessions = us_sessions()
    after = json.loads(Path(args.snapshot).read_text(encoding="utf-8")) if args.snapshot else None
    done = []
    for path in sorted(CALLS.glob(f"*/{VERSION}.json")):
        call = json.loads(path.read_text(encoding="utf-8"))
        origin = call["origin_session"]
        start = sessions.index(origin)
        for h in HORIZONS:
            out = SCORES / call["session"] / f"{VERSION}-h{h}.json"
            if out.exists() or start + h >= len(sessions):
                continue
            window = sessions[start + 1:start + h + 1]
            if not all(d in by_day for d in window):
                continue  # 待补评：行情未齐
            end = by_day[window[-1]]
            base = call["spx_origin_close"]
            fwd = pct(end["close"], base)
            max_dd = min(0.0, pct(min(by_day[d]["low"] for d in window), base))
            result = dict(version=VERSION, session=call["session"], horizon_sessions=h, expiry=window[-1],
                          scenario=call["scenario"], match=call["match"], spx_origin=base, spx_close=end["close"],
                          fwd_return=fwd, max_drawdown=max_dd,
                          vix_max=max((vix_day[d] for d in window if d in vix_day), default=None),
                          scored_at=datetime.now(SGT).isoformat(timespec="seconds"),
                          source="https://finance.yahoo.com/quote/%5EGSPC/history/")
            if h == 1:  # 场景延续：用该场次收盘后的快照重算
                if after and after.get("us_session") == window[-1]:
                    now = classify(after)
                    result.update(scenario_after=now["scenario"], persisted=now["scenario"] == call["scenario"],
                                  match_after=now["match"])
                else:
                    result["persisted"] = None
                    result["note"] = "缺少该场次收盘后的快照（--snapshot），未判断场景延续"
            if h == 20:
                result["action_hit"] = action_hit(call["scenario"], fwd, max_dd)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            done.append(str(out.relative_to(ROOT)))
    print(json.dumps(dict(status="ok", scored=done), ensure_ascii=False, indent=2))


def stats(args):
    rows = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(SCORES.glob("*/*.json"))] if SCORES.exists() else []
    out = {}
    for h in HORIZONS:
        items = [r for r in rows if r["horizon_sessions"] == h][-args.last:]
        by = {}
        for r in items:
            b = by.setdefault(r["scenario"], dict(n=0, fwd=[], dd=[], hits=[]))
            b["n"] += 1
            b["fwd"].append(r["fwd_return"])
            b["dd"].append(r["max_drawdown"])
            if r.get("action_hit") is not None:
                b["hits"].append(r["action_hit"])
            if r.get("persisted") is not None:
                b.setdefault("persist", []).append(r["persisted"])
        out[f"h{h}"] = {NAMES[s][1]: dict(n=b["n"], avg_fwd_return=_r(sum(b["fwd"]) / b["n"], 2),
                                          avg_max_drawdown=_r(sum(b["dd"]) / b["n"], 2),
                                          action_hits=f"{sum(b['hits'])}/{len(b['hits'])}" if b["hits"] else None,
                                          persisted=f"{sum(b['persist'])}/{len(b['persist'])}" if b.get("persist") else None)
                        for s, b in sorted(by.items())}
    out["note"] = ("相邻交易日的场景判断高度重叠，20 日样本的有效独立数约为 n/20；样本少于 3 个月时只作参考。"
                   "阈值是否调整由用户决定，系统不自动改规则。")
    print(json.dumps(out, ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["fetch", "classify", "seal", "score", "stats"])
    parser.add_argument("--out")
    parser.add_argument("--snapshot")
    parser.add_argument("--session")
    parser.add_argument("--last", type=int, default=60)
    args = parser.parse_args()
    if args.command == "fetch":
        fetch(args)
    elif args.command == "classify":
        print(json.dumps(classify(json.loads(Path(args.snapshot).read_text(encoding="utf-8"))), ensure_ascii=False, indent=2))
    elif args.command == "seal":
        seal(args)
    elif args.command == "score":
        score(args)
    else:
        stats(args)


if __name__ == "__main__":
    main()
