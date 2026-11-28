"""Validate one daily batch and archive it. Standard library, Python 3.10+."""
import argparse
import csv
import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
SGT = timezone(timedelta(hours=8))


def read_watchlist():
    with (ROOT / "config/watchlist.csv").open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    seen = set()
    enabled = {}
    for row in rows:
        key = row["id"]
        if not key or not all(c.isascii() and (c.isalnum() or c == "-") for c in key) or key in seen:
            raise ValueError(f"Invalid or duplicate watchlist ID: {key}")
        seen.add(key)
        if row["enabled"] not in {"yes", "no"}:
            raise ValueError(f"enabled must be yes/no: {key}")
        if row["enabled"] == "yes":
            enabled[key] = row
    if not enabled:
        raise ValueError("No enabled instruments")
    return enabled


def validate(rows, watch, day):
    if not isinstance(rows, list):
        raise ValueError("Expected a JSON array")
    results = {}
    for row in rows:
        key = row["id"]
        if key not in watch or key in results:
            raise ValueError(f"Unknown or duplicate result: {key}")
        instrument = watch[key]
        if row.get("status") == "unavailable":
            reason = str(row.get("reason", "")).strip()
            if not reason:
                raise ValueError(f"Missing failure reason: {key}")
            results[key] = {"status": "unavailable", "reason": reason}
            continue
        if row.get("status") != "ok" or row["source"] != instrument["source"]:
            raise ValueError(f"Unexpected status/source: {key}")
        if row["symbol"] != instrument["symbol"] or row["currency"] != instrument["currency"]:
            raise ValueError(f"Symbol/currency mismatch: {key}")
        session = date.fromisoformat(row["date"])
        if session >= day:
            raise ValueError(f"Expected a completed session preceding the SGT batch date: {key}")
        price = Decimal(str(row["close"]))
        if not price.is_finite() or price <= 0:
            raise ValueError(f"Invalid close: {key}")
        results[key] = dict(status="ok", date=session.isoformat(), close=format(price, "f"),
                            currency=row["currency"], symbol=row["symbol"], source=row["source"])
    if results.keys() != watch.keys():
        raise ValueError(f"Missing enabled results: {sorted(watch.keys() - results.keys())}")
    return results


def archive(results, day):
    rows = [f"# 盘后研究日报 · {day}（新加坡日期）", "",
            "| 标的 | 最近返回的交易日 | 原始收盘价 | 数据来源或状态 |",
            "|---|---|---:|---|"]
    writes = []
    successes = 0
    for key, row in sorted(results.items()):
        if row["status"] == "unavailable":
            reason = " ".join(row["reason"].split()).replace("|", "／")
            rows.append(f"| {key} | — | — | 未取得 · {reason} |")
            continue
        successes += 1
        session = row["date"]
        path = ROOT / "state" / key / f"{session}.json"
        record = {k: v for k, v in row.items() if k != "status"}
        if path.exists():
            previous = json.loads(path.read_text(encoding="utf-8"))
            if Decimal(previous["close"]) != Decimal(record["close"]) or any(
                    previous[k] != record[k] for k in record if k != "close"):
                raise ValueError(f"Conflicting existing record; review source correction: {path.name}, {key}")
        else:
            writes.append((path, json.dumps(record, ensure_ascii=False, indent=2) + "\n"))
        rows.append(f"| {key} | {session} | {row['close']} {row['currency']} | {row['source']} |")
    rows += ["", "本表为原始行情。若已启用模型，20 日总收益概率及样本外评估另列；尚未生成模型结果的标的不显示概率。", ""]
    report = ROOT / "reports" / f"{day}.md"
    writes.append((report, "\n".join(rows)))
    for path, content in writes:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(content, encoding="utf-8")
        tmp.replace(path)
    print(f"{report.relative_to(ROOT)} | {successes}/{len(results)} instruments returned data")
    return 0 if successes == len(results) else 2


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", type=Path, help="JSON batch created from the connector response")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    watch = read_watchlist()
    if args.check:
        print("Configuration OK. Enabled:", ", ".join(watch))
        return 0
    if not args.input:
        parser.error("Supply --check or --input PATH")
    day = datetime.now(SGT).date()
    rows = json.loads(args.input.read_text(encoding="utf-8-sig"))
    return archive(validate(rows, watch, day), day)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, KeyError, TypeError, OSError, InvalidOperation) as exc:
        sys.exit(f"Invalid input or archive error: {exc}")
