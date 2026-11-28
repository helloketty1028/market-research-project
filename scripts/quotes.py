"""Fetch closes for scripted sources into inbox/batch.json, using the fallback chain. Standard library only.

  python scripts/quotes.py            # fill/refresh rows for Yahoo Finance instruments
  python scripts/quotes.py --retry    # only refetch rows that are stale or unavailable

Rows for connector-only sources (Alpha Vantage) are left as written by the run; write them to
inbox/batch.json before or after this script. Bars used for each quote go to inbox/bars/<id>.json,
and scripts/daily.py appends them to history/ after archiving. For instruments with history_symbol
(e.g. QQQ) the script also stores Yahoo bars for history only; their quote still comes from the connector.
"""
import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from daily import ROOT, SGT, read_watchlist  # noqa: E402
import marketdata  # noqa: E402

INBOX = ROOT / "inbox"


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path, default=INBOX / "batch.json")
    parser.add_argument("--retry", action="store_true", help="refetch only stale/unavailable rows")
    args = parser.parse_args()
    day = datetime.now(SGT).date()
    watch = read_watchlist()
    rows = {}
    if args.out.exists():
        rows = {r["id"]: r for r in json.loads(args.out.read_text(encoding="utf-8-sig"))}
    (INBOX / "bars").mkdir(parents=True, exist_ok=True)
    for key, asset in watch.items():
        asset = dict(asset, id=key)
        scripted = asset["source"] in marketdata.FETCHERS
        if not scripted and not asset.get("history_symbol"):
            continue
        if args.retry and rows.get(key, {}).get("status") == "ok":
            continue
        row, fetched = marketdata.fetch_quote(asset, day, history_symbol=not scripted)
        if fetched:
            (INBOX / "bars" / f"{key}.json").write_text(json.dumps(fetched, ensure_ascii=False) + "\n", encoding="utf-8")
        if scripted:
            rows[key] = row
            print(f"{key}: {row['status']} {row.get('date', '')} {row.get('close', '')} "
                  f"{row.get('source', '')} {row.get('reason', '')}".rstrip())
        else:
            print(f"{key}: history bars only via {fetched['source'] if fetched else 'none'}")
        time.sleep(1.0)
    ordered = [rows[k] for k in watch if k in rows]
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(ordered, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    missing = [k for k in watch if k not in rows]
    if missing:
        print("Still to add from connectors:", ", ".join(missing))
    return 0 if all(r.get("status") == "ok" for r in ordered) and not missing else 2


if __name__ == "__main__":
    sys.exit(main())
