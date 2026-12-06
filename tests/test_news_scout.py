"""The News Scout's status on HexWorld (trader-broker/news_scout.py, 6 Dec 2026). STATUS ONLY.

Offline: the POST is faked. It reports around a news run and never changes one: whatever HexWorld does, the
run's own result comes back. It never reports "asleep", never asks a question, never names a company or
money, every report promises the next one, and a terminal or a test run never reports.
"""

import datetime
import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout

from _load import load, ROOT

sc = load("trader-broker", "news_scout")
hx = sc._hexworld()
D = datetime.datetime
URL, APIKEY, KEY = "https://example.supabase.co", "public-test-key", "hxw_test_only_0000"
HANDED = dict(zip(sc.SCOUT_ENV, (URL, APIKEY, KEY)))
SUN = D(2026, 12, 6, 15, 0)            # a Sunday afternoon (UK = UTC in December)
MON_0605 = D(2026, 12, 7, 6, 5)
MON_1335 = D(2026, 12, 7, 13, 35)


class FakeNews(object):
    """Stands in for news_ideas: only the read-only helpers the scout uses."""
    def __init__(self, sd, trading=True, timing="ok"):
        self.sd, self.trading, self.when = sd, trading, timing

    def settings(self, cfg):
        return {"enabled": True, "timeout_min": 25, "update_timeout_min": 15, "kronos_minutes": 10,
                "main_at": "06:00", "update_at": "08:30"}

    def today_path(self, sd):
        return os.path.join(sd, "today.json")

    def _read(self, path, default):
        try:
            with open(path) as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return default

    def read_weekend(self, sd):
        return self._read(os.path.join(sd, "weekend.json"), {})

    def _ny(self, utc):
        return utc - datetime.timedelta(hours=5)

    def _drift(self):
        return type("Dr", (), {"is_trading_day": staticmethod(lambda d: self.trading)})

    def timing(self, kind, s, now_utc):
        return self.when, ""

    def run_state(self, doc, kind, s=None):
        return (doc.get("runs") or {}).get(kind)


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.posts, self.down = [], None
        self._post = hx._post
        hx._post = self.fake
        self.now = MON_0605

    def tearDown(self):
        hx._post = self._post
        shutil.rmtree(self.dir, ignore_errors=True)

    def fake(self, url, apikey, body, timeout):
        self.posts.append({"url": url, "apikey": apikey, "body": body, "timeout": timeout})
        if self.down is not None:
            raise self.down
        return {}

    def bodies(self):
        return [p["body"] for p in self.posts]

    def write(self, name, doc):
        with open(os.path.join(self.dir, name), "w") as fh:
            json.dump(doc, fh)

    def go(self, kind, inner, news=None, environ=HANDED, extra=()):
        out = io.StringIO()
        with redirect_stdout(out):
            code = sc.around(news or FakeNews(self.dir), inner, ["run", "--kind", kind, "--state-dir", self.dir] + list(extra),
                             environ, now=lambda: self.now)
        self.printed = out.getvalue()
        return code


class NextCheck(unittest.TestCase):
    def test_sunday_afternoon_the_weekend_review_is_next(self):
        self.assertEqual(sc.next_check(SUN), (D(2026, 12, 6, 19, 0), "weekend"))
        self.assertEqual(sc.promise_until_next(SUN), (240 + 25 + 10, "Next check at 19:00"))

    def test_sunday_night_covers_the_gap_to_monday_0600(self):
        now = D(2026, 12, 6, 19, 20)
        self.assertEqual(sc.next_check(now), (D(2026, 12, 7, 6, 0), "main"))
        self.assertEqual(sc.promise_until_next(now), (640 + 25 + 10, "Next check tomorrow at 06:00"))

    def test_after_the_main_review_the_update_at_0830_new_york(self):
        self.assertEqual(sc.next_check(MON_0605), (D(2026, 12, 7, 13, 30), "update"))
        self.assertEqual(sc.promise_until_next(MON_0605), (445 + 15 + 10, "Next check at 13:30"))

    def test_the_early_1230_start_points_at_1330(self):
        self.assertEqual(sc.promise_until_next(D(2026, 12, 7, 12, 30, 5))[1], "Next check at 13:30")

    def test_friday_after_the_update_covers_the_weekend(self):
        now = D(2026, 12, 4, 13, 40)
        self.assertEqual(sc.next_check(now), (D(2026, 12, 6, 19, 0), "weekend"))
        self.assertEqual(sc.promise_until_next(now)[1], "Next check Sunday at 19:00")

    def test_a_us_holiday_has_no_weekday_checks(self):
        now = D(2026, 12, 24, 13, 40)                                  # Christmas Day is a NYSE holiday
        self.assertEqual(sc.next_check(now), (D(2026, 12, 27, 19, 0), "weekend"))

    def test_when_the_clocks_differ_the_update_is_at_1230_uk(self):
        # 15 March 2027: New York is already on summer time, the UK is not
        self.assertEqual(sc.next_check(D(2027, 3, 15, 6, 5)), (D(2027, 3, 15, 12, 30), "update"))

    def test_british_summer_time(self):
        self.assertEqual(sc.next_check(D(2027, 6, 14, 3, 0)), (D(2027, 6, 14, 5, 0), "main"))      # 06:00 UK
        self.assertEqual(sc.when_words(D(2027, 6, 14, 3, 0), D(2027, 6, 14, 5, 0)), "at 06:00")


class Connection(Base):
    def test_nothing_is_sent_from_a_terminal_or_a_test(self):
        ran = []
        self.assertEqual(self.go("main", lambda a, e: ran.append(1) or 0, environ={}), 0)
        self.assertEqual((ran, self.posts), ([1], []))
        self.assertIsNone(sc.reporter({"HEXWORLD_URL": URL, "HEXWORLD_API_KEY": APIKEY, "HEXWORLD_AGENT_KEY": KEY}))
        self.assertIsNone(sc.reporter(dict(HANDED, NEWS_SCOUT_HEXWORLD_URL="http://example.com")))

    def test_it_reports_as_news_scout_with_the_trading_agents_connection(self):
        self.go("main", lambda a, e: 0)
        p = self.posts[0]
        self.assertEqual(p["url"], URL + "/rest/v1/rpc/hexworld_report")
        self.assertEqual((p["apikey"], p["timeout"]), (APIKEY, 5))
        self.assertEqual((p["body"]["p_agent"], p["body"]["p_key"]), ("news-scout", KEY))
        self.assertEqual(p["body"]["p_schedule"], sc.SCHEDULE)

    def test_a_run_the_autopilot_started_uses_its_names_but_stays_news_scout(self):
        env = dict(zip(sc.SERVE_ENV, (URL, APIKEY, KEY)), AUTOPILOT_HEXWORLD_AGENT="trading-agent")
        self.go("update", lambda a, e: 0, environ=env)
        self.assertEqual({b["p_agent"] for b in self.bodies()}, {"news-scout"})

    def test_another_command_reports_nothing(self):
        with redirect_stdout(io.StringIO()):
            sc.around(FakeNews(self.dir), lambda a, e: 0, ["show", "--state-dir", self.dir], HANDED)
        self.assertEqual(self.posts, [])


class AroundARun(Base):
    def finish(self, kind, status="ok", ideas=()):
        def inner(argv, environ):
            if kind == "weekend":
                self.write("weekend.json", {"for_day": "2026-12-07", "status": status, "started": 1, "at": 2,
                                            "ideas": list(ideas)})
            else:
                self.write("today.json", {"day": "2026-12-07", "ideas": list(ideas),
                                          "runs": {kind: {"status": status, "started": 1, "at": 2}}})
            return 0 if status in ("ok", "skipped") else 1
        return inner

    def test_main_start_then_found_one(self):
        code = self.go("main", self.finish("main", ideas=[{"from": "main", "verdict": "passed", "state": "proposed"}]))
        a, b = self.bodies()
        self.assertEqual(code, 0)
        self.assertEqual((a["p_state"], a["p_activity"]), ("working", sc.START["main"]))
        self.assertEqual(a["p_next_check_in_minutes"], 10 + 25 + 10 + 10)
        self.assertEqual((b["p_state"], b["p_activity"]),
                         ("working", "Found a story and passed it to the Trading Agent. Next check at 13:30"))
        self.assertEqual(b["p_next_check_in_minutes"], 445 + 15 + 10)

    def test_main_nothing_new(self):
        self.go("main", self.finish("main"))
        self.assertEqual(self.bodies()[-1]["p_activity"], "Nothing new. Next check at 13:30")

    def test_update_counts_only_kept_and_new_ideas(self):
        self.now = MON_1335
        rows = [{"from": "main", "state": "dropped"}, {"from": "main", "state": "unconfirmed"}]
        self.go("update", self.finish("update", ideas=rows))
        self.assertEqual(self.bodies()[-1]["p_activity"], "Nothing new. Next check tomorrow at 06:00")
        self.posts = []
        os.remove(os.path.join(self.dir, "today.json"))
        self.go("update", self.finish("update", ideas=rows + [{"from": "main", "state": "kept"}, {"from": "update", "state": "new"}]))
        self.assertEqual(self.bodies()[-1]["p_activity"],
                         "Found stories and passed them to the Trading Agent. Next check tomorrow at 06:00")

    def test_weekend_review(self):
        self.now = D(2026, 12, 6, 19, 12)
        self.go("weekend", self.finish("weekend", ideas=["TSLA"]), news=FakeNews(self.dir, trading=False))
        a, b = self.bodies()
        self.assertEqual(a["p_activity"], "Reading the weekend's news")
        self.assertEqual(b["p_activity"], "Found a story and passed it to the Trading Agent. Next check tomorrow at 06:00")
        self.assertEqual(b["p_next_check_in_minutes"], 648 + 25 + 10)

    def test_never_a_company_a_ticker_or_money(self):
        self.go("weekend", self.finish("weekend", ideas=["TSLA"]), news=FakeNews(self.dir, trading=False))
        self.go("main", self.finish("main", ideas=[{"from": "main", "symbol": "TSLA", "company": "Tesla", "why": "x"}]))
        said = json.dumps(self.bodies())
        for word in ("TSLA", "Tesla", "GBP", "$"):
            self.assertNotIn(word, said)

    def test_never_asleep_never_a_question(self):
        self.go("main", self.finish("main"))
        self.go("main", self.finish("main", status="failed"))
        self.assertEqual({b["p_state"] for b in self.bodies()} - {"working", "needs_you"}, set())
        self.assertEqual({b["p_question"] for b in self.bodies()}, {None})
        self.assertFalse(sc.send(sc.reporter(HANDED), "asleep", "x", 5))

    def test_a_failed_run_needs_you_with_no_question(self):
        code = self.go("update", self.finish("update", status="failed"))
        b = self.bodies()[-1]
        self.assertEqual(code, 1)
        self.assertEqual((b["p_state"], b["p_activity"], b["p_question"]), ("needs_you", sc.FAILED, None))
        self.assertGreater(b["p_next_check_in_minutes"], 0)

    def test_a_failed_weekend_run_points_at_the_log(self):
        self.go("weekend", self.finish("weekend", status="failed"), news=FakeNews(self.dir, trading=False))
        self.assertEqual(self.bodies()[-1]["p_activity"], sc.FAILED_WEEKEND)

    def test_a_crash_needs_you_and_is_raised_as_before(self):
        def inner(argv, environ):
            raise RuntimeError("boom")
        with self.assertRaises(RuntimeError):
            self.go("main", inner)
        b = self.bodies()[-1]
        self.assertEqual((b["p_state"], b["p_activity"]), ("needs_you", sc.CRASHED))
        self.assertNotIn("boom", json.dumps(self.bodies()))

    def test_the_early_1230_start_says_nothing_due_and_no_start_report(self):
        self.now = D(2026, 12, 7, 12, 30, 5)
        self.go("update", lambda a, e: 0, news=FakeNews(self.dir, timing="early"))
        self.assertEqual([b["p_activity"] for b in self.bodies()], ["Nothing due right now. Next check at 13:30"])

    def test_a_second_start_of_a_finished_run_says_nothing_due(self):
        self.write("today.json", {"day": "2026-12-07", "ideas": [], "runs": {"main": {"status": "ok", "at": 2}}})
        self.go("main", lambda a, e: 0)
        self.assertEqual([b["p_activity"] for b in self.bodies()], ["Nothing due right now. Next check at 13:30"])

    def test_a_holiday_start_says_nothing_due(self):
        self.go("main", lambda a, e: 0, news=FakeNews(self.dir, trading=False))
        self.assertEqual(len(self.posts), 1)
        self.assertTrue(self.bodies()[0]["p_activity"].startswith("Nothing due right now"))

    def test_a_skipped_run(self):
        self.go("main", self.finish("main", status="skipped"), news=FakeNews(self.dir, timing="late"))
        self.assertEqual(self.bodies()[-1]["p_activity"], "Skipped a check that could not finish in time. Next check at 13:30")


class NeverBreaksTheRun(Base):
    def test_hexworld_down_the_run_still_runs_and_one_quiet_line_is_logged(self):
        self.down = OSError("no route")
        ran = []
        self.assertEqual(self.go("main", lambda a, e: ran.append(1) or 7), 7)
        self.assertEqual(ran, [1])
        self.assertEqual(self.printed.count("not reached"), 1)
        self.assertNotIn(KEY, self.printed)
        self.assertNotIn("no route", self.printed)

    def test_a_broken_news_module_or_record_changes_nothing(self):
        class Broken(object):
            def __getattr__(self, name):
                raise RuntimeError("broken")
        self.assertEqual(self.go("main", lambda a, e: 3, news=Broken()), 3)

    def test_the_result_and_the_arguments_pass_straight_through(self):
        seen = []
        env = dict(HANDED, OTHER="x")
        with redirect_stdout(io.StringIO()):
            code = sc.around(FakeNews(self.dir), lambda a, e: seen.append((a, e)) or 5, ["run", "--state-dir", self.dir], env)
        self.assertEqual(code, 5)
        self.assertIs(seen[0][1], env)
        self.assertEqual(seen[0][0], ["run", "--state-dir", self.dir])


class ByHand(Base):
    def env_file(self):
        with open(os.path.join(self.dir, ".env"), "w") as fh:
            fh.write("HEXWORLD_URL=%s\nHEXWORLD_API_KEY=%s\nHEXWORLD_AGENT=trading-agent\nHEXWORLD_AGENT_KEY=%s\n" % (URL, APIKEY, KEY))

    def test_the_test_steps_working_help_working_then_the_real_status(self):
        self.env_file()
        naps = []
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(sc.test(self.dir, sleep=naps.append, now=lambda: SUN), 0)
        b = self.bodies()
        self.assertEqual([x["p_state"] for x in b], ["working", "needs_you", "working", "working"])
        self.assertEqual({x["p_agent"] for x in b}, {"news-scout"})
        self.assertEqual({x["p_question"] for x in b}, {None})
        self.assertEqual(naps, [15, 15, 15])
        self.assertEqual((b[-1]["p_activity"], b[-1]["p_next_check_in_minutes"]),
                         ("Waiting for the next news check. Next check at 19:00", 275))
        self.assertNotIn(KEY, out.getvalue())

    def test_without_the_lines_nothing_is_sent(self):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(sc.test(self.dir, sleep=lambda s: None), 2)
        self.assertEqual(self.posts, [])


class Wiring(unittest.TestCase):
    def read(self, *parts):
        with open(os.path.join(ROOT, *parts)) as fh:
            return fh.read()

    def test_the_news_command_goes_through_the_scout_and_only_wraps(self):
        src = self.read("trader-broker", "news_ideas.py")
        self.assertIn("scout.around(sys.modules[__name__], _main, argv, environ)", src)
        self.assertNotIn("news_scout", src.split("def _main(")[1])       # the run itself knows nothing of it

    def test_the_scout_has_no_broker_phone_or_order_code(self):
        src = self.read("trader-broker", "news_scout.py").split('"""', 2)[2]         # the code, not its notes
        for word in ("t212", "phone", "cmd_place", "push(", "holdings.py", "subprocess", "_write"):
            self.assertNotIn(word, src)

    def test_the_claude_run_never_gets_the_connection_details(self):
        news = self.read("trader-broker", "news_ideas.py")
        allowed = news.split("CLAUDE_ENV = (")[1].split(")")[0]
        self.assertNotIn("HEXWORLD", allowed)

    def test_run_news_hands_over_only_the_three_lines_under_other_names(self):
        sh = self.read("trader-broker", "run-news.sh")
        self.assertIn("for hxn in HEXWORLD_URL HEXWORLD_API_KEY HEXWORLD_AGENT_KEY; do", sh)
        self.assertIn('export "NEWS_SCOUT_${hxn}=$hxv"', sh)
        self.assertNotIn("source trader/.env", sh)
        self.assertNotIn(". trader/.env", sh)

    def test_the_trading_agents_own_reporting_is_untouched(self):
        self.assertEqual(hx.SERVE_ENV, tuple("AUTOPILOT_" + n for n in hx.ENV))
        self.assertIn("US market 14:30 to 21:00", hx.SCHEDULE)
        self.assertNotIn("news_scout", self.read("trader-broker", "autopilot.py"))


if __name__ == "__main__":
    unittest.main()
