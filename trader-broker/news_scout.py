#!/usr/bin/env python3
"""The News Scout's status on HexWorld, the owner's private dashboard (6 Dec 2026). STATUS ONLY.

The News Scout is the second robot on the island. It stands for the news runs (news_ideas.py: the 06:00 UK
main review, the 08:30 New York update, the Sunday 19:00 UK weekend review). Each run reports for it:

  - at the start: "working", with what it is reading
  - at the end: "working", with "found a story and passed it on" or "nothing new", and when the next check is
  - a run that failed or crashed: "needs_you" with NO question (the island shows HELP!)

It never reports "asleep": the News Scout has no asleep look. Every report promises when the next one is due
(the next scheduled run, plus that run's time limit, plus 10 minutes), so a missed or crashed run greys the
robot out, and a night, a weekend or a US holiday does not.

It adds no question, no phone message and no decision: it only reads what the news run wrote down
(today.json, weekend.json), after the run has finished. General words only: never a company, a ticker or money.

The connection is the Trading Agent's (trader-broker/hexworld.py: the same address, public key, secret key
and `hexworld_report` call); only the agent id differs (`news-scout`).
  - run-news.sh reads the HEXWORLD_URL, HEXWORLD_API_KEY and HEXWORLD_AGENT_KEY lines from trader/.env and
    hands them over as NEWS_SCOUT_HEXWORLD_*. A run the always-on autopilot starts (one the Mac slept through)
    uses the autopilot's own AUTOPILOT_HEXWORLD_* names. So a terminal or a test run never reports.
  - HexWorld can never break a news run: every call has a 5-second limit and fails quietly (one line in the
    news log). The key is never printed or logged, and the Claude run never gets it (CLAUDE_ENV).

By hand:
    python3 trader-broker/news_scout.py show    the next check and what would be promised (sends nothing)
    python3 trader-broker/news_scout.py now     report the waiting status once, with the real promise
    python3 trader-broker/news_scout.py test    working, HELP!, working, 15 seconds apart, then the real
                                                status. No news run and no trading code is involved.
                                                (the same as: python3 trader-broker/hexworld.py test-scout)
"""
import datetime
import importlib.util
import json
import math
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT = "news-scout"
ENV = ("HEXWORLD_URL", "HEXWORLD_API_KEY", "HEXWORLD_AGENT_KEY")                 # the lines in trader/.env
SCOUT_ENV = tuple("NEWS_SCOUT_" + n for n in ENV)                                # what run-news.sh hands over
SERVE_ENV = tuple("AUTOPILOT_" + n for n in ENV)                                 # a run the autopilot started
WEEKEND = "weekend"
WEEKEND_AT = (19, 0)        # Sundays, UK time (the launchd job news-weekend)
SLACK = 10                  # minutes added to every promise
NET_WAIT = 10               # minutes a run may wait for the internet before it starts
LIMITS = {"timeout_min": 25, "update_timeout_min": 15, "kronos_minutes": 10, "main_at": "06:00", "update_at": "08:30"}
SCHEDULE = ("Weekdays (UK time): the main news review at 06:00 and a shorter update at 08:30 New York time "
            "(13:30 UK most of the year, 12:30 for a few weeks in spring and autumn). Sundays: the weekend "
            "review at 19:00. No checks on US market holidays.")
START = {"main": "Reading the overnight news and company results",
         "update": "Checking what is new before the US market opens, and the news on current holdings",
         WEEKEND: "Reading the weekend's news"}
FOUND_ONE = "Found a story and passed it to the Trading Agent"
FOUND_MORE = "Found stories and passed them to the Trading Agent"
NOTHING = "Nothing new"
NOT_DUE = "Nothing due right now"
WAITING = "Waiting for the next news check"
SKIPPED = "Skipped a check that could not finish in time"
FAILED = "The news check did not finish. The details are on Telegram."
FAILED_WEEKEND = "The Sunday news review did not finish. The details are in the news log on the Mac."
CRASHED = "The news check stopped with an error. The details are in the news log on the Mac."
DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def _utcnow():
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None, microsecond=0)


def _mod(folder, name):
    key = "_scout_" + name
    if key in sys.modules:
        return sys.modules[key]
    spec = importlib.util.spec_from_file_location(key, os.path.join(os.path.dirname(HERE), folder, name + ".py"))
    m = importlib.util.module_from_spec(spec)
    sys.modules[key] = m
    spec.loader.exec_module(m)
    return m


def _hexworld():
    return _mod("trader-broker", "hexworld")


def _alerts():
    return _mod("trader-alerts", "alerts")


# ---------------------------------------------------------------- UK time, and when the next check is

def _last_sunday(y, m):
    d = (datetime.date(y + 1, 1, 1) if m == 12 else datetime.date(y, m + 1, 1)) - datetime.timedelta(days=1)
    return d - datetime.timedelta(days=(d.weekday() + 1) % 7)


def _uk_offset(utc):
    start = datetime.datetime.combine(_last_sunday(utc.year, 3), datetime.time(1, 0))
    end = datetime.datetime.combine(_last_sunday(utc.year, 10), datetime.time(1, 0))
    return 1 if start <= utc < end else 0


def to_uk(utc):
    """Naive UTC -> naive UK time (worked out here, not from the Mac's clock)."""
    return utc + datetime.timedelta(hours=_uk_offset(utc))


def uk_to_utc(local):
    for off in (1, 0):
        utc = local - datetime.timedelta(hours=off)
        if _uk_offset(utc) == off:
            return utc
    return local


def _hm(text):
    h, m = str(text).split(":")
    return int(h), int(m)


def limit(kind, s):
    """A run's own time limit in minutes."""
    return int(s.get("update_timeout_min" if kind == "update" else "timeout_min") or LIMITS["timeout_min"])


def next_check(now_utc, s=None):
    """(when in naive UTC, kind) of the next scheduled news run after now: the 06:00 UK main review and the
    08:30 New York update on a US trading day, the 19:00 UK weekend review on a Sunday."""
    s = dict(LIMITS, **(s or {}))
    A = _alerts()
    today = to_uk(now_utc).date()
    runs = []
    for i in range(0, 12):
        d = today + datetime.timedelta(days=i)
        if A.trading_day(d)[0]:
            runs.append((uk_to_utc(datetime.datetime.combine(d, datetime.time(*_hm(s["main_at"])))), "main"))
            runs.append((A.eastern_to_utc(datetime.datetime.combine(d, datetime.time(*_hm(s["update_at"])))), "update"))
        if d.weekday() == 6:
            runs.append((uk_to_utc(datetime.datetime.combine(d, datetime.time(*WEEKEND_AT))), WEEKEND))
    later = sorted(r for r in runs if r[0] > now_utc + datetime.timedelta(seconds=60))
    return later[0]


def when_words(now_utc, at_utc):
    """"at 13:30", "tomorrow at 06:00" or "Monday at 06:00" (UK time)."""
    now, at = to_uk(now_utc), to_uk(at_utc)
    days = (at.date() - now.date()).days
    day = "" if days == 0 else "tomorrow " if days == 1 else DAYS[at.weekday()] + " "
    return "%sat %s" % (day, at.strftime("%H:%M"))


def promise_until_next(now_utc, s=None):
    """(minutes, words) after a run: the next run's start, its time limit and the slack."""
    s = dict(LIMITS, **(s or {}))
    at, kind = next_check(now_utc, s)
    minutes = int(math.ceil((at - now_utc).total_seconds() / 60.0)) + limit(kind, s) + SLACK
    return minutes, "Next check %s" % when_words(now_utc, at)


def promise_for_run(kind, s=None):
    """Minutes a run that is starting now may take before its closing report."""
    s = dict(LIMITS, **(s or {}))
    return NET_WAIT + limit(kind, s) + int(s.get("kronos_minutes") or 0) + SLACK


# ---------------------------------------------------------------- the reporter

def address(environ=None):
    """(url, public key, secret key) from the names run-news.sh or the autopilot hands over, else Nones."""
    env = os.environ if environ is None else environ
    for names in (SCOUT_ENV, SERVE_ENV):
        got = tuple((env.get(n) or "").strip() for n in names)
        if all(got) and got[0].startswith("https://"):
            return got
    return None, None, None


def reporter(environ=None, log=None):
    """A hexworld.Reporter for the News Scout, or None when the connection details are not here."""
    url, apikey, key = address(environ)
    if not url:
        return None
    return _hexworld().Reporter(url, apikey, AGENT, key,
                                log=log or (lambda text: print("news scout: " + text, flush=True)))


def send(r, state, activity, minutes):
    """One report, waited for (5 seconds at most). True when it got through. Never raises."""
    try:
        if r is None or state not in ("working", "needs_you"):          # the News Scout is never "asleep"
            return False
        body = {"p_state": state, "p_activity": str(activity or "")[:200], "p_question": None,
                "p_next_check_in_minutes": max(1, int(minutes)), "p_schedule": SCHEDULE}
        return r._call("hexworld_report", body) is not None
    except Exception:
        return False


# ---------------------------------------------------------------- around one news run

def _args(args):
    """(kind, state_dir, force) from a `run` command line, or None when it is another command."""
    if "run" not in args:
        return None
    kind, sd = "main", "trader"
    for i, a in enumerate(args):
        if a == "--kind" and i + 1 < len(args):
            kind = args[i + 1]
        elif a.startswith("--kind="):
            kind = a.split("=", 1)[1]
        elif a == "--state-dir" and i + 1 < len(args):
            sd = args[i + 1]
        elif a.startswith("--state-dir="):
            sd = a.split("=", 1)[1]
    return kind, sd, "--force" in args


def _settings(N, sd):
    try:
        with open(os.path.join(sd, "config.json")) as fh:
            return N.settings(json.load(fh) or {})
    except Exception:
        return dict(LIMITS)


def _record(N, sd, kind):
    """(this kind's run record, the document it is in), as the news run wrote them. Read only."""
    try:
        if kind == WEEKEND:
            doc = N.read_weekend(sd) or {}
            return {k: doc.get(k) for k in ("for_day", "status", "started", "at")}, doc
        doc = N._read(N.today_path(sd), {}) or {}
        return dict(((doc.get("runs") or {}).get(kind) or {}), day=doc.get("day")), doc
    except Exception:
        return {}, {}


def _due(N, sd, kind, s, force, now_utc):
    """Will this start really ask Claude? (Not the early 12:30 start, a holiday, or a run already done.)"""
    try:
        if not s.get("enabled", True):
            return False
        trading = N._drift().is_trading_day(N._ny(now_utc).date())
        if kind == WEEKEND:
            return force or not trading
        if force:
            return True
        if not trading or N.timing(kind, s, now_utc)[0] != "ok":
            return False
        doc = N._read(N.today_path(sd), {}) or {}
        return not (doc.get("day") == str(N._ny(now_utc).date()) and N.run_state(doc, kind, s))
    except Exception:
        return True


def passed_on(kind, doc):
    """How many ideas this run passed on (a count only). today.json keeps the passed ideas as rows;
    weekend.json keeps one entry for each."""
    ideas = doc.get("ideas") or []
    if kind == WEEKEND:
        return len(ideas)
    rows = [r for r in ideas if isinstance(r, dict) and r.get("verdict", "passed") == "passed"]
    if kind == "update":
        return sum(1 for r in rows if r.get("state") in ("kept", "new"))
    return sum(1 for r in rows if r.get("from", "main") == "main")


def outcome(kind, before, after, doc, code=0, crashed=False):
    """(state, words) for the closing report, from what the run wrote down."""
    if crashed:
        return "needs_you", CRASHED
    changed = after != before
    if code or (changed and after.get("status") == "failed"):
        return "needs_you", FAILED_WEEKEND if kind == WEEKEND else FAILED
    if not changed or after.get("status") not in ("ok", "skipped"):
        return "working", NOT_DUE
    if after.get("status") == "skipped":
        return "working", SKIPPED
    n = passed_on(kind, doc)
    return "working", FOUND_MORE if n > 1 else FOUND_ONE if n == 1 else NOTHING


def around(N, inner, argv=None, environ=None, now=None):
    """Run the news command `inner(argv, environ)` with the News Scout's reports around a `run`.
    N is the news_ideas module (read only). Whatever HexWorld does, the run's own result is returned."""
    now = now or (lambda: _utcnow())
    job = None
    try:
        got = _args(list(sys.argv[1:] if argv is None else argv))
        r = reporter(environ) if got else None
        if r is not None:
            kind, sd, force = got
            s = _settings(N, sd)
            job = {"r": r, "kind": kind, "sd": sd, "s": s, "before": _record(N, sd, kind)[0]}
            if _due(N, sd, kind, s, force, now()):
                send(r, "working", START.get(kind, START["main"]), promise_for_run(kind, s))
    except Exception:
        job = None

    def close(code=0, crashed=False):
        if not job:
            return
        try:
            after, doc = _record(N, job["sd"], job["kind"])
            state, words = outcome(job["kind"], job["before"], after, doc, code, crashed)
            minutes, nxt = promise_until_next(now(), job["s"])
            send(job["r"], state, words if state == "needs_you" else "%s. %s" % (words, nxt), minutes)
        except Exception:
            pass

    try:
        code = inner(argv, environ)
    except SystemExit as e:
        close(code=e.code if isinstance(e.code, int) else 1 if e.code else 0)
        raise
    except BaseException:
        close(crashed=True)
        raise
    close(code=code or 0)
    return code


# ---------------------------------------------------------------- by hand

def _by_hand(state_dir):
    env = _hexworld().from_env_file(os.path.join(state_dir, ".env"), ENV)
    return reporter({"NEWS_SCOUT_" + k: v for k, v in env.items()}, log=lambda text: print("  " + text))


def _step(n, words, ok):
    print("%d. %s: %s" % (n, words, "sent" if ok else "NOT sent (HexWorld was not reached)"), flush=True)


def test(state_dir, pause=15, sleep=time.sleep, now=None):
    """Step the News Scout through working, HELP!, working, then leave the real status. No news run."""
    now = now or (lambda: _utcnow())
    r = _by_hand(state_dir)
    if r is None:
        print("The HEXWORLD_ lines are not all in trader/.env: nothing sent.")
        return 2
    print("Open https://harry-hexworld.netlify.app and watch the News Scout (the orange robot).\n", flush=True)
    _step(1, "Working", send(r, "working", "Test: pretending to read the news", 5))
    sleep(pause)
    _step(2, "Needs you, no question (HELP!)", send(r, "needs_you", "Test: pretending something went wrong", 5))
    sleep(pause)
    _step(3, "Working again", send(r, "working", "Test: back to reading the news", 5))
    sleep(pause)
    minutes, nxt = promise_until_next(now())
    words = "%s. %s" % (WAITING, nxt)
    _step(4, "The real status (%s; next report within %d minutes)" % (words, minutes), send(r, "working", words, minutes))
    return 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    state_dir = os.path.join(os.path.dirname(HERE), "trader")
    now = _utcnow()
    if argv[:1] in (["show"], ["now"]):
        minutes, nxt = promise_until_next(now)
        words = "%s. %s" % (WAITING, nxt)
        r = _by_hand(state_dir)
        if argv[0] == "show":
            print("connection details in trader/.env: %s" % ("set" if r is not None else "not all set"))
            print("would report: working: %s (next report within %d minutes)" % (words, minutes))
            return 0
        ok = send(r, "working", words, minutes)
        print("working: %s (next report within %d minutes): %s" % (words, minutes, "sent" if ok else "NOT sent"))
        return 0 if ok else 1
    if argv[:1] == ["test"]:
        return test(state_dir)
    print(__doc__.strip())
    return 2


if __name__ == "__main__":
    sys.exit(main())
