"""20-session research pilot. Inputs: verified total-return levels and market sessions."""
import argparse
import csv
import hashlib
import json
import math
from datetime import date, datetime
from pathlib import Path
import statistics

from daily import ROOT, SGT, read_watchlist

H = 20
VERSION = "lr20-v1"
FALLBACK_VERSION = "base20-py-v1"  # simplified: historical base rate only, used when numpy/scikit-learn are missing


def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def inputs(folder, day):
    rows = read_csv(folder / "total_return.csv")
    dates = [date.fromisoformat(row["date"]) for row in rows]
    levels = [float(row["level"]) for row in rows]
    calendar = [date.fromisoformat(row["date"]) for row in read_csv(folder / "sessions.csv")]
    if calendar != sorted(set(calendar)) or not calendar or calendar[-1] < day:
        raise ValueError("Need unique, ordered market sessions covering the run date and beyond")
    expected = [d for d in calendar if dates and dates[0] <= d < day]
    if not dates or dates != expected or not all(math.isfinite(x) and x > 0 for x in levels):
        raise ValueError("History needs positive total-return levels for all completed sessions, in date order")
    meta = json.loads((folder / "source.json").read_text(encoding="utf-8-sig"))
    if meta["basis"] != "total_return" or not meta["source"] or not meta["calendar_source"]:
        raise ValueError("Set verified history and calendar sources and basis=total_return")
    return dates, levels, meta


def model_available():
    try:
        import numpy  # noqa: F401
        import sklearn  # noqa: F401
    except ImportError:
        return False
    return True


def forecast_simple(levels):
    """Pure-Python fallback: same walk-forward folds, but only the historical base rate is published."""
    n = len(levels)
    labels = [int(levels[t + H] > levels[t]) for t in range(H, n - H)]  # origin t uses labels[:t-2H+1]

    def base_at(origin):
        y = labels[:origin - 2 * H + 1]
        if not y:
            raise ValueError("No matured training labels")
        return sum(y) / len(y)

    folds = list(range(2*H + 251, n - H, H))
    if len(folds) < 30:
        raise ValueError(f"Insufficient walk-forward test windows: {len(folds)}/30")
    errors = [(base_at(o) - int(levels[o + H] > levels[o])) ** 2 for o in folds]
    benchmark = statistics.mean(errors)
    return dict(model_probability=None, baseline=base_at(n - 1), test_windows=len(folds),
                brier=None, baseline_brier=benchmark,
                note="简化模型：缺 numpy/scikit-learn，只发布历史基准率，不是逻辑回归预测")


def forecast(levels):
    import numpy as np
    levels = np.array(levels)
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler

    r = np.diff(np.log(levels))
    origins = np.arange(H, len(levels))
    features = np.array([[r[t-H:t].sum(), r[t-H:t].std()] for t in origins])
    labels = (levels[origins[:-H] + H] > levels[origins[:-H]]).astype(int)

    def fit_at(origin):
        # Each training outcome is fully known at this forecast origin.
        count = origin - 2 * H + 1
        y = labels[:count]
        if len(np.unique(y)) < 2:
            raise ValueError("Training window contains only one class")
        model = make_pipeline(StandardScaler(), LogisticRegression(C=1.0, max_iter=500))
        model.fit(features[:count], y)
        p = model.predict_proba(features[[origin - H]])[0, 1]
        return float(p), float(y.mean())

    folds = list(range(2*H + 251, len(levels) - H, H))
    if len(folds) < 30:
        raise ValueError(f"Insufficient walk-forward test windows: {len(folds)}/30")
    errors, benchmark_errors = [], []
    for origin in folds:
        p, base = fit_at(origin)
        actual = int(levels[origin + H] > levels[origin])
        errors.append((p - actual) ** 2)
        benchmark_errors.append((base - actual) ** 2)
    p, base = fit_at(len(levels) - 1)
    score, benchmark = statistics.mean(errors), statistics.mean(benchmark_errors)
    return dict(model_probability=p if score < benchmark else None, baseline=base,
                test_windows=len(folds), brier=score, baseline_brier=benchmark)


def save_new(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--id", required=True)
    args = parser.parse_args()
    asset = read_watchlist()[args.id]
    if asset["asset_type"] not in {"stock", "etf"}:
        raise ValueError("This 20-exchange-session pilot supports stocks/ETFs only")
    folder = ROOT / "history" / args.id
    now = datetime.now(SGT)
    dates, levels, meta = inputs(folder, now.date())
    latest = dates[-1].isoformat()
    if not (ROOT / "state" / args.id / f"{latest}.json").exists():
        raise ValueError("Archive the corresponding session quote before issuing a forecast")
    indexes = {d.isoformat(): i for i, d in enumerate(dates)}
    version = VERSION if model_available() else FALLBACK_VERSION
    ledger = ROOT / "state" / "forecasts" / args.id / version
    for path in sorted(ledger.glob("*.json")):
        old = json.loads(path.read_text(encoding="utf-8"))
        if old["date"] not in indexes:
            raise ValueError("Backfill must retain the original forecast date for settlement")
        t = indexes[old["date"]]
        outcome = ledger / "outcomes" / path.name
        if t + H < len(levels) and not outcome.exists():
            realized = float(levels[t + H] / levels[t] - 1)
            save_new(outcome, dict(origin=old["date"], end=dates[t+H].isoformat(),
                                   total_return=realized, up=int(realized > 0),
                                   evaluated_at=now.isoformat(), model=version))
    path = ledger / f"{latest}.json"
    if not path.exists():
        result = forecast(levels) if version == VERSION else forecast_simple(levels)
        result.update(date=latest, issued_at=now.isoformat(), symbol=asset["symbol"],
                      id=args.id, currency=asset["currency"], horizon=H, model=version,
                      basis=meta["basis"], source=meta["source"], calendar_source=meta["calendar_source"],
                      history_sha256=hashlib.sha256((folder/"total_return.csv").read_bytes()).hexdigest())
        save_new(path, result)
    print(path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, OSError, ImportError) as exc:
        raise SystemExit(f"Forecast unavailable: {exc}")
