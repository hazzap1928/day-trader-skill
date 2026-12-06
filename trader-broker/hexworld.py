#!/usr/bin/env python3
"""The agent's status on HexWorld, the owner's private dashboard (4 Dec 2026). STATUS ONLY.

The always-on autopilot tells HexWorld whether it is working, asleep or needs the owner, and shows the one
question the agent already asks on Telegram ("sell this news holding?") so that Approve or Reject can be
pressed there too. It adds no question of its own and changes no trading decision: an answer from HexWorld
goes through the same step as a tap on Telegram.

The four connection details live in trader/.env (owner only; trader/ is git-ignored, never committed):

    HEXWORLD_URL=https://<your-project>.supabase.co
    HEXWORLD_API_KEY=<the public API key>
    HEXWORLD_AGENT=trading-agent
    HEXWORLD_AGENT_KEY=<the secret agent key>

  - Any one missing: nothing is sent and nothing changes.
  - run-autopilot.sh hands them to the launchd autopilot under other names, so a terminal or a test run
    never reports. Only `test` below reads trader/.env itself.
  - HexWorld can never break trading: every call has a 5-second limit and fails quietly (logged once until
    one gets through; after a failure nothing is tried for a minute). The key is never printed or logged.
  - A plain status report goes in the background. The question report and the answer check wait for the
    reply (5 seconds at most), because the reply is needed.

By hand:
    python3 trader-broker/hexworld.py show    what would be reported now (sends nothing)
    python3 trader-broker/hexworld.py test    steps the island through its states with a test question.
                                              No trading code is involved. Run it only while the always-on
                                              autopilot is not reporting, or the two will overwrite each other.
    python3 trader-broker/hexworld.py test-scout   the same for the News Scout (the second robot; see
                                              news_scout.py): working, HELP!, working, then its real status
    python3 trader-broker/hexworld.py now [MINUTES]   report the status by the clock once, with a promise
                                              of MINUTES (default 25)
"""
import datetime
import json
import os
import sys
import threading
import time
import urllib.request

ENV = ("HEXWORLD_URL", "HEXWORLD_API_KEY", "HEXWORLD_AGENT", "HEXWORLD_AGENT_KEY")      # the lines in .env
SERVE_ENV = tuple("AUTOPILOT_" + n for n in ENV)                                       # what serve reads
TIMEOUT = 5                 # seconds any call may take
EVERY = 600                 # seconds between regular reports
PROMISE = 25                # minutes: "you will hear from me again within this long"
BACKOFF = 60                # seconds nothing is tried after a failed call
STATES = ("working", "asleep", "needs_you")
SCHEDULE = ("Always on. Weekdays (UK time): news review 06:00, briefing 07:30, news update 12:30 or 13:30, "
            "US market 14:30 to 21:00, evening report and review about 21:00.")
ASK_ACTIVITY = "Waiting for your answer. The details are on Telegram."
PAUSED = "New buys are paused: my records and the broker disagree. The details are on Telegram."
NOT_READY = "Not able to start. The details are on Telegram."
STOPPED = "Stopped by an error. The details are on Telegram."
EVENING = "Writing the evening report and review"


def _post(url, apikey, body, timeout):     # tests replace this
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), method="POST",
                                 headers={"apikey": apikey, "Content-Type": "application/json",
                                          "User-Agent": "trading-status"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode("utf-8", "replace")
    return json.loads(raw) if raw.strip() else {}


def address(environ=None, names=SERVE_ENV):
    """(url, apikey, agent, key), or four Nones unless all are set and the address is https."""
    env = environ if environ is not None else os.environ
    got = tuple((env.get(n) or "").strip() for n in names)
    return got if all(got) and got[0].startswith("https://") else (None, None, None, None)


def from_env_file(path, names=ENV):
    """The four lines from trader/.env as a dict (read as text, never run)."""
    out = {}
    try:
        with open(path) as fh:
            for line in fh:
                line = line.strip()
                if line.startswith("export "):
                    line = line[7:].strip()
                k, eq, v = line.partition("=")
                if eq and k.strip() in names:
                    out[k.strip()] = v.strip().strip("\"'")
    except OSError:
        pass
    return out


def status_at(uk, ny, trading_day, day_done):
    """(state, activity) by the clock alone. `uk` and `ny` are the same moment in UK and New York time;
    `day_done` is true once the evening report has gone. General words only: never money."""
    if not trading_day:
        return "asleep", "The US market is closed today. Still answering the phone."
    uk_t, ny_t = uk.hour * 60 + uk.minute, ny.hour * 60 + ny.minute
    if 6 * 60 <= uk_t < 7 * 60 + 30:
        return "working", "Reviewing the overnight news"
    if 7 * 60 + 30 <= uk_t < 7 * 60 + 45:
        return "working", "Writing the morning briefing"
    if 8 * 60 + 30 <= ny_t < 9 * 60 + 30:
        return "working", "Checking the news before the US market opens"
    if ny_t >= 9 * 60 + 30 and not day_done:
        return "working", "Watching my holdings while the US market is open"
    if day_done:
        if uk.weekday() == 4:                    # Friday evening: the next run is Monday's
            return "asleep", "Finished for today. Back Monday for the 06:00 news review."
        return "asleep", "Finished for today. Back for the 06:00 news review."
    return "asleep", "Waiting for the US market to open. Still answering the phone."


def _first(reply):
    """Supabase gives the function's answer as an object, or as a list with one row."""
    if isinstance(reply, list):
        reply = reply[0] if reply else {}
    return reply if isinstance(reply, dict) else {}


class Reporter:
    def __init__(self, url, apikey, agent, key, clock=time.time, log=None):
        self.url, self.apikey, self.agent, self.key, self.clock = url, apikey, agent, key, clock
        self.log = log or (lambda text: None)
        self.at = None              # when the last report was started
        self.last = None            # (state, activity) of that report
        self.ask = None             # the id of the sell request shown on the island, if any
        self.qid = None             # HexWorld's own id for that question
        self.skip = None            # a request whose answer could not be acted on: left to Telegram
        self.down_until = 0
        self.fails = 0
        self.said_ok = False
        self._busy = threading.Lock()

    @property
    def on(self):
        return bool(self.url and self.apikey and self.agent and self.key)

    def due(self):
        return self.on and (self.at is None or self.clock() - self.at >= EVERY)

    def _call(self, name, body, timeout=TIMEOUT):
        """One call. The reply as a dict, or None on any failure. Never raises, never shows the key."""
        try:
            reply = _first(_post("%s/rest/v1/rpc/%s" % (self.url.rstrip("/"), name), self.apikey,
                                 dict(body, p_key=self.key, p_agent=self.agent), timeout))
            ok, why = True, ""
        except Exception as e:                       # only the kind of failure
            ok, reply = False, None
            why = getattr(e, "code", None) and "HTTP %s" % e.code or type(e).__name__
        if ok:
            if self.fails or not self.said_ok:
                self.log("hexworld: status reported%s" % (" again" if self.fails else ""))
            self.fails, self.said_ok = 0, True
        else:
            self.fails += 1
            self.down_until = self.clock() + BACKOFF
            if self.fails == 1:
                self.log("hexworld: not reached (%s); carrying on, trying again later" % why)
        return reply

    def report(self, state, activity, question=None, minutes=PROMISE, wait=False):
        """Report a status. In the background, unless `wait` (then the reply, a dict, comes back).
        Returns None when off, in the minute after a failure, or on failure; "busy" when one is in flight."""
        if not self.on or state not in STATES or self.clock() < self.down_until:
            return None
        body = {"p_state": state, "p_activity": str(activity or "")[:200],
                "p_question": str(question)[:400] if question and state == "needs_you" else None,
                "p_next_check_in_minutes": int(minutes), "p_schedule": SCHEDULE}
        if wait:
            reply = self._call("hexworld_report", body)
            if reply is not None:
                self.at, self.last = self.clock(), (state, activity)
            return reply
        if not self._busy.acquire(blocking=False):
            return "busy"
        self.at, self.last = self.clock(), (state, activity)

        def run():
            try:
                if self._call("hexworld_report", body) is None:
                    self.at = None               # tried again once the minute is up
            finally:
                self._busy.release()
        try:
            threading.Thread(target=run, name="hexworld", daemon=True).start()
        except Exception:
            self._busy.release()
            self.at = None
            return None
        return "started"

    def check(self, minutes=PROMISE):
        """The owner's answer, if any: {"question_id", "question", "answer", "answered_at"}, or None."""
        if not self.on or self.clock() < self.down_until:
            return None
        return self._call("hexworld_check_answer", {"p_next_check_in_minutes": int(minutes)})


# ---------------------------------------------------------------- by hand

def _clock_status():
    """The status by this Mac's clock (UK time) alone, for `show`, `now` and the end of `test`."""
    here = os.path.dirname(os.path.abspath(__file__))
    sys.path.insert(0, os.path.join(os.path.dirname(here), "trader-alerts"))
    import alerts
    utc = datetime.datetime.utcnow()
    ny = alerts.to_eastern(utc)
    trading = bool(alerts.trading_day(ny.date())[0])
    closes = (alerts.market_status(utc) or {}).get("closes") or "16:00"
    h, m = [int(x) for x in closes.split(":")[:2]]
    return status_at(datetime.datetime.now(), ny, trading, (ny.hour, ny.minute) >= (h, m))


def _reporter(state_dir):
    env = from_env_file(os.path.join(state_dir, ".env"))
    return Reporter(*address(env, ENV), log=lambda text: print("  " + text))


def _step(n, words, reply):
    print("%d. %s: %s" % (n, words, "sent" if reply is not None else "NOT sent (HexWorld was not reached)"))


def test(state_dir, pause=15, wait_minutes=10, sleep=time.sleep):
    """Step the island through its states. No trading code is touched."""
    r = _reporter(state_dir)
    if not r.on:
        print("The four HEXWORLD_ lines are not all in trader/.env: nothing sent.")
        return 2
    print("Open https://harry-hexworld.netlify.app and watch the Trading Agent's island.\n")
    _step(1, "Working", r.report("working", "Test: pretending to work", minutes=5, wait=True))
    sleep(pause)
    _step(2, "Asleep", r.report("asleep", "Test: pretending to sleep", minutes=5, wait=True))
    sleep(pause)
    question = "This is only a test. Press Approve or Reject: nothing is bought or sold."
    reply = r.report("needs_you", "Test: waiting for your answer", question=question, minutes=5, wait=True)
    _step(3, "Needs you, with a test question", reply)
    qid = (reply or {}).get("question_id")
    chose = None
    if qid:
        print("   Press Approve or Reject on the island (waiting up to %d minutes)..." % wait_minutes)
        for _ in range(wait_minutes * 6):
            sleep(10)
            a = r.check(minutes=5) or {}
            if a.get("question_id") == qid and a.get("answer"):
                chose = a["answer"]
                break
        print("   You chose: %s" % (chose.upper() if chose else "nothing (timed out)"))
    else:
        print("   No question id came back, so I cannot wait for an answer.")
    sleep(pause)
    _step(4, "Needs you, no question (HELP!)", r.report("needs_you", "Test: pretending something went wrong",
                                                        minutes=5, wait=True))
    sleep(pause)
    state, activity = _clock_status()
    _step(5, "Back to the real status (%s: %s)" % (state, activity), r.report(state, activity, wait=True))
    return 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    state_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "trader")
    if argv[:1] == ["show"]:
        print("connection details in trader/.env: %s" % ("set" if _reporter(state_dir).on else "not all set"))
        print("status by the clock now: %s: %s" % _clock_status())
        return 0
    if argv[:1] == ["test"]:
        return test(state_dir)
    if argv[:1] == ["test-scout"]:               # the News Scout's own test (news_scout.py): no question
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import news_scout
        return news_scout.test(state_dir)
    if argv[:1] == ["now"]:
        r = _reporter(state_dir)
        state, activity = _clock_status()
        minutes = int(argv[1]) if len(argv) > 1 else PROMISE
        ok = r.report(state, activity, minutes=minutes, wait=True) is not None
        print("%s: %s (next check-in within %d minutes): %s" % (state, activity, minutes, "sent" if ok else "NOT sent"))
        return 0 if ok else 1
    print(__doc__.strip())
    return 2


if __name__ == "__main__":
    sys.exit(main())
