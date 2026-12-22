"""Offline tests: python -m unittest discover -s tests"""
import json
import sys
import tempfile
import types
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import history  # noqa: E402
import macro  # noqa: E402
import marketdata  # noqa: E402
import ranges  # noqa: E402


class Fred(unittest.TestCase):
    CSV = "observation_date,X\n2026-12-17,3.71\n2026-12-18,3.65\n"

    def test_not_browser_agent_and_one_retry(self):
        with mock.patch.object(macro, "_get", side_effect=[TimeoutError("slow"), self.CSV]) as get, \
                mock.patch.object(macro.time, "sleep"):
            values, _ = macro.fetch_fred("X")
        self.assertEqual(values[-1], dict(date="2026-12-18", value=3.65))
        self.assertEqual(get.call_count, 2)
        self.assertNotIn("Mozilla", get.call_args.args[1]["User-Agent"])

    def test_second_failure_is_reported(self):
        with mock.patch.object(macro, "_get", side_effect=TimeoutError("slow")), mock.patch.object(macro.time, "sleep"):
            self.assertRaises(TimeoutError, macro.fetch_fred, "X")


class Futures(unittest.TestCase):
    def test_not_used_by_scenario(self):
        snap = json.loads((macro.ROOT / "state/macro/2026-12-22-PM.json").read_text(encoding="utf-8"))
        before = macro.classify(snap)
        snap["reference"] = dict(futures=dict(NQ=dict(price=1, chg_pct=-50)))
        self.assertEqual(before, macro.classify(snap))


class FearGreed(unittest.TestCase):
    NOW = datetime(2026, 12, 22, 10, 6, tzinfo=timezone.utc)

    def run_pages(self, *rows, session="2026-12-21"):
        pages = {f"s{i}": (f"u{i}", r"score (\d+)", r"at (.+? [AP]M) ET", "%b %d, %Y, %I:%M %p", "America/New_York") for i in range(len(rows))}
        raw = {f"u{i}": f"<p>score <b>{s}</b></p><!-- score 99 --><p>at {t} ET</p>" for i, (s, t) in enumerate(rows)}
        with mock.patch.object(macro, "FNG_PAGES", pages), mock.patch.object(macro, "_get", lambda u, *a, **k: raw[u]):
            return macro.fetch_fng_third_party(session, now=self.NOW)

    def test_median_and_label(self):
        got = self.run_pages((40, "Dec 21, 2026, 04:00 PM"), (42, "Dec 22, 2026, 04:59 AM"), (41, "Dec 21, 2026, 07:00 PM"))
        self.assertEqual((got["score"], got["rating"], got["source"], got["threshold_sensitive"]), (41, "fear", "third_party", False))

    def test_threshold_flag(self):
        self.assertTrue(self.run_pages((44, "Dec 21, 2026, 04:00 PM"), (46, "Dec 21, 2026, 04:00 PM"))["threshold_sensitive"])

    def test_rejects(self):
        ok = (40, "Dec 21, 2026, 04:00 PM")
        for bad in ((50, ok[1]), (40, "Dec 21, 2026, 09:51 AM"), (40, "Dec 23, 2026, 09:51 AM"), (140, ok[1]), ("x", ok[1])):
            with self.assertRaises(RuntimeError):
                self.run_pages(ok, bad)

    def test_real_layouts(self):
        text = {"fgscore": "<h1>US stocks · CNN</h1> <i>Provider index</i> 44 <b>Fear</b> Market timestamp<!-- --> : Dec 22, 2026, 09:51 AM EST",
                "finhacker": "Data updated: Dec 22, 2026, 9:53 AM&nbsp;ET The current value of the Fear & Greed Index as of December 22, 2026 is <b>45</b> (neutral)",
                "worldmonitor": "As of Dec 22, 2026, 12:02 PM UTC, CNN&#39;s Fear &amp; Greed Index reads 42 (Neutral)"}
        got = {k: macro.parse_fng_page(v, macro.FNG_PAGES[k]) for k, v in text.items()}
        self.assertEqual({k: v[0] for k, v in got.items()}, dict(fgscore=44, finhacker=45, worldmonitor=42))
        self.assertEqual(got["worldmonitor"][1].hour, 7)


class Intraday(unittest.TestCase):
    def test_compose(self):
        day = date.today() - timedelta(days=3)
        t0 = int(datetime(day.year, day.month, day.day, 1, 30, tzinfo=timezone.utc).timestamp())
        chart = dict(meta=dict(gmtoffset=28800, currency="HKD"), timestamp=[t0, t0 + 300, t0 + 600],
                     indicators=dict(quote=[dict(open=[10, None, 11], high=[10.5, None, 12], low=[9.5, None, 10.8], close=[10.2, None, 11.5])]))
        with mock.patch.object(marketdata, "_yahoo_chart", return_value=chart):
            got = marketdata.yahoo_intraday_days("X", [day.isoformat(), date.today().isoformat()])
        rec = got[day.isoformat()]
        self.assertEqual([rec[k] for k in ("open", "high", "low", "close", "bars_5m")], ["10", "12", "9.5", "11.5", 2])
        self.assertTrue(rec["approximate"])
        self.assertEqual(len(got), 1)  # today is never composed


class RangeScore(unittest.TestCase):
    SESSIONS = [f"2026-12-{d:02d}" for d in range(1, 11)]

    def run_score(self, expiry, composite=(), sessions=None):
        bars = [dict(date=d, open=10.0, high=10.2, low=9.8, close=10.0, **({"composite": True} if d in composite else {}))
                for d in self.SESSIONS]
        rec = dict(version=ranges.VERSION, id="T", market="SG", origin="2026-12-01", close=10.0, stop=9.0, market_tier="green",
                   support=dict(s20=9.5), bands=dict(h5=dict(sessions=5, expiry=expiry, low=9.0, high=11.0, width_pct=20)))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "ranges/2026-12-01/T.json"
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(rec), encoding="utf-8")
            sealed = path.read_bytes()
            with mock.patch.multiple(ranges, ROOT=root, ISSUED=root / "ranges", SCORED=root / "scores",
                                     selected=lambda a: [dict(id="T")],
                                     load_bars=lambda a: (bars, sessions or self.SESSIONS, {})), mock.patch("builtins.print") as out:
                ranges.score(types.SimpleNamespace())
            self.assertEqual(sealed, path.read_bytes())
            score = root / "scores/2026-12-01/T-h5.json"
            return json.loads(out.call_args.args[0]), json.loads(score.read_text(encoding="utf-8")) if score.exists() else None

    def test_missing_expiry_is_derived(self):
        _, got = self.run_score(None)
        self.assertEqual(got["expiry"], "2026-12-06")
        self.assertIn("expiry_note", got)

    def test_calendar_too_short_is_pending(self):
        out, got = self.run_score(None, sessions=self.SESSIONS[:4])
        self.assertIsNone(got)
        self.assertEqual(len(out["pending"]), 1)

    def test_composite_expiry_is_pending(self):
        out, got = self.run_score("2026-12-06", composite=("2026-12-06",))
        self.assertIsNone(got)
        self.assertEqual(len(out["pending"]), 1)

    def test_composite_inside_window_is_labelled(self):
        _, got = self.run_score("2026-12-06", composite=("2026-12-03",))
        self.assertEqual(got["composite_5m_sessions"], ["2026-12-03"])


class Calendar(unittest.TestCase):
    def test_supplement(self):
        days, note = history.supplement("SG", date(2026, 12, 31), date(2028, 1, 31))
        days = [d.isoformat() for d in days]
        self.assertEqual((days[0], days[-1]), ("2027-01-04", "2027-12-31"))  # 2028 is not guessed
        self.assertNotIn("2027-02-08", days)
        self.assertIn("provisional", note)

    def test_china(self):
        days = [d.isoformat() for d in history.supplement("CN", date(2026, 12, 31), date(2027, 3, 1))[0]]
        self.assertIn("2027-02-04", days)
        self.assertIn("2027-02-15", days)
        self.assertFalse([d for d in days if "2027-02-05" <= d <= "2027-02-14"])

    def test_library_market_untouched(self):
        self.assertEqual(history.supplement("US", date(2027, 12, 31), date(2028, 1, 31)), ([], ""))


if __name__ == "__main__":
    unittest.main()
