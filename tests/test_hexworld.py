"""The status on the owner's HexWorld dashboard (trader-broker/hexworld.py, 4 Dec 2026).

Offline: the POST is faked and the background thread runs at once. HexWorld must never be able to break
trading (a failure is quiet), the key is never printed or logged, only the launchd autopilot reports, it
adds no question of its own, and an answer from HexWorld goes through the same single step as a tap on
Telegram: acted on once.
"""

import datetime
import json
import os
import threading
import unittest

from _load import load, ROOT
import test_autopilot

hx = load("trader-broker", "hexworld")
ap = test_autopilot.ap
M = ap.M
URL, APIKEY, AGENT, KEY = "https://example.supabase.co", "public-test-key", "trading-agent", "hxw_test_only_0000"
NAMES = dict(zip(hx.SERVE_ENV, (URL, APIKEY, AGENT, KEY)))
D = datetime.datetime


class NowThread(object):
    def __init__(self, target=None, name=None, daemon=None):
        self.target = target

    def start(self):
        self.target()


class Fakes(object):
    def fake_setup(self, mods):
        self.posts, self.down, self.answer, self.qids = [], None, None, {}
        self._hx_saved = [(m, m._post) for m in mods]
        for m in mods:
            m._post = self.fake
            m.threading = type("T", (), {"Thread": NowThread, "Lock": threading.Lock})

    def fake_teardown(self):
        for m, post in self._hx_saved:
            m._post = post
            m.threading = threading

    def fake(self, url, apikey, body, timeout):
        self.posts.append({"url": url, "apikey": apikey, "body": body, "timeout": timeout})
        if self.down is not None:
            raise self.down
        if url.endswith("hexworld_check_answer"):
            return {"question_id": self.last_qid, "question": "?", "answer": self.answer, "answered_at": None}
        q = body.get("p_question")
        if q:
            self.last_qid = self.qids.setdefault(q, "q%d" % (len(self.qids) + 1))    # the same words, the same id
            return [{"question_id": self.last_qid}]
        return {}

    def reports(self):
        return [p["body"] for p in self.posts if p["url"].endswith("hexworld_report")]


class Reporter(Fakes, unittest.TestCase):
    def setUp(self):
        self.fake_setup([hx])
        self.now = [1000.0]
        self.log = []
        self.r = hx.Reporter(URL, APIKEY, AGENT, KEY, clock=lambda: self.now[0], log=self.log.append)

    def tearDown(self):
        self.fake_teardown()

    def test_the_address_needs_all_four_and_https(self):
        self.assertEqual(hx.address(NAMES), (URL, APIKEY, AGENT, KEY))
        self.assertEqual(hx.address(dict(NAMES, AUTOPILOT_HEXWORLD_AGENT_KEY="")), (None,) * 4)
        self.assertEqual(hx.address(dict(NAMES, AUTOPILOT_HEXWORLD_URL="http://x")), (None,) * 4)
        self.assertEqual(hx.address(dict(zip(hx.ENV, (URL, APIKEY, AGENT, KEY)))), (None,) * 4)   # serve's own names only

    def test_off_sends_nothing(self):
        r = hx.Reporter(None, None, None, None)
        self.assertIsNone(r.report("working", "x"))
        self.assertIsNone(r.check())
        self.assertEqual(self.posts, [])

    def test_the_report_is_what_hexworld_asks_for(self):
        self.assertEqual(self.r.report("working", "Reviewing the overnight news"), "started")
        p = self.posts[0]
        self.assertEqual(p["url"], URL + "/rest/v1/rpc/hexworld_report")
        self.assertEqual((p["apikey"], p["timeout"]), (APIKEY, 5))
        self.assertEqual(p["body"], {"p_key": KEY, "p_agent": AGENT, "p_state": "working",
                                     "p_activity": "Reviewing the overnight news", "p_question": None,
                                     "p_next_check_in_minutes": hx.PROMISE, "p_schedule": hx.SCHEDULE})
        self.assertGreater(hx.PROMISE * 60, hx.EVERY)             # the promise outlasts the gap between reports

    def test_a_question_only_with_needs_you_and_the_id_comes_back(self):
        self.r.report("asleep", "x", question="Sell?")
        self.assertIsNone(self.posts[-1]["body"]["p_question"])
        self.assertEqual(self.r.report("needs_you", "x", question="Sell?", wait=True), {"question_id": "q1"})
        self.assertIsNone(self.r.report("nonsense", "x"))

    def test_long_words_are_cut(self):
        self.r.report("needs_you", "a" * 500, question="q" * 900, wait=True)
        b = self.posts[0]["body"]
        self.assertEqual((len(b["p_activity"]), len(b["p_question"])), (200, 400))

    def test_a_failure_is_quiet_logged_once_backs_off_and_never_shows_the_key(self):
        self.down = OSError("no route to %s with %s" % (URL, KEY))
        self.assertIsNone(self.r.report("working", "x", wait=True))
        self.assertIsNone(self.r.check())                         # inside the minute: not even tried
        self.assertEqual(len(self.posts), 1)
        self.now[0] += hx.BACKOFF + 1
        self.assertEqual(self.r.report("working", "x"), "started")
        self.assertTrue(self.r.due())                             # a failed background report is due again
        self.assertEqual(len([l for l in self.log if "not reached" in l]), 1)
        self.down = None
        self.now[0] += hx.BACKOFF + 1
        self.r.report("working", "x")
        self.assertIn("hexworld: status reported again", self.log)
        self.assertNotIn(KEY, "\n".join(self.log))

    def test_due_every_ten_minutes(self):
        self.assertTrue(self.r.due())
        self.r.report("asleep", "x")
        self.now[0] += 599
        self.assertFalse(self.r.due())
        self.now[0] += 2
        self.assertTrue(self.r.due())

    def test_the_status_by_the_clock(self):
        at = lambda uk, ny, trading=True, done=False: hx.status_at(D(2026, 12, 4, *uk), D(2026, 12, 4, *ny), trading, done)
        self.assertEqual(at((6, 5), (1, 5)), ("working", "Reviewing the overnight news"))
        self.assertEqual(at((7, 35), (2, 35))[1], "Writing the morning briefing")
        self.assertEqual(at((9, 0), (4, 0))[0], "asleep")
        self.assertEqual(at((13, 40), (8, 40))[0], "working")
        self.assertEqual(at((17, 0), (12, 0)), ("working", "Watching my holdings while the US market is open"))
        self.assertEqual(at((21, 10), (16, 10), done=True)[0], "asleep")
        self.assertEqual(at((17, 0), (12, 0), trading=False)[0], "asleep")
        self.assertEqual(at((21, 10), (16, 10), done=True)[1], "Finished for today. Back Monday for the 06:00 news review.")
        self.assertEqual(hx.status_at(D(2026, 12, 3, 21, 10), D(2026, 12, 3, 16, 10), True, True)[1],
                         "Finished for today. Back for the 06:00 news review.")
        for line in (hx.ASK_ACTIVITY, hx.PAUSED, hx.NOT_READY, hx.STOPPED, hx.EVENING, hx.SCHEDULE):
            self.assertLessEqual(len(line), 200)
            self.assertNotRegex(line, r"[£$]|\d{3,}")            # never money

    def test_the_env_file_is_read_as_text(self):
        path = os.path.join(os.environ.get("TMPDIR", "/tmp"), "hx-env-%d" % os.getpid())
        with open(path, "w") as fh:
            fh.write("WALLPAPER_WRITE_KEY=other\nexport HEXWORLD_URL=\"%s\"\nHEXWORLD_AGENT_KEY=%s\n$(touch /tmp/never)\n" % (URL, KEY))
        try:
            self.assertEqual(hx.from_env_file(path), {"HEXWORLD_URL": URL, "HEXWORLD_AGENT_KEY": KEY})
        finally:
            os.remove(path)

    def test_the_test_command_touches_no_trading_code(self):
        with open(os.path.join(ROOT, "trader-broker", "hexworld.py")) as fh:
            src = fh.read()
        for never in ("t212", "autopilot", "news_ideas", "holdings", "phone"):
            self.assertNotIn("import " + never, src)
        self.assertNotIn(KEY[:4] + "7", src)                      # no real key in the code
        self.assertNotIn("supabase.co/", src.replace("<your-project>.supabase.co", ""))


class InTheAutopilot(Fakes, test_autopilot.PilotBase):
    def setUp(self):
        super().setUp()
        self.fake_setup([ap.hexworld])

    def tearDown(self):
        self.fake_teardown()
        super().tearDown()

    def wired(self):
        p = self.pilot()
        p.hx = ap.hexworld.Reporter(URL, APIKEY, AGENT, KEY, clock=lambda: self.clock[0], log=p.say)
        return p

    def ask(self, p, sent=True, day="2026-11-05"):
        """A news holding (TSLA) with a "sell it?" request, as the news run and news_asks leave them."""
        H = ap.mod("trader-broker", "holdings")
        doc = H.load(self.dir)
        doc["pages"].append({"id": "p1", "symbol": "TSLA", "strategy": "news", "status": "sell_asked",
                             "broker": "trading212", "account": "demo", "qty": 3, "buy_date": "2026-11-03",
                             "buy_price": 360.0, "sell_rule": {"date": "2026-11-27"}})
        H.save(self.dir, doc)
        a = {"id": "abcd1234", "nonce": "0123456789abcdef", "page": "p1", "symbol": "TSLA", "day": day,
             "why": "Tesla delayed the launch; the shares fell $40.", "status": "pending",
             "sources": [{"title": "Launch delayed", "url": "https://example.com/d", "date": day}],
             "sent": 1 if sent else None, "message_id": 77 if sent else None}
        nw = p.news()
        os.makedirs(os.path.dirname(nw.asks_path(self.dir)), exist_ok=True)
        with open(nw.asks_path(self.dir), "w") as fh:
            json.dump({"asks": [a]}, fh)
        return a

    def page(self):
        H = ap.mod("trader-broker", "holdings")
        return H.find(H.load(self.dir), "p1")

    def test_a_pilot_never_reports_unless_serve_gives_it_the_details(self):
        old = {k: os.environ.get(k) for k in hx.ENV}
        os.environ.update(dict(zip(hx.ENV, (URL, APIKEY, AGENT, KEY))))     # as if a shell had read .env
        try:
            p = self.pilot()
            p.listen(0)
        finally:
            for k, v in old.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        self.assertFalse(p.hx.on)
        self.assertEqual(self.posts, [])

    def test_it_reports_every_ten_minutes_and_when_the_status_changes(self):
        p = self.wired()
        p.listen(0)
        p.listen(0)
        self.assertEqual(len(self.reports()), 1)
        self.assertIn(self.reports()[0]["p_state"], ("working", "asleep"))
        self.clock[0] += 601
        p.listen(0)
        self.assertEqual(len(self.reports()), 2)
        p.hx.last = ("asleep", "something else")
        p.listen(0)
        self.assertEqual(len(self.reports()), 3)

    def test_hexworld_down_changes_nothing(self):
        self.down = OSError("down")
        p = self.wired()
        self.ask(p)
        p.listen(0)
        p.listen(0)
        self.assertEqual(self.page()["status"], "sell_asked")
        self.assertEqual(self.phone.sent, [])
        self.assertEqual(len([l for l in self.out if "hexworld" in l]), 1)

    def test_a_pause_on_a_mismatch_shows_needs_you_with_no_question(self):
        p = self.wired()
        H = ap.mod("trader-broker", "holdings")
        doc = H.load(self.dir)
        doc["pause"] = {"since": "2026-11-05", "kinds": ["no_page"], "symbols": ["TSLA"]}
        H.save(self.dir, doc)
        p.hexworld()
        b = self.reports()[-1]
        self.assertEqual((b["p_state"], b["p_activity"], b["p_question"]), ("needs_you", hx.PAUSED, None))

    def test_a_request_not_yet_on_telegram_is_not_shown(self):
        p = self.wired()
        self.ask(p, sent=False)
        p.hexworld()
        self.assertIsNone(self.reports()[-1]["p_question"])

    def test_an_open_question_is_repeated_word_for_word_and_never_cleared(self):
        p = self.wired()
        a = self.ask(p)
        for _ in range(4):
            p.hexworld()
            self.clock[0] += 601
        p.hx_step(hx.EVENING)                                    # a long step must not clear it either
        reps = self.reports()
        self.assertEqual(len(reps), 4)
        self.assertEqual({b["p_state"] for b in reps}, {"needs_you"})
        self.assertEqual({b["p_question"] for b in reps}, {M.hexworld_sell_question(a)})
        self.assertEqual(p.hx.qid, "q1")
        checks = [x for x in self.posts if x["url"].endswith("hexworld_check_answer")]
        self.assertEqual(len(checks), 4)                          # looked for on every pass
        self.assertEqual(checks[0]["body"]["p_next_check_in_minutes"], hx.PROMISE)
        self.assertEqual(self.page()["status"], "sell_asked")     # no answer: nothing done

    def test_the_question_has_no_money_and_names_its_day(self):
        p = self.wired()
        q = M.hexworld_sell_question(self.ask(p))
        self.assertIn("Sell TSLA?", q)
        self.assertIn("Thu 5 Nov", q)
        self.assertNotRegex(q, r"[£$]")
        self.assertLessEqual(len(q), 400)
        self.assertNotEqual(q, M.hexworld_sell_question({"symbol": "TSLA", "day": "2026-11-06"}))

    def answered(self, answer):
        p = self.wired()
        a = self.ask(p)
        p.hexworld()
        self.answer = answer
        p.hexworld()
        return p, a

    def test_approve_on_hexworld_is_the_same_step_as_the_tap(self):
        p, a = self.answered("approve")
        self.assertEqual(self.page()["status"], "selling")
        self.assertEqual(p.news().load_asks(self.dir)["asks"][0]["status"], "approved")
        self.assertEqual(self.phone.edits[0][0], 77)              # the Telegram request is closed
        self.assertIn("Approved by you", self.phone.edits[0][1])
        self.assertEqual(len(self.phone.sent), 1)
        self.assertIn("Answered on HexWorld: Approved", self.phone.sent[0][0])
        p.hexworld()                                              # the next pass clears the island
        self.assertIn(self.reports()[-1]["p_state"], ("working", "asleep"))
        self.assertIsNone(self.reports()[-1]["p_question"])
        n = len(self.posts)
        p.hexworld()
        self.assertEqual((len(self.posts), len(self.phone.sent)), (n, 1))     # once only

    def test_reject_on_hexworld_keeps_it(self):
        p, a = self.answered("reject")
        self.assertEqual(self.page()["status"], "open")
        self.assertIn("Answered on HexWorld: Rejected", self.phone.sent[0][0])

    def test_an_answer_to_another_question_is_ignored(self):
        p = self.wired()
        self.ask(p)
        p.hexworld()
        self.answer, self.last_qid = "approve", "someone-elses"
        p.hx.at = self.clock[0]
        p.hx_question(p.hx_open_ask())
        self.assertEqual(self.page()["status"], "sell_asked")
        self.answer = "maybe"
        self.last_qid = "q1"
        p.hx_question(p.hx_open_ask())
        self.assertEqual(self.page()["status"], "sell_asked")

    def test_telegram_first_then_hexworld_is_ignored_and_the_island_clears(self):
        p = self.wired()
        a = self.ask(p)
        p.hexworld()
        p.sell_tap({"id": "cb1"}, a["id"], a["nonce"], False)     # Reject on Telegram
        self.answer = "approve"                                   # then Approve pressed on the island
        p.hexworld()
        self.assertEqual(self.page()["status"], "open")
        self.assertEqual(self.phone.sent, [])
        self.assertIn(self.reports()[-1]["p_state"], ("working", "asleep"))

    def test_hexworld_first_then_the_telegram_tap_does_nothing_more(self):
        p, a = self.answered("approve")
        p.sell_tap({"id": "cb1"}, a["id"], a["nonce"], False)
        self.assertEqual(self.page()["status"], "selling")
        self.assertEqual(self.phone.answers[-1], M.SELL_TAP["already"])

    def test_an_expired_request_clears_the_island(self):
        p = self.wired()
        self.ask(p)
        p.hexworld()
        p.news().expire_asks(self.dir, datetime.date(2026, 11, 6))
        p.hexworld()
        self.assertIn(self.reports()[-1]["p_state"], ("working", "asleep"))
        self.assertEqual(self.page()["status"], "open")

    def test_it_only_reports_and_passes_on_the_owners_answer(self):
        with open(os.path.join(ROOT, "trader-broker", "autopilot.py")) as fh:
            src = fh.read()
        i = src.index("    def hexworld(self):")
        block = src[i:src.index("    def wallpaper(self, force=False")]
        for never in ("cmd_place", "self.client.get", "self.client.post", "eod_close", "make_asks", "phone.send(", "_write("):
            self.assertNotIn(never, block)
        self.assertEqual(block.count(".answer("), 1)              # the one step a Telegram tap also uses

    def test_only_the_launchd_script_hands_the_details_over(self):
        with open(os.path.join(ROOT, "trader-broker", "run-autopilot.sh")) as fh:
            sh = fh.read()
        self.assertIn("HEXWORLD_URL HEXWORLD_API_KEY HEXWORLD_AGENT HEXWORLD_AGENT_KEY", sh)
        self.assertIn('export "AUTOPILOT_${hxn}=$hxv"', sh)
        self.assertNotIn("source trader/.env", sh)


if __name__ == "__main__":
    unittest.main()
