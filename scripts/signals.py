"""Technical signals (moving averages, RSI, 2xATR stop) with a walk-free, look-ahead-free backtest.

  python scripts/signals.py backtest [--id ID]          # full research report -> reports/backtests/
  python scripts/signals.py daily [--id ID]             # current signals + backtest, for the daily report

Inputs: history/<id>/risk_bars.csv (split-adjusted OHLC, no dividend adjustment) and total_return.csv
(dividend+split adjusted levels), same dates. Needs numpy. No vendor calls.

Rules (all fixed in advance, version sig-v1; no parameter was tuned on this data):
  * Indicators at close t use only bars up to t. SMA = simple mean; RSI14 and ATR14 use Wilder smoothing.
  * Strategy trades: signal at close t, fill at the open of t+1, cost per side by market (COST below).
  * 2xATR stop: stop = fill price - 2 x ATR14(t). Hit when a later low <= stop; filled at min(open, stop).
  * Holding returns include dividends: price move x (total-return ratio / price ratio) per held day.
  * Evaluation starts after the 200-session warm-up; buy-and-hold uses the same window and one entry cost.
  * Event study: forward 20-session total return after each signal, events de-clustered (skip 20 sessions
    after each counted event), compared with the unconditional 20-session up-rate in the same window.
"""
import argparse
import csv
import hashlib
import json
import math
from datetime import datetime
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from daily import ROOT, SGT, read_watchlist  # noqa: E402

VERSION = "sig-v1"
H = 20                 # forward horizon for the event study (matches the 20-session base rate)
WARMUP = 200           # sessions before the first evaluated day (SMA200)
RSI_N, ATR_N = 14, 14
RSI_HIGH, RSI_LOW = 70.0, 30.0
ATR_MULT = 2.0
RSI_MAX_HOLD = 20
COST = {"US": 0.0005, "HK": 0.0020, "SG": 0.0015, "CN": 0.0010}  # one side: fees + stamp duty + slippage
MIN_TRADES = 10        # fewer closed trades -> "样本不足"
MIN_EVENTS = 20        # fewer de-clustered events -> "样本不足"
MIN_YEARS = 3.0        # shorter evaluation window -> "样本不足"
TRADING_DAYS = 252

SHORT = {"ma5_20": "5/20均线", "ma50_200": "50/200均线", "above200": "200日线", "rsi_rebound": "RSI回升"}
STRATEGIES = {
    "ma5_20": "5/20 日均线：金叉买入、死叉卖出",
    "ma50_200": "50/200 日均线：金叉买入、死叉卖出",
    "above200": "价格在 200 日线上方持有，跌破卖出",
    "rsi_rebound": "RSI 从 30 下方回升买入，RSI>70 或持有 20 日卖出",
}
EVENTS = {
    "golden_5_20": ("5/20 金叉", "up"), "death_5_20": ("5/20 死叉", "down"),
    "golden_50_200": ("50/200 金叉", "up"), "death_50_200": ("50/200 死叉", "down"),
    "above_200": ("收盘在 200 日线上方", "up"), "below_200": ("收盘在 200 日线下方", "down"),
    "rsi_overbought": ("RSI>70 超买", "down"), "rsi_oversold": ("RSI<30 超卖", "up"),
    "rsi_rebound": ("RSI 回升穿过 30", "up"),
}


def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def load(key):
    import numpy as np
    folder = ROOT / "history" / key
    bars, tr = read_csv(folder / "risk_bars.csv"), read_csv(folder / "total_return.csv")
    if [r["date"] for r in bars] != [r["date"] for r in tr]:
        raise ValueError("risk_bars.csv and total_return.csv dates differ")
    data = {k: np.array([float(r[k]) for r in bars]) for k in ("open", "high", "low", "close")}
    data["tr"] = np.array([float(r["level"]) for r in tr])
    data["dates"] = [r["date"] for r in bars]
    arr = np.vstack([data[k] for k in ("open", "high", "low", "close", "tr")])
    if not np.all(np.isfinite(arr)) or np.any(arr <= 0) or np.any(data["low"] > data["close"] + 1e-9):
        raise ValueError("Non-positive, missing or inconsistent OHLC/total-return values")
    data["sha256"] = hashlib.sha256((folder / "risk_bars.csv").read_bytes()
                                    + (folder / "total_return.csv").read_bytes()).hexdigest()
    data["source"] = json.loads((folder / "source.json").read_text(encoding="utf-8-sig"))
    return data


# ---------- indicators (value at index t uses data[:t+1] only) ----------

def sma(x, n):
    import numpy as np
    out = np.full(len(x), np.nan)
    if len(x) >= n:
        c = np.cumsum(np.insert(x, 0, 0.0))
        out[n - 1:] = (c[n:] - c[:-n]) / n
    return out


def wilder(x, n):
    """Wilder smoothing; x[0] may be nan (no prior close). Seed = mean of first n valid values."""
    import numpy as np
    out = np.full(len(x), np.nan)
    if len(x) <= n:
        return out
    out[n] = np.mean(x[1:n + 1])
    for t in range(n + 1, len(x)):
        out[t] = (out[t - 1] * (n - 1) + x[t]) / n
    return out


def rsi(close, n=RSI_N):
    import numpy as np
    d = np.diff(close, prepend=np.nan)
    gain, loss = wilder(np.where(d > 0, d, 0.0), n), wilder(np.where(d < 0, -d, 0.0), n)
    with np.errstate(divide="ignore", invalid="ignore"):
        rs = gain / loss
        out = 100 - 100 / (1 + rs)
    out[(loss == 0) & (gain > 0)] = 100.0
    return out


def atr(high, low, close, n=ATR_N):
    import numpy as np
    prev = np.concatenate([[np.nan], close[:-1]])
    tr = np.nanmax(np.vstack([high - low, np.abs(high - prev), np.abs(low - prev)]), axis=0)
    tr[0] = np.nan
    return wilder(tr, n)


def indicators(d):
    import numpy as np
    c = d["close"]
    ind = {f"sma{n}": sma(c, n) for n in (5, 20, 50, 200)}
    ind["rsi"] = rsi(c)
    ind["atr"] = atr(d["high"], d["low"], c)
    prev = lambda x: np.concatenate([[np.nan], x[:-1]])  # noqa: E731
    above = lambda a, b: np.nan_to_num(a, nan=-np.inf) > np.nan_to_num(b, nan=np.inf)  # noqa: E731
    ind["up5_20"] = above(ind["sma5"], ind["sma20"])
    ind["up50_200"] = above(ind["sma50"], ind["sma200"])
    ind["above200"] = above(c, ind["sma200"])
    r, rp = ind["rsi"], prev(ind["rsi"])
    ind["rsi_cross_up30"] = (r > RSI_LOW) & (rp <= RSI_LOW)
    return ind


def crossed(state, t):
    return bool(state[t] and not state[t - 1])


# ---------- strategy simulation ----------

def simulate(d, ind, name, cost, stop):
    """Daily strategy return series over [WARMUP, n) and the list of closed trades (net returns)."""
    import numpy as np
    o, lo, c, tr = d["open"], d["low"], d["close"], d["tr"]
    n = len(c)
    div = np.ones(n)
    div[1:] = (tr[1:] / tr[:-1]) / (c[1:] / c[:-1])          # dividend factor on ex-date
    state = {"ma5_20": ind["up5_20"], "ma50_200": ind["up50_200"], "above200": ind["above200"]}.get(name)
    rets = np.zeros(n)
    trades = []
    pos, armed, pending, stop_px, trade_val, entry_t = False, True, None, None, 1.0, None
    for t in range(WARMUP, n):
        # 1) orders decided at close t-1 fill at the open of t
        if pending == "buy":
            pos, entry_t, trade_val = True, t, 1 - cost
            a = ind["atr"][t - 1]
            stop_px = o[t] - ATR_MULT * a if stop and math.isfinite(a) else None
            r = (1 - cost) * c[t] / o[t]
            pending = None
            # stop can also trigger on the entry day after the open
            if stop_px is not None and lo[t] <= stop_px:
                r = (1 - cost) * stop_px / o[t] * (1 - cost)
                pos, armed = False, False
                trade_val *= stop_px / o[t] * (1 - cost)
                trades.append(trade_val - 1)
                rets[t] = r - 1
                continue
            trade_val *= c[t] / o[t]
            rets[t] = r - 1
        elif pending == "sell" and pos:
            r = o[t] / c[t - 1] * div[t] * (1 - cost)
            trade_val *= r
            trades.append(trade_val - 1)
            pos, pending = False, None
            rets[t] = r - 1
        elif pos:
            if stop_px is not None and lo[t] <= stop_px:
                px = min(o[t], stop_px)
                r = px / c[t - 1] * div[t] * (1 - cost)
                trade_val *= r
                trades.append(trade_val - 1)
                pos, armed = False, False
                rets[t] = r - 1
            else:
                r = c[t] / c[t - 1] * div[t]
                trade_val *= r
                rets[t] = r - 1
        pending = None
        if t == n - 1:
            break
        # 2) signals at close t
        if name == "rsi_rebound":
            if not pos and ind["rsi_cross_up30"][t]:
                pending = "buy"
            elif pos and (ind["rsi"][t] > RSI_HIGH or t - entry_t + 1 >= RSI_MAX_HOLD):
                pending = "sell"
        else:
            if crossed(state, t):
                armed = True
            if not pos and state[t] and armed:
                pending, armed = "buy", False
            elif pos and not state[t]:
                pending = "sell"
                armed = True
    return rets[WARMUP:], trades, pos


def perf(daily):
    import numpy as np
    if len(daily) == 0:
        return dict(cagr=None, sharpe=None, mdd=None)
    eq = np.cumprod(1 + daily)
    years = len(daily) / TRADING_DAYS
    sd = daily.std(ddof=1) if len(daily) > 1 else 0.0
    peak = np.maximum.accumulate(np.concatenate([[1.0], eq]))[1:]
    return dict(cagr=float(eq[-1] ** (1 / years) - 1) if years > 0 else None,
                sharpe=float(daily.mean() / sd * math.sqrt(TRADING_DAYS)) if sd > 0 else None,
                mdd=float((eq / peak - 1).min()))


def buy_hold(d, cost):
    import numpy as np
    tr = d["tr"][WARMUP - 1:]
    daily = tr[1:] / tr[:-1] - 1
    daily[0] = (1 + daily[0]) * (1 - cost) - 1
    return daily


def trade_stats(trades):
    import numpy as np
    if not trades:
        return dict(trades=0, win_rate=None, payoff=None, avg_trade=None)
    t = np.array(trades)
    wins, losses = t[t > 0], t[t <= 0]
    payoff = float(wins.mean() / -losses.mean()) if len(wins) and len(losses) and losses.mean() < 0 else None
    return dict(trades=len(t), win_rate=float(len(wins) / len(t)), payoff=payoff, avg_trade=float(t.mean()))


def verdict(s, b, halves, trades, years):
    if years < MIN_YEARS or trades < MIN_TRADES:
        return "样本不足"
    if s["sharpe"] is None or b["sharpe"] is None:
        return "样本不足"
    if s["sharpe"] > b["sharpe"] and all(hs is not None and hb is not None and hs > hb for hs, hb in halves):
        return "跑赢（夏普全期及前后两半均高于买入持有）"
    return "未跑赢买入持有"


def backtest_strategies(d, ind, cost):
    bh = buy_hold(d, cost)
    years = len(bh) / TRADING_DAYS
    half = len(bh) // 2
    bperf = perf(bh)
    bhalves = [perf(bh[:half])["sharpe"], perf(bh[half:])["sharpe"]]
    out = {"buy_hold": dict(**bperf, years=years)}
    for name in STRATEGIES:
        for stop in (False, True):
            daily, trades, open_pos = simulate(d, ind, name, cost, stop)
            p = perf(daily)
            halves = list(zip([perf(daily[:half])["sharpe"], perf(daily[half:])["sharpe"]], bhalves))
            stats = trade_stats(trades)
            exposure = float((daily != 0).mean())
            key = name + ("+atr" if stop else "")
            out[key] = dict(**p, **stats, exposure=exposure, open_position=bool(open_pos),
                            sharpe_halves=[h[0] for h in halves],
                            verdict=verdict(p, bperf, halves, stats["trades"], years))
    out["buy_hold"]["sharpe_halves"] = bhalves
    return out


# ---------- event study vs base rate ----------

def event_study(d, ind):
    import numpy as np
    tr, n = d["tr"], len(d["tr"])
    idx = np.arange(WARMUP, n - H)
    if len(idx) == 0:
        return {"base_rate": None, "base_n": 0}
    fwd = tr[idx + H] / tr[idx] - 1
    base = float((fwd > 0).mean())
    masks = {
        "golden_5_20": lambda t: crossed(ind["up5_20"], t),
        "death_5_20": lambda t: crossed(~ind["up5_20"], t),
        "golden_50_200": lambda t: crossed(ind["up50_200"], t),
        "death_50_200": lambda t: crossed(~ind["up50_200"], t),
        "above_200": lambda t: bool(ind["above200"][t]),
        "below_200": lambda t: bool(not ind["above200"][t]),
        "rsi_overbought": lambda t: bool(ind["rsi"][t] > RSI_HIGH),
        "rsi_oversold": lambda t: bool(ind["rsi"][t] < RSI_LOW),
        "rsi_rebound": lambda t: bool(ind["rsi_cross_up30"][t]),
    }
    out = {"base_rate": base, "base_n": int(len(idx)), "base_mean": float(fwd.mean())}
    for key, test in masks.items():
        picks, nxt = [], -1
        for j, t in enumerate(idx):
            if t >= nxt and test(t):
                picks.append(j)
                nxt = t + H
        r = fwd[picks]
        k = len(r)
        up = float((r > 0).mean()) if k else None
        z = (up - base) / math.sqrt(base * (1 - base) / k) if k and 0 < base < 1 else None
        expect = EVENTS[key][1]
        if k < MIN_EVENTS or z is None:
            label = "样本不足"
        elif (expect == "up" and z >= 2) or (expect == "down" and z <= -2):
            label = "有效（与基准差异超过 2 个标准误）"
        elif (expect == "up" and z <= -2) or (expect == "down" and z >= 2):
            label = "反向（与预期方向相反，差异显著）"
        else:
            label = "与基准无显著差异"
        out[key] = dict(events=k, up_rate=up, mean_return=float(r.mean()) if k else None, z=z, verdict=label)
    return out


# ---------- current state ----------

def last_cross(state, t):
    for k in range(t, WARMUP if t >= WARMUP else 1, -1):
        if state[k] != state[k - 1]:
            return k
    return None


def current(d, ind):
    t = len(d["close"]) - 1
    c = float(d["close"][t])
    g = lambda k: (None if not math.isfinite(ind[k][t]) else float(ind[k][t]))  # noqa: E731
    out = dict(date=d["dates"][t], close=c, sma5=g("sma5"), sma20=g("sma20"), sma50=g("sma50"),
               sma200=g("sma200"), rsi14=g("rsi"), atr14=g("atr"))
    for key, st in (("ma5_20", ind["up5_20"]), ("ma50_200", ind["up50_200"]), ("above200", ind["above200"])):
        k = last_cross(st, t) if t > 0 else None
        out[key] = dict(state=bool(st[t]), last_change=d["dates"][k] if k else None,
                        sessions_since=(t - k) if k else None)
    if out["sma200"]:
        out["vs_sma200"] = c / out["sma200"] - 1
    r = out["rsi14"]
    out["rsi_state"] = (None if r is None else "超买" if r > RSI_HIGH else "超卖" if r < RSI_LOW
                        else "刚从超卖回升" if bool(ind["rsi_cross_up30"][t]) else "中性")
    if out["atr14"]:
        out["atr_stop"] = c - ATR_MULT * out["atr14"]
        out["atr_stop_pct"] = -ATR_MULT * out["atr14"] / c
    return out


def run(key, asset):
    d = load(key)
    n = len(d["close"])
    result = dict(id=key, symbol=asset["symbol"], currency=asset["currency"], model=VERSION,
                  sessions=n, first_date=d["dates"][0], last_date=d["dates"][-1],
                  cost_per_side=COST[asset["market"]], history_sha256=d["sha256"],
                  basis="signals: split-adjusted risk_bars; returns: total_return.csv")
    if n < WARMUP + 2 * H:
        result.update(status="insufficient_history",
                      reason=f"仅 {n} 个交易日，少于 {WARMUP + 2 * H}（200 日预热 + 40 日评估）")
        if n > 1:
            ind = indicators(d)
            result["current"] = current(d, ind)
        return result
    ind = indicators(d)
    result.update(status="ok", eval_start=d["dates"][WARMUP], current=current(d, ind),
                  strategies=backtest_strategies(d, ind, COST[asset["market"]]),
                  events=event_study(d, ind))
    return result


# ---------- rendering ----------

def pct(x, digits=1):
    return "—" if x is None else f"{x * 100:+.{digits}f}%"


def num(x, digits=2):
    return "—" if x is None else f"{x:.{digits}f}"


def short_verdict(v):
    return {"跑赢（夏普全期及前后两半均高于买入持有）": "跑赢", "未跑赢买入持有": "未跑赢",
            "有效（与基准差异超过 2 个标准误）": "有效", "与基准无显著差异": "无显著差异",
            "反向（与预期方向相反，差异显著）": "反向"}.get(v, v)


def describe_current(res):
    cur = res.get("current")
    if not cur:
        return "无数据"
    parts = []
    if cur["sma20"] is not None:
        m = cur["ma5_20"]
        parts.append(f"5/20 {'多头' if m['state'] else '空头'}排列"
                     + (f"（{m['last_change']} {'金叉' if m['state'] else '死叉'}，{m['sessions_since']} 日前）"
                        if m["last_change"] else ""))
    if cur["sma200"] is not None:
        m = cur["ma50_200"]
        parts.append(f"50/200 {'金叉后' if m['state'] else '死叉后'}"
                     + (f"（{m['last_change']}）" if m["last_change"] else "（窗口内未变化）"))
        parts.append(f"价格在 200 日线{'上' if cur['above200']['state'] else '下'}方 {pct(cur['vs_sma200'])}")
    else:
        parts.append("200 日线不足")
    if cur["rsi14"] is not None:
        parts.append(f"RSI14 {cur['rsi14']:.0f}（{cur['rsi_state']}）")
    if cur.get("atr_stop") is not None:
        parts.append(f"2×ATR 止损参考 {num(cur['atr_stop'], 3)}（{pct(cur['atr_stop_pct'])}）")
    return "；".join(parts)


def active_signal_keys(cur):
    """Event keys whose condition holds at the latest close."""
    keys = []
    if cur.get("ma5_20", {}).get("sessions_since") == 0:
        keys.append("golden_5_20" if cur["ma5_20"]["state"] else "death_5_20")
    if cur.get("ma50_200", {}).get("sessions_since") == 0:
        keys.append("golden_50_200" if cur["ma50_200"]["state"] else "death_50_200")
    if cur.get("sma200") is not None:
        keys.append("above_200" if cur["above200"]["state"] else "below_200")
    if cur.get("rsi_state") == "超买":
        keys.append("rsi_overbought")
    elif cur.get("rsi_state") == "超卖":
        keys.append("rsi_oversold")
    elif cur.get("rsi_state") == "刚从超卖回升":
        keys.append("rsi_rebound")
    return keys


def daily_markdown(results, day):
    rows = [f"## 技术信号（{VERSION}，描述性，不是买卖建议）", "",
            "- 指标用 history/ 本地计算，截至各标的最新历史日；不调用行情接口。",
            "- “历史表现”是同一信号在该标的过去出现后的 20 日总收益上涨比例，对比同期全部交易日的 20 日上涨基准率；"
            "“策略回测”对比同期买入持有（含交易成本）。未跑赢或无显著差异的信号只作描述，不据此操作。", "",
            "| 标的 | 截至 | 当前信号 | 当前信号的历史表现（上涨率 vs 基准，样本） | 策略回测结论 |",
            "|---|---|---|---|---|"]
    for res in results:
        if res.get("status") == "error":
            rows.append(f"| {res['id']} | — | 未计算：{res['reason']} | — | — |")
            continue
        cur = res.get("current") or {}
        desc = describe_current(res)
        if res["status"] != "ok":
            rows.append(f"| {res['id']} | {res['last_date']} | {desc} | 样本不足：{res['reason']} | 样本不足 |")
            continue
        ev = res["events"]
        hist = []
        for k in active_signal_keys(cur):
            e = ev[k]
            hist.append(f"{EVENTS[k][0]}：{pct(e['up_rate'], 0) if e['up_rate'] is not None else '—'}"
                        .replace("+", "") + f" vs {ev['base_rate'] * 100:.0f}%，n={e['events']}，"
                        f"{short_verdict(e['verdict'])}")
        st = res["strategies"]
        verdicts = []
        for name in STRATEGIES:
            a, b = st[name], st[name + "+atr"]
            verdicts.append(f"{SHORT[name]} {short_verdict(a['verdict'])}/{short_verdict(b['verdict'])}")
        stale = "" if res.get("quote_archived", True) else "（该日行情未归档，信号仅供参考）"
        if res.get("quote_note"):
            stale += f"（{res['quote_note']}）"
        rows.append(f"| {res['id']} | {res['last_date']}{stale} | {desc} | {'；'.join(hist) or '—'} | "
                    f"{'；'.join(verdicts)} |")
    rows += ["", "策略回测结论格式：策略名 不带止损/带 2×ATR 止损。完整回测见 "
             f"reports/backtests/{VERSION}-{day}.md（如当日已生成）。", ""]
    return "\n".join(rows)


def backtest_markdown(results, day):
    L = [f"# 技术信号回测 · {VERSION} · {day}（新加坡日期）", "",
         "## 口径", "",
         "- 数据：history/<id>/risk_bars.csv（拆股调整、未含分红的 OHLC，用于计算指标和止损）与 total_return.csv"
         "（含分红再投资，用于计算收益）。来源 Yahoo Finance，未独立核实，缺日规则见各标的 source.json。",
         "- 无前视：收盘 t 的指标只用 t 及以前的数据；信号在 t 收盘产生，t+1 开盘成交。",
         "- 止损：成交价 − 2×ATR14（ATR 取信号日），之后日内最低价触及即按 min(开盘, 止损价) 卖出。",
         f"- 成本（单边，含佣金、印花税和滑点的粗略假设）：美股 {COST['US']:.2%}，港股 {COST['HK']:.2%}，"
         f"新加坡 {COST['SG']:.2%}，A 股 {COST['CN']:.2%}。空仓日收益记 0，不计现金利息。",
         f"- 评估期从第 {WARMUP + 1} 个交易日开始（200 日线预热），买入持有用同一评估期。",
         "- 策略“跑赢”的标准：夏普比率在全期、前半段和后半段都高于买入持有；且平仓交易 ≥ "
         f"{MIN_TRADES} 笔、评估期 ≥ {MIN_YEARS:.0f} 年，否则记“样本不足”。",
         f"- 信号历史表现：信号出现后 20 个交易日的总收益，事件之间至少间隔 {H} 日以减少重叠；与同期所有交易日的"
         f" 20 日上涨率（基准率）比较，差异超过 2 个标准误记“有效”，事件少于 {MIN_EVENTS} 个记“样本不足”。",
         "- 参数全部事先固定（5/20、50/200、RSI14 的 30/70、ATR14×2、RSI 最长持有 20 日），没有在这批数据上调参。"
         "即便如此，9 个标的 × 多个信号同时检验，偶然出现个别“跑赢”或“有效”是可能的。", ""]
    names = {**STRATEGIES, "buy_hold": "买入持有"}
    for res in results:
        L += [f"## {res['id']}", ""]
        if res.get("status") == "error":
            L += [f"未计算：{res['reason']}", ""]
            continue
        L.append(f"- 历史 {res['first_date']} 至 {res['last_date']}，{res['sessions']} 个交易日；"
                 f"单边成本 {res['cost_per_side']:.2%}；数据 SHA256 `{res['history_sha256'][:12]}`。")
        if res["status"] != "ok":
            L += [f"- 样本不足：{res['reason']}。", f"- 当前：{describe_current(res)}", ""]
            continue
        bh = res["strategies"]["buy_hold"]
        L += [f"- 评估期 {res['eval_start']} 起，约 {bh['years']:.1f} 年。", f"- 当前：{describe_current(res)}", "",
              "| 策略 | 年化 | 夏普 | 最大回撤 | 交易数 | 胜率 | 盈亏比 | 持仓时间占比 | 前/后半夏普 | 结论 |",
              "|---|---:|---:|---:|---:|---:|---:|---:|---|---|"]
        for key, s in res["strategies"].items():
            base = key.replace("+atr", "")
            label = names[base] + (" + 2×ATR 止损" if key.endswith("+atr") else "")
            hv = s.get("sharpe_halves", [None, None])
            L.append(f"| {label} | {pct(s['cagr'])} | {num(s['sharpe'])} | {pct(s['mdd'])} | "
                     f"{s.get('trades', '—')} | {pct(s.get('win_rate'), 0).replace('+', '') if s.get('win_rate') is not None else '—'} | "
                     f"{num(s.get('payoff'))} | {pct(s.get('exposure'), 0).replace('+', '') if s.get('exposure') is not None else '100%'} | "
                     f"{num(hv[0])} / {num(hv[1])} | {s.get('verdict', '基准')} |")
        ev = res["events"]
        L += ["", f"20 日上涨基准率 {ev['base_rate']:.1%}（{ev['base_n']} 个起点，平均 20 日总收益 {pct(ev['base_mean'])}）。", "",
              "| 信号 | 预期 | 事件数 | 20 日上涨率 | 平均 20 日收益 | z | 结论 |", "|---|---|---:|---:|---:|---:|---|"]
        for key, (label, expect) in EVENTS.items():
            e = ev[key]
            L.append(f"| {label} | {'偏多' if expect == 'up' else '偏空'} | {e['events']} | "
                     f"{'—' if e['up_rate'] is None else format(e['up_rate'], '.0%')} | {pct(e['mean_return'])} | "
                     f"{num(e['z'])} | {e['verdict']} |")
        L.append("")
    return "\n".join(L)


def summary_markdown(results):
    """Cross-instrument tally of verdicts."""
    from collections import Counter
    strat, ev = {}, {}
    for res in results:
        if res.get("status") != "ok":
            continue
        for k, s in res["strategies"].items():
            if k != "buy_hold":
                strat.setdefault(k, Counter())[short_verdict(s["verdict"])] += 1
        for k in EVENTS:
            ev.setdefault(k, Counter())[short_verdict(res["events"][k]["verdict"])] += 1
    L = ["## 汇总（按标的计数）", "", "| 策略 | 跑赢 | 未跑赢 | 样本不足 |", "|---|---:|---:|---:|"]
    for k, c in strat.items():
        base = k.replace("+atr", "")
        L.append(f"| {STRATEGIES[base]}{' + 2×ATR 止损' if k.endswith('+atr') else ''} | {c['跑赢']} | "
                 f"{c['未跑赢']} | {c['样本不足']} |")
    L += ["", "| 信号 | 有效 | 无显著差异 | 反向 | 样本不足 |", "|---|---:|---:|---:|---:|"]
    for k, c in ev.items():
        L.append(f"| {EVENTS[k][0]} | {c['有效']} | {c['无显著差异']} | {c['反向']} | {c['样本不足']} |")
    return "\n".join(L + [""])


def save_once(path, value):
    if path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def collect(ids):
    watch = read_watchlist()
    keys = ids or [k for k, a in watch.items() if a["asset_type"] in {"stock", "etf"}
                   and (ROOT / "history" / k / "risk_bars.csv").exists()]
    out = []
    for key in keys:
        try:
            out.append(run(key, watch[key]))
        except (ValueError, KeyError, OSError, ImportError) as exc:
            out.append(dict(id=key, status="error", reason=str(exc)))
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("mode", choices=["backtest", "daily"])
    parser.add_argument("--id", action="append")
    parser.add_argument("--no-save", action="store_true", help="print only; write nothing")
    args = parser.parse_args()
    now = datetime.now(SGT)
    day = now.date().isoformat()
    results = collect(args.id)
    if args.mode == "backtest":
        text = backtest_markdown(results, day) + "\n" + summary_markdown(results)
        if not args.no_save:
            path = ROOT / "reports" / "backtests" / f"{VERSION}-{day}.md"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            print(f"Wrote {path.relative_to(ROOT)}", file=sys.stderr)
        print(text)
        return
    for res in results:
        if res.get("status") == "error":
            continue
        archived = ROOT / "state" / res["id"] / f"{res['last_date']}.json"
        res["quote_archived"] = archived.exists()
        if archived.exists():
            q = json.loads(archived.read_text(encoding="utf-8"))
            if not math.isclose(float(q["close"]), res["current"]["close"], rel_tol=1e-4):
                res["quote_note"] = f"归档收盘 {q['close']} 与历史收盘 {res['current']['close']} 不一致"
        if not args.no_save:
            res["issued_at"] = now.isoformat()
            save_once(ROOT / "state" / "signals" / res["id"] / VERSION / f"{res['last_date']}.json", res)
    print(daily_markdown(results, day))


if __name__ == "__main__":
    try:
        main()
    except ImportError as exc:
        raise SystemExit(f"Signals unavailable: {exc}")
