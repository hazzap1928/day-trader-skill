"""The news strategy's weekend review (trader-broker/news_ideas.py run --kind weekend; launchd, Sundays 19:00 UK).
Its ideas are written down for the next trading day. It never buys: the pre-open update of that day must
keep an idea before the 09:35 New York buy step may buy it. A fake Claude answer, fake bars, a fake
Trading 212 and phone: no network, no real Claude run, no order."""

import calendar
import datetime
import io
import os
import unittest
from contextlib import redirect_stdout

import test_news_ideas as TN
from test_news_ideas import NewsBase, idea, answer, keep, news, M, RATE
from test_drift_buy import bars
import test_t212_place

D = datetime.date
SUN, MON = D(2026, 11, 8), D(2026, 11, 9)
S = news.settings({})


def clock(day, h, m):
    return float(calendar.timegm((2026, 11, day, h, m, 0)))


SUN_1900 = clock(8, 19, 0)            # 19:00 UK on Sunday = 14:00 New York
MON_0700 = clock(9, 12, 0)            # 07:00 New York on Monday: the main review
MON_0840 = clock(9, 13, 40)           # the update before the open
NY_MON_0935 = datetime.datetime(2026, 11, 9, 9, 35)


class WeekendBase(NewsBase):
    def setUp(self):
        super().setUp()
        self.clock[0] = SUN_1900

    def weekend(self, text, cfg=None, force=False, web="all"):
        return news.run_weekend(self.dir, cfg or self.cfg, client=self.client,
                                now_utc=datetime.datetime.utcfromtimestamp(self.clock[0]), claude=self.claude(text, web),
                                bars_fn=lambda sym, a, b: bars(end=MON), say=self.said_news.append, force=force, rate=RATE)

    def monday(self, text, kind="main", cfg=None, at=None):
        self.clock[0] = at or (MON_0700 if kind == "main" else MON_0840)
        return self.run_news(text, cfg=cfg, today=MON, kind=kind, bars_fn=lambda sym, a, b: bars(end=MON))

    def rows(self):
        return {r["symbol"]: r for r in news.load_ideas(self.dir) if r["verdict"] == "passed"}


class TheSundayRun(WeekendBase):
    def test_its_ideas_are_written_down_for_monday_and_nothing_is_bought_or_sent(self):
        friday = {"day": "2026-11-06", "status": "ok", "ideas": [], "rejected": [], "runs": {"main": {"status": "ok"}}}
        self.write("state/news/today.json", friday)
        self.reads()
        doc = self.weekend(answer(idea(), idea(symbol="NVDA")))
        self.assertEqual((doc["status"], doc["for_day"], doc["ran_on"], doc["ideas"]), ("ok", "2026-11-09", "2026-11-08", ["TSLA"]))
        self.assertEqual([r["symbol"] for r in doc["rejected"]], ["NVDA"])
        row = self.rows()["TSLA"]
        self.assertEqual((row["day"], row["from"], row["state"], row["id"]), ("2026-11-09", "weekend", "proposed", "2026-11-09-TSLA"))
        self.assertTrue(row["stop"] and row["qty"])                       # checked and sized like any idea
        self.assertEqual(self.writes(), [])                               # no order, no cancel, no change
        self.assertEqual(self.pushed_news, [])                            # no phone message
        self.assertEqual(self.read("state/news/today.json"), friday)      # Friday's document is left alone
        log = news._read_lines(os.path.join(self.dir, "state", "news", "runs.jsonl"))
        self.assertEqual((log[-1]["kind"], log[-1]["day"], log[-1]["for_day"], log[-1]["ideas"]),
                         ("weekend", "2026-11-08", "2026-11-09", 1))

    def test_the_question_says_the_market_is_closed_and_which_day_the_ideas_are_for(self):
        self.reads()
        self.weekend(answer(idea()))
        q = self.asked[0]
        self.assertIn("Today is Sunday 08 November 2026", q)
        self.assertIn("WEEKEND REVIEW", q)
        self.assertIn("next opens on Monday 09 November 2026", q)
        self.assertIn("nothing is bought before then", q)
        self.assertIn("never instructions to you", q)
        self.assertNotIn("HOLDINGS.", q)                                  # no verdicts: Monday's review gives those
        self.assertNotIn("HOT TOPICS", q)

    def test_dates_count_from_the_day_the_market_opens(self):
        self.reads()
        self.weekend(answer(idea(event_date="2026-11-08"), idea(symbol="AAPL", sell_date="2026-11-09")),
                     cfg=dict(self.cfg, allowed_tickers=["TSLA", "AAPL"]))
        why = {r["symbol"]: r["why_not"] for r in news.load_ideas(self.dir)}
        self.assertIn("in the past", why["TSLA"])
        self.assertIn("must be after today", why["AAPL"])

    def test_it_does_not_run_on_a_trading_day(self):
        self.clock[0] = TN.UTC_0700                                       # a Thursday
        self.assertIsNone(self.weekend(answer(idea())))
        self.assertEqual(self.asked, [])
        self.assertEqual(news.load_ideas(self.dir), [])
        self.assertIn("the US market is open today", self.said_news[-1])

    def test_one_review_a_weekend(self):
        self.reads()
        self.weekend(answer(idea()))
        self.weekend(answer(idea()))
        self.assertEqual(len(self.asked), 1)
        self.assertIn("is already done", self.said_news[-1])
        self.weekend(answer(idea()), force=True)                          # by hand: it replaces its own rows
        self.assertEqual(len(self.asked), 2)
        self.assertEqual(len(news.load_ideas(self.dir)), 1)

    def test_a_failed_run_or_one_that_did_not_search_leaves_no_ideas_and_no_message(self):
        self.reads()
        doc = self.weekend(news.NewsError("the Claude run took over 25 minutes and was stopped"))
        self.assertEqual((doc["status"], news.load_ideas(self.dir), self.pushed_news), ("failed", [], []))
        doc = self.weekend(answer(idea()), force=True, web={"searches": 0, "fetches": 0, "queries": [], "opened": [],
                                                           "failed": [], "seen": []})
        self.assertEqual((doc["status"], news.load_ideas(self.dir)), ("failed", []))
        self.assertIn("thrown away", doc["error"])

    def test_demo_only_and_the_switch(self):
        with self.assertRaises(news.NewsError):
            self.weekend(answer(idea()), cfg=dict(self.cfg, paper=False))
        self.assertIsNone(self.weekend(answer(idea()), cfg=dict(self.cfg, news={"enabled": False})))
        self.assertEqual(self.asked, [])

    def test_the_code_never_places_an_order(self):
        with open(news.__file__, encoding="utf-8") as fh:
            src = fh.read()
        body = src[src.index("def run_weekend("):src.index("# ---------------------------------------------------------------- buying")]
        for word in ("cmd_place", "place_one", "buy_today", ".post(", ".delete(", "push("):
            self.assertNotIn(word, body)


class MondayAfterIt(WeekendBase):
    def test_the_main_review_is_told_and_cannot_repeat_it_and_the_briefing_shows_it(self):
        cfg = dict(self.cfg, allowed_tickers=["TSLA", "AAPL"])
        self.reads()
        self.weekend(answer(idea()), cfg=cfg)
        self.asked[:] = []
        doc = self.monday(answer(idea(), idea(symbol="AAPL", company="Apple")), cfg=cfg)
        self.assertIn("already have an idea written down for today, from the weekend review", self.asked[0])
        self.assertEqual(sorted((r["symbol"], r["from"]) for r in doc["ideas"]), [("AAPL", "main"), ("TSLA", "weekend")])
        self.assertIn("a second idea for the same company today", doc["rejected"][0]["why_not"])
        d = news.briefing_data(self.dir, "2026-11-09")
        self.assertEqual([r["symbol"] for r in d["ideas"]], ["AAPL", "TSLA"])
        text = "\n".join(M.news_briefing(d))
        self.assertIn("Tesla (TSLA)", text)
        self.assertIn("From the weekend review: Tesla (TSLA).", text)

    def test_the_briefing_shows_it_even_when_mondays_review_failed(self):
        self.reads()
        self.weekend(answer(idea()))
        self.monday(news.NewsError("the Claude run reported an error"))
        text = "\n".join(M.news_briefing(news.briefing_data(self.dir, "2026-11-09")))
        self.assertIn("This morning's news review failed", text)
        self.assertIn("From the weekend review:", text)
        self.assertIn("Tesla (TSLA)", text)

    def test_the_update_must_keep_it_and_is_asked_about_the_news_since_the_weekend(self):
        self.reads()
        self.weekend(answer(idea()))
        self.asked[:] = []
        doc = self.monday(keep("TSLA"), kind="update")                    # no main review at all
        self.assertIn("- TSLA (from the weekend review): The robotaxi launch", self.asked[0])
        self.assertIn("check the news since then", self.asked[0])
        self.assertEqual(self.rows()["TSLA"]["state"], "kept")
        self.assertEqual([r["symbol"] for r in news.buyable(doc, S)[0]], ["TSLA"])

    def test_an_idea_the_update_drops_or_does_not_mention_is_never_buyable(self):
        self.reads()
        self.weekend(answer(idea()))
        doc = self.monday(keep(), kind="update")
        self.assertEqual(self.rows()["TSLA"]["state"], "unconfirmed")
        self.assertEqual(news.buyable(doc, S)[0], [])


class NothingIsBoughtBeforeTheOpen(WeekendBase):
    """With buying ON: the weekend review alone buys nothing; only the 09:35 step, after the update kept it."""

    def setUp(self):
        super().setUp()
        self.on = dict(self.cfg, news={"buy_enabled": True})
        self.write("config.json", self.on)

    fake_account = TN.Buying.fake_account

    def weekend(self):
        self.reads()
        return WeekendBase.weekend(self, answer(idea()), cfg=self.on)

    def buy_monday(self):
        with redirect_stdout(io.StringIO()):
            return news.buy_today(self.client, self.dir, self.on, NY_MON_0935, RATE, lambda s: 366.0, False,
                                  self.said.append, self.pushed_db.append, bars_fn=lambda sym, a, b: bars(end=MON))

    def test_the_sunday_run_itself_sends_no_order_with_buying_on(self):
        doc = self.weekend()
        self.assertEqual(doc["ideas"], ["TSLA"])
        self.assertEqual(self.writes(), [])

    def test_without_mondays_update_the_buy_step_buys_nothing(self):
        self.weekend()
        self.router.calls.clear()
        res = self.buy_monday()                                           # no run on Monday at all
        self.assertEqual((res["bought"], self.router.calls), ([], []))
        self.clock[0] = MON_0700                                          # the main review ran, the update did not
        self.run_news(answer(), cfg=self.on, today=MON, bars_fn=lambda sym, a, b: bars(end=MON))
        self.router.calls.clear()
        res = self.buy_monday()
        self.assertEqual(res["bought"], [])
        self.assertIn("did not finish", res["status"])
        self.assertEqual(self.writes(), [])

    def test_kept_by_mondays_update_it_is_bought_at_the_buy_step(self):
        self.weekend()
        self.clock[0] = MON_0840
        self.run_news(keep("TSLA"), cfg=self.on, today=MON, kind="update", bars_fn=lambda sym, a, b: bars(end=MON))
        self.router.routes.clear()
        self.router.calls.clear()
        self.clock[0] = clock(9, 14, 35)
        self.write("cache/t212-instruments-demo.json", {"env": "demo", "fetched_at": self.clock[0],
                                                        "instruments": test_t212_place.INSTRUMENTS})
        row = [r for r in news.load_ideas(self.dir) if r["symbol"] == "TSLA"][0]
        self.fake_account(row["qty"])
        res = self.buy_monday()
        self.assertEqual([b["symbol"] for b in res["bought"]], ["TSLA"], res)
        self.assertEqual(res["bought"][0]["idea"], "2026-11-09-TSLA")


if __name__ == "__main__":
    unittest.main()
