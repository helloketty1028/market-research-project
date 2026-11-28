"""Describe historical 20-session intraperiod price risk. Python standard library."""
import argparse
import csv
from datetime import date
import json
import math
from pathlib import Path
from statistics import median, quantiles

HORIZON = 20
MIN_WINDOWS = 30


def read_csv(path):
    with Path(path).open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def summarize(bars, sessions, as_of, reference):
    dates = [date.fromisoformat(row["date"]) for row in bars]
    calendar = [date.fromisoformat(row["date"]) for row in sessions]
    if not dates or dates[-1] != as_of or calendar != sorted(set(calendar)):
        raise ValueError("Check as-of date and trading calendar ordering")
    if dates != [d for d in calendar if dates[0] <= d <= as_of]:
        raise ValueError("Missing, unordered or duplicated market sessions")
    closes = [float(row["close"]) for row in bars]
    lows = [float(row["low"]) for row in bars]
    for close, low in zip(closes, lows):
        if not (math.isfinite(close) and math.isfinite(low) and 0 < low <= close):
            raise ValueError("Invalid close/low, or inconsistent adjustments")
    if not math.isfinite(reference) or not math.isclose(reference, closes[-1], rel_tol=1e-6):
        raise ValueError("Last close differs from archived quote")
    if len(lows) < HORIZON:
        raise ValueError("Fewer than 20 sessions")
    n = (len(lows) - 1) // HORIZON
    output = dict(as_of=as_of.isoformat(), horizon=HORIZON, sessions=len(dates),
                  observed_20_session_low=min(lows[-HORIZON:]), completed_windows=n)
    if n < MIN_WINDOWS:
        output["status"] = "insufficient_history_for_frequencies"
        return output
    # Work back from the latest completed endpoint; each window excludes entry day.
    moves = []
    for end in range(len(lows) - 1, HORIZON - 1, -HORIZON):
        start = end - HORIZON
        low = min(lows[start + 1:end + 1])
        moves.append(min(0.0, low / closes[start] - 1))
    midpoint = median(moves)
    tail = quantiles(moves, n=10, method="inclusive")[0]
    output.update(status="historical_reference", median_low_move=midpoint,
                  lower_decile_move=tail, median_reference_price=reference * (1 + midpoint),
                  lower_decile_reference_price=reference * (1 + tail),
                  hit_minus_5=sum(x <= -0.05 + 1e-12 for x in moves) / n,
                  hit_minus_10=sum(x <= -0.10 + 1e-12 for x in moves) / n)
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bars", required=True)
    parser.add_argument("--sessions", required=True)
    parser.add_argument("--as-of", type=date.fromisoformat, required=True)
    parser.add_argument("--price", type=float, required=True)
    args = parser.parse_args()
    try:
        result = summarize(read_csv(args.bars), read_csv(args.sessions), args.as_of, args.price)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(1, f"Risk unavailable: {exc}\n")
    print(json.dumps(result, indent=2, allow_nan=False))
