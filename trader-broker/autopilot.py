#!/usr/bin/env python3
"""Autopilot (DEMO ONLY): builds tickets every 15 minutes, asks your phone, places on your tap.

    python3 trader-broker/autopilot.py run       # the trading day (launchd starts it on weekdays)
    python3 trader-broker/autopilot.py cycle     # one scan-to-ticket cycle now, and wait for your tap
    python3 trader-broker/autopilot.py summary   # send today's summary to your phone now
    python3 trader-broker/autopilot.py status    # what it has done today

Each cycle, during the regular session and inside your entry window, runs the same
steps you would: scanner (orb, allowed_tickers only) -> entry -> exit plan -> Time
Machine -> trader-budget -> trader-risk. A ticket that passes all of them goes to your
phone with Approve and Reject buttons. Nothing is placed without your Approve, and a
ticket expires after 10 minutes.

Your Approve does not skip a check: it fetches a fresh quote, refuses if the price
has run more than max_chase_r past the entry, runs trader-risk again, and then
calls the same t212.py place code your typed yes uses, on the DEMO account only.
There is no live path here: T212_ENV=live makes it refuse to start.

It also sends fills and exits (from the positions it watches each minute) and a
daily summary after the close. Guard alerts come from t212.py guard itself.

With "auto_buy": true (demo only) there is no Approve step: a ticket that passes every
check is placed at once, after the same checks an Approve runs, and the phone is told
what was bought (or why a passing ticket was not placed). Live has no automatic buying.
After the 15:50 end-of-day close it sends the closing report (trader-broker/report.py).

Config (trader/config.json), all optional except allowed_tickers:
    "allowed_tickers": ["AAPL", ...]      required: the autopilot never scans anything else, unless
                                          "universe" is on (demo): then the filtered universe from
                                          trader-scanner/universe.py replaces it, rebuilt weekly here
    "autopilot": {"every_minutes": 15, "expire_minutes": 10, "max_chase_r": 0.5,
                  "min_edge": 0.0, "max_tickets_per_day": 10, "auto_buy": false}

From your phone: /pause stops new tickets, /resume starts them again, /status.
Education and tooling, not financial advice.
"""

import argparse
import datetime
import hmac
import importlib.util
import io
import json
import os
import re
import secrets as _rand
import signal
import subprocess
import sys
import time
from contextlib import redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
AUTOPILOT_ENV = "demo"           # the one account this ever places on
DEFAULTS = {"every_minutes": 15, "expire_minutes": 10, "max_chase_r": 0.5, "min_edge": 0.0,
            "max_tickets_per_day": 10, "min_net_r": 0.0}
FLAGS = {"auto_buy": False,      # true: a ticket that passes every check is placed without a tap (demo only)
         "evidence_mode": False,  # true: the demo forward test (trader-broker/evidence.py); live refuses it
         "intraday_enabled": False}  # true: the ORB day-trading scan runs. Off unless set (since 17 Nov 2026), so an
                                     # old config without the key never switches day trading back on
                                     # (t212.intraday_on: with it off the guard keeps day trades too)
POSITIONS_EVERY = 60             # seconds between fill and exit checks
POLL_WAIT = 20                   # seconds a phone poll waits for a tap
BRIEFING_CATCHUP = (7, 45)       # UK time on the Mac: from then until the open a missed briefing is run again
REPORT_AFTER = 5                 # minutes after the end-of-day close (15:50 New York) the closing report goes
EOD_DEFAULT = "15:50"
DRIFT_SCAN_AT = "15:35"          # New York: the drift shadow scan, after the last entry cycle, before the report
STEP_TIMEOUT = 900
NOT_COUNTED = ("refused", "no cash")   # tickets that never became a buy do not count toward max_tickets_per_day
MIN_FREE_GBP = 1.0               # after a cash skip today, a scan builds nothing while less than this is free


class PilotError(Exception):
    pass


def _load(folder, name):
    path = os.path.join(ROOT, folder, name + ".py")
    spec = importlib.util.spec_from_file_location("autopilot_" + name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


t212 = _load("trader-broker", "t212")
phone_mod = t212.phone_module()
M = phone_mod.messages()          # every word sent to the phone (trader-broker/messages.py)
net = t212.net_module()
evidence = _load("trader-broker", "evidence")
allocation = _load("trader-broker", "allocation")
heartbeat = _load("trader-broker", "heartbeat")
wallpaper = _load("trader-broker", "wallpaper")
hexworld = _load("trader-broker", "hexworld")
KRONOS_BUDGET = 9 * 60          # seconds of Kronos shadow verdicts a cycle at most (it never blocks a trade)
KRONOS_NEEDS = 300              # one verdict takes about this long on this Mac: none starts with less time left
tk = t212.ticket_module()
universe = t212.universe_module()
_MODS = {}


def report_mod():
    """trader-broker/report.py, wired to the modules this process already loaded."""
    r = mod("trader-broker", "report")
    r.t212, r.tk = t212, tk
    return r


def mod(folder, name):
    if name not in _MODS:
        _MODS[name] = _load(folder, name)
    return _MODS[name]


# ---------------------------------------------------------------- seams the tests replace

def _now():
    return time.time()


def _spawn(cmd, out):
    """Start a program in the background, not waited for (the tests replace this)."""
    subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, cwd=ROOT,
                     start_new_session=True)


def _sleep(s):
    time.sleep(s)


def _local(ts):
    """The Mac's own clock (UK time). Tests replace this."""
    return datetime.datetime.fromtimestamp(ts)


def _spawn(args, log_path):
    """Start a process in the background, its output appended to a log. Tests replace this."""
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    with open(log_path, "a") as fh:
        subprocess.Popen(list(args), cwd=ROOT, stdout=fh, stderr=fh, start_new_session=True)


def _run(args, timeout=STEP_TIMEOUT):
    """One pipeline step as its own process, from the repo root. Returns (code, stdout, stderr)."""
    try:
        p = subprocess.run([sys.executable] + list(args), cwd=ROOT, capture_output=True, text=True,
                           timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "timed out after %ds" % timeout


def _utc():
    return datetime.datetime.fromtimestamp(_now(), datetime.timezone.utc).replace(tzinfo=None, microsecond=0)


def _ny():
    return tk.to_eastern(_utc())


def _hm(text, default):
    m = re.match(r"^(\d{1,2}):(\d{2})$", str(text or default).strip())
    if not m:
        m = re.match(r"^(\d{1,2}):(\d{2})$", default)
    return int(m.group(1)), int(m.group(2))


def _uk(ts):
    """A time as your Mac shows it (you set the Mac to UK time)."""
    return datetime.datetime.fromtimestamp(ts).strftime("%H:%M")


def _gbp(x):
    return "£{:,.2f}".format(x) if x is not None else "?"


# ---------------------------------------------------------------- settings

def settings(cfg):
    s = dict(DEFAULTS)
    s.update({k: v for k, v in (cfg.get("autopilot") or {}).items() if k in DEFAULTS})
    for k, default in FLAGS.items():
        v = (cfg.get("autopilot") or {}).get(k, default)
        if not isinstance(v, bool):
            raise PilotError("autopilot.%s must be true or false" % k)
        s[k] = v
    for k in DEFAULTS:
        if k in FLAGS:
            continue
        try:
            s[k] = float(s[k])
        except (TypeError, ValueError):
            raise PilotError("autopilot.%s must be a number" % k)
    if not 5 <= s["every_minutes"] <= 120:
        raise PilotError("autopilot.every_minutes must be 5 to 120")
    if not 1 <= s["expire_minutes"] <= 30:
        raise PilotError("autopilot.expire_minutes must be 1 to 30")
    if s["expire_minutes"] >= s["every_minutes"]:
        raise PilotError("autopilot.expire_minutes must be shorter than every_minutes, so a ticket is answered "
                         "or gone before the next cycle")
    if not 0 <= s["max_chase_r"] <= 2:
        raise PilotError("autopilot.max_chase_r must be 0 to 2")
    if not -1 <= s["min_net_r"] <= 2:
        raise PilotError("autopilot.min_net_r must be -1 to 2 (R after costs)")
    return s


KEEP_AWAKE_LABEL = "com.daytraderskill.caffeinate"
GUARD_LABEL = "com.daytraderskill.t212-guard"
AUTOPILOT_LABEL = "com.daytraderskill.autopilot"


def _launchd(label):
    """{"loaded", "running", "pid", "out"} for one of this user's launchd jobs."""
    try:
        p = subprocess.run(["/bin/launchctl", "print", "gui/%d/%s" % (os.getuid(), label)],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as e:
        return {"loaded": False, "running": False, "pid": None, "out": "", "error": str(e)}
    if p.returncode != 0:
        return {"loaded": False, "running": False, "pid": None, "out": p.stdout}
    pid = re.search(r"^\s*pid = (\d+)", p.stdout, re.M)
    return {"loaded": True, "running": bool(re.search(r"^\s*state = running", p.stdout, re.M)),
            "pid": pid.group(1) if pid else None, "out": p.stdout}


def _keep_awake():
    """(running, detail): is the launchd job that runs `caffeinate -s` up?"""
    j = _launchd(KEEP_AWAKE_LABEL)
    if j.get("error"):
        return False, "could not ask launchd (%s)" % j["error"]
    if not j["loaded"]:
        return False, "the %s launchd job is not loaded" % KEEP_AWAKE_LABEL
    if j["running"] and "caffeinate" in j["out"] and "-s" in j["out"]:
        return True, "caffeinate -s is running (pid %s)" % (j["pid"] or "?")
    return False, "the %s job is loaded but not running" % KEEP_AWAKE_LABEL


def _guard_state(state_dir):
    """(running, line) about the stop guard: its launchd job and its last check in trader/logs/guard.log."""
    j = _launchd(GUARD_LABEL)
    last = None
    try:
        with open(os.path.join(state_dir, "logs", "guard.log"), encoding="utf-8") as fh:
            for line in fh:
                m = re.match(r"^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2}):\d{2}[-+]\d{2}:\d{2}  stop guard", line)
                if m:
                    last = "%s %s New York" % m.groups()
    except OSError:
        pass
    if j["running"]:
        return True, "running (pid %s)%s" % (j["pid"] or "?", "; last check %s" % last if last else "; no check yet today")
    return False, "!!! NOT RUNNING (%s): stops are not being checked !!!" % ("not loaded" if not j["loaded"] else "loaded, stopped")


def _on_mains():
    """(on_mains, detail) from pmset: caffeinate -s only holds the Mac awake on mains power."""
    try:
        out = subprocess.run(["/usr/bin/pmset", "-g", "batt"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return True, "power source unknown"
    if "AC Power" in out:
        return True, "on mains power"
    if "Battery Power" in out:
        return False, "ON BATTERY: caffeinate -s does not stop sleep on battery; plug the Mac in"
    return True, "power source unknown"


def check_ready(cfg, client_env, phone):
    """Every reason the autopilot will not start. Empty means ready."""
    problems = []
    if client_env != AUTOPILOT_ENV:
        problems.append("it runs on the demo account only (T212_ENV is %s)" % client_env)
    if cfg.get("paper") is not True:
        problems.append("trader/config.json must have \"paper\": true")
    if cfg.get("live_enabled"):
        problems.append("trader/config.json has \"live_enabled\": true; the autopilot is demo only")
    if not t212.allowed_tickers(cfg):
        problems.append("trader/config.json has no allowed_tickers list: add the tickers it may scan")
    if cfg.get("require_stop", True) is not True:
        problems.append("\"require_stop\" must stay true")
    try:
        evidence.require_demo(cfg, client_env)
        if evidence.on(cfg):
            evidence.settings(cfg)
            if (cfg.get("autopilot") or {}).get("auto_buy") is not True:
                problems.append("evidence mode needs autopilot.auto_buy true, so passing trades are placed")
    except evidence.EvidenceError as e:
        problems.append(str(e))
    if (cfg.get("autopilot") or {}).get("auto_buy") is True and client_env != AUTOPILOT_ENV:
        problems.append("autopilot.auto_buy works on the demo account only; there is no live automatic buying")
    awake, why = _keep_awake()
    if not awake:
        problems.append("the Mac may sleep: %s. Load it with: launchctl bootstrap gui/$(id -u) "
                        "~/Library/LaunchAgents/%s.plist" % (why, KEEP_AWAKE_LABEL))
    if phone is None:
        problems.append("no phone paired: set TELEGRAM_BOT_TOKEN, then run python3 trader-broker/phone.py setup")
    try:
        settings(cfg)
    except PilotError as e:
        problems.append(str(e))
    return problems


# ---------------------------------------------------------------- the pilot

class Pilot(object):
    def __init__(self, client, phone, state_dir, out=None):
        if client.env != AUTOPILOT_ENV:
            raise PilotError("the autopilot is demo only; refusing the %s account" % client.env)
        self.client, self.phone, self.sd = client, phone, os.path.abspath(state_dir)
        self.out = out or (lambda text: (sys.stdout.write(text + "\n"), sys.stdout.flush()))
        self.path = os.path.join(self.sd, "state", "autopilot.json")
        self.cfg = self.read_cfg()
        self.s = settings(self.cfg)
        self.state = self._load_state()
        self.hb = heartbeat.Heartbeat(None)     # main() gives serve the outside check's address (HEALTHCHECK_URL)
        self.wp = wallpaper.Reporter(None, None)   # main() gives serve the wallpaper address and key (.env)
        self.hx = hexworld.Reporter(None, None, None, None)   # main() gives serve HexWorld's details (.env)
        M.use(self.sd)

    # ------------------------------------------------------------ files

    def p(self, *parts):
        return os.path.join(self.sd, *parts)

    def read_cfg(self):
        """The config, with allowed_tickers replaced by the filtered universe when it is on (demo only).
        Never written back: config.json keeps your own allowed_tickers as the fallback."""
        try:
            cfg = tk.read_config(self.p("config.json"))
        except tk.TicketError as e:
            raise PilotError(str(e))
        try:
            cfg, self.universe = universe.apply(cfg, self.sd)
        except universe.UniverseError as e:
            self.universe = {"active": False, "why": str(e)}
        return cfg

    def _load_state(self):
        st = t212._read_json(self.path, {}) or {}
        today = _ny().date().isoformat()
        if st.get("day") != today:
            st = {"day": today, "tickets": [], "tried": {}, "events": [], "paused": bool(st.get("paused")),
                  "positions": st.get("positions") or {}, "start_value": None, "summary_sent": False}
        return st

    def save(self):
        t212._write_json(self.path, self.state)

    def say(self, text):
        self.out("%s  %s" % (_ny().strftime("%H:%M"), text))

    def event(self, text, push=True, phone=None):
        """text goes to the log and today's events, in full; phone (the plain-English message from
        messages.py) goes to the phone. push=False, or phone None with push on: the log text is sent."""
        self.state["events"].append({"at": _ny().strftime("%H:%M"), "text": text})
        self.save()
        self.say(text)
        if push:
            phone_mod.push(self.sd, phone if phone is not None else M.esc(text), phone=self.phone)

    def run(self, args, what):
        code, out, err = _run(args)
        if code not in (0, 1):
            raise PilotError("%s failed (exit %s): %s" % (what, code, (err or out).strip()[-300:]))
        return code, out, err

    def json_of(self, text, what):
        try:
            return json.loads(text)
        except ValueError:
            raise PilotError("%s did not print JSON" % what)

    # ------------------------------------------------------------ the cycle: scan to ticket

    def pending(self):
        return [t for t in self.state["tickets"] if t["status"] in ("pending", "approving")]

    def cycle(self):
        """One pass of the pipeline. Sends at most one ticket. Returns a short line of what happened."""
        self.cfg = self.read_cfg()
        self.s = settings(self.cfg)
        if not self.s["intraday_enabled"]:
            return "day trading is off (autopilot.intraday_enabled is false): no scan"
        if self.state.get("paused"):
            return "paused from your phone: no scan"
        why = self.hold_pause()
        if why:
            return why + ": no scan"
        if self.pending():
            return "a ticket is waiting for your answer: no new scan"
        if self.cap_reached():
            return "%d tickets today, the most autopilot.max_tickets_per_day allows" % len(self.counted())
        allow = t212.allowed_tickers(self.cfg)
        if not allow:
            raise PilotError("no allowed_tickers in trader/config.json")
        cfgp, fx = self.p("config.json"), self.p("fx.json")
        self.fx_fresh()
        held = self.held_symbols()
        # a ticker tried or held today never makes a second ticket today, so it is not scanned again:
        # with a few hundred stocks this keeps each cycle well inside every_minutes
        fresh = sorted(s for s in allow if s not in self.state["tried"] and s not in held)
        if not fresh:
            return "every ticker on the list was tried or is held today: no scan"
        code, out, _ = self.run(["trader-scanner/scan.py", "orb", "--symbols", ",".join(fresh),
                                 "--config", cfgp, "--out", self.p("watchlist.json"), "--quiet", "--json"],
                                "the scanner")
        if code == 1:
            return "scanner: no opening-range breakouts on your list"
        code, out, _ = self.run(["trader-entry/entry.py", "watchlist", "--watchlist", self.p("watchlist.json"),
                                 "--config", cfgp, "--json"], "trader-entry")
        rows = self.json_of(out, "trader-entry") if out.strip() else []
        notes, no_cash = [], []
        for r in rows:
            sym = str(r.get("symbol") or "").upper()
            res = r.get("result") or {}
            if res.get("status") != "triggered":
                continue
            if sym not in allow:
                notes.append("%s not on allowed_tickers" % sym)
                continue
            if sym in self.state["tried"]:
                continue
            if self.out_of_time():
                notes.append("time: the rest wait for the next cycle (75%% of %d minutes used)" % self.s["every_minutes"])
                break                              # not marked tried: the next cycle picks them up
            if sym in held:
                self.state["tried"][sym] = "already held"
                continue
            if no_cash:                          # cash ran out in this scan: the rest are not built (nor marked tried)
                no_cash.append(sym)
                continue
            if self.cap_reached():
                notes.append("ticket limit: %d today, the most autopilot.max_tickets_per_day allows" % len(self.counted()))
                break                              # not marked tried
            if self.state.get("cash_short") and not self.cash_free(sym):
                no_cash.append(sym)
                continue
            self.sig = None
            got = self.build(sym, cfgp, fx)
            self.state["tried"][sym] = got if isinstance(got, str) else "passed every check"
            self.save()
            if isinstance(got, str):
                notes.append("%s: %s" % (sym, got))
                self.log_signal(got)
                self.release(sym, "did not pass the checks: %s" % got)
                continue
            full = self.positions_full(sym)
            if full:
                self.state["tried"][sym] = "skipped: %s" % full
                self.save()
                notes.append("%s: skipped, %s" % (sym, full))
                self.log_signal("skipped: %s" % full)
                self.release(sym, "skipped: %s" % full)
                continue
            if self.s["auto_buy"]:
                t = self.auto_buy(got)
                if t["status"] == "no cash":
                    self.state["tried"][sym] = "skipped: no free cash"
                    self.state["cash_short"] = True
                    self.save()
                    self.log_signal("skipped: no free cash", ticket=t["id"])
                    self.alloc_log("skipped", symbol=sym, why="no free cash: %s" % t.get("note", ""))
                    self.release(sym, "skipped: no free cash")
                    no_cash.append(sym)
                    continue
                self.log_signal("traded" if t["status"] == "placed" else "not placed: %s" % t.get("note", t["status"]),
                                ticket=t["id"], **({"pool": t["pool"]} if t.get("pool") else {}))
                if t["status"] not in ("placed", "entry placed, stop not placed", "unclear"):
                    self.release(sym, "not placed: %s" % t.get("note", t["status"]))
                if self.s["evidence_mode"]:
                    notes.append("%s: %s" % (sym, t["status"]))
                    continue                     # evidence mode: every passing signal is placed (limits permitting)
                return "%s: %s" % (sym, t["status"])
            self.log_signal("ticket sent to the phone")
            self.send_ticket(got)
            return "%s: ticket sent to your phone" % sym
        if no_cash:
            notes.append(self.cash_summary(no_cash))
        self.kronos_pass()
        return "no ticket: " + ("; ".join(notes) if notes else "nothing triggered that was not tried today")

    # ------------------------------------------------------------ cash allocation (trader-broker/allocation.py)

    def alloc_on(self):
        return self.client.env == AUTOPILOT_ENV and allocation.active(self.cfg)

    def alloc_log(self, event, **fields):
        if self.alloc_on():
            allocation.log(self.sd, _ny().date().isoformat(), event, **fields)

    def reserved_others(self, sym):
        """GBP reserved today for stocks other than `sym` (0 with allocation off or no plan)."""
        if not self.alloc_on():
            return 0.0
        ny = _ny()
        return allocation.reserved_for_others(self.sd, ny.date().isoformat(), sym, ny.strftime("%H:%M"))

    def pool_of(self, sym):
        """"reserved:SYM" when `sym` has an active reservation now, else "free" (None with allocation off)."""
        if not self.alloc_on():
            return None
        ny = _ny()
        return allocation.pool_of(allocation.refresh(self.sd, ny.date().isoformat(), ny.strftime("%H:%M")), sym)

    def release(self, sym, why):
        if self.alloc_on():
            allocation.settle(self.sd, _ny().date().isoformat(), sym, "released", why)

    def positions_full(self, sym):
        """Why a buy of `sym` must wait (max_open_positions held or waiting to fill), or None."""
        if not self.alloc_on():
            return None
        cap = allocation.settings(self.cfg)["max_open_positions"]
        try:
            held = self.held_symbols()
            for o in self.client.get(t212.ORDERS) or []:
                side = str(o.get("side") or "").upper()
                if side == "BUY" or (not side and (t212._num(o.get("quantity")) or 0) > 0):
                    held.add(str(t212._o_ticker(o) or "").split("_")[0].upper())
            # holdings (drift, news) have their own slots: they never count toward intraday's max_open_positions
            held -= {t.split("_")[0].upper() for t in self.hold_tickers()}
        except t212.T212Error as e:
            self.say("positions count failed (%s): the cash check at placing time decides"
                     % t212.scrub(e, self.client._secrets))
            return None
        held.discard("")
        if sym in held or len(held) < cap:
            return None
        why = "%d positions open or waiting to fill, the most allocation.max_open_positions allows" % len(held)
        self.alloc_log("skipped", symbol=sym, why=why)
        return why

    def counted(self):
        """Tickets that count toward max_tickets_per_day: not the ones refused or skipped for cash."""
        return [t for t in self.state["tickets"] if t.get("status") not in NOT_COUNTED]

    def cap_reached(self):
        return len(self.counted()) >= self.s["max_tickets_per_day"]

    def cash_free(self, sym=None):
        """After a cash skip today: is there cash for a buy again (a stop-out frees it)? A failed read
        says yes, and the check at placing time decides. Reservations for other stocks are not free."""
        try:
            summary = self.client.get(t212.SUMMARY) or {}
            pending = self.client.get(t212.ORDERS) or []
        except t212.T212Error as e:
            self.say("cash check failed (%s): the check at placing time decides" % t212.scrub(e, self.client._secrets))
            return True
        state = t212._read_json(self.p("state", "broker.json"), {}) or {}
        fc = t212.free_cash(summary, pending, self.rate() or 1.0, self.cfg, state, reserved=self.reserved_others(sym))
        if fc["unknown"] or fc["available"] < MIN_FREE_GBP:
            self.say("still no free cash: %s" % t212.no_cash_text(fc))
            return False
        self.state["cash_short"] = False
        self.save()
        return True

    def cash_summary(self, syms):
        """One line per scan for the candidates skipped for cash; to the phone only when it names one not
        reported today (a scan every 15 minutes would otherwise repeat it all day)."""
        line = "%d candidate%s skipped, no free cash (demo): %s" % (len(syms), "" if len(syms) == 1 else "s",
                                                                   ", ".join(syms))
        told = self.state.setdefault("cash_reported", [])
        new = [x for x in syms if x not in told]
        if new:
            told.extend(new)
            self.event(line, phone=M.no_cash(syms))
        else:
            self.say(line + " (already on your phone today)")
        return line

    def out_of_time(self):
        """True once a cycle has used 75 % of every_minutes: with a few hundred stocks the first cycle of the
        day can trigger a hundred signals, and the next cycle must still start on time."""
        started = getattr(self, "cycle_started", None)
        return bool(started) and _now() - started > 0.75 * self.s["every_minutes"] * 60

    def slow_cycle(self, took):
        """Over 80 % of every_minutes: say so on the phone once a day; the next cycle would start late."""
        limit = 0.8 * self.s["every_minutes"] * 60
        if took <= limit or self.state.get("slow_warned"):
            return
        self.state["slow_warned"] = True
        self.save()
        self.say("SLOW CYCLE (demo): one scan took %dm %02ds, over 80%% of the %d-minute gap. Universe: %d stocks. "
                 "Consider raising universe.min_avg_traded_usd." % (
                     took // 60, took % 60, self.s["every_minutes"], len(t212.allowed_tickers(self.cfg) or [])))
        phone_mod.push(self.sd, M.slow_cycle(took // 60, took % 60, self.s["every_minutes"],
                                             len(t212.allowed_tickers(self.cfg) or [])), phone=self.phone)

    def log_signal(self, decision, **extra):
        """Evidence mode: every triggered signal goes in the log, traded or not."""
        if not self.s["evidence_mode"] or not getattr(self, "sig", None):
            return
        rec = dict(self.sig, decision=decision, list_from=self.list_from(), **extra)
        rec["id"] = evidence.log_signal(self.sd, rec)
        self.cycle_signals = getattr(self, "cycle_signals", []) + [rec]

    def list_from(self):
        """The ticker list this cycle scanned: "universe" or "allowed_tickers" (the evidence log's before/after tag)."""
        return "universe" if (self.cfg or {}).get("allowed_from") == "universe" else "allowed_tickers"

    def kronos_pass(self):
        """Kronos's verdict on this cycle's signals, in shadow: logged only, within a time budget."""
        todo, self.cycle_signals = getattr(self, "cycle_signals", []), []
        if not todo:
            return
        start = _now()
        budget = KRONOS_BUDGET
        if getattr(self, "cycle_started", None):
            # leave 2 minutes before the next cycle is due, whatever the scan took
            budget = max(0, min(budget, self.cycle_started + self.s["every_minutes"] * 60 - 120 - start))
        # real trades first: Kronos's view on those matters most, and only one or two fit in a cycle
        todo = sorted(todo, key=lambda r: r.get("decision") != "traded")
        for rec in todo:
            if rec.get("entry") is None:
                continue
            left = budget - (_now() - start)
            if left < min(KRONOS_NEEDS, KRONOS_BUDGET) or left <= 0:
                evidence.update_signal(self.sd, rec["id"], kronos={"verdict": "skipped", "why": "time budget"})
                continue
            evidence.update_signal(self.sd, rec["id"],
                                   kronos=evidence.kronos_verdict(rec, timeout=int(min(evidence.KRONOS_TIMEOUT, left))))

    def fx_fresh(self):
        doc = t212._read_json(self.p("fx.json"), {}) or {}
        when = t212._iso_ts(doc.get("fetched_at") or "")
        if when is None or _now() - when > 6 * 3600:
            self.run(["trader-broker/t212.py", "fx", "--state-dir", self.sd], "the GBP/USD rate")

    def held_symbols(self):
        out = set()
        for p in self.client.get(t212.POSITIONS) or []:
            t = t212._o_ticker(p) or ""
            if (t212._num(p.get("quantity")) or 0) > 0:
                out.add(t.split("_")[0].upper())
        return out

    def build(self, sym, cfgp, fx):
        """entry -> exit -> Time Machine -> budget -> risk for one symbol. A ticket dict, or why not.
        self.sig collects the signal for the evidence log as it goes."""
        flat = self.cfg.get("flat_by") or "15:55"
        ny = _ny()
        self.sig = sig = {"day": ny.date().isoformat(), "time": ny.strftime("%H:%M"), "symbol": sym, "at": _now()}
        self.run(["trader-entry/entry.py", "check", sym, "--config", cfgp, "--write", self.p("entry.json")],
                 "trader-entry check")
        code, out, err = self.run(["trader-exit/exit.py", "plan", "--from", self.p("entry.json"), "--config", cfgp,
                                   "--write", self.p("plan.json")], "trader-exit")
        if code != 0:
            return "no exit plan (%s)" % (err or out).strip()[-160:]
        plan = t212._read_json(self.p("plan.json"), {}) or {}
        sig.update(entry=plan.get("entry"), stop=plan.get("stop"), target=plan.get("target"),
                   target_r=plan.get("target_r"), stop_rule=plan.get("stop_rule"))
        code, out, err = self.run(["trader-timemachine/timemachine.py", "run", "--plan", self.p("plan.json"),
                                   "--until", flat, "--config", cfgp, "--write", self.p("timemachine.json"), "--json"],
                                  "the Time Machine")
        if code != 0:
            return "Time Machine could not run (%s)" % (err or out).strip()[-160:]
        doc = t212._read_json(self.p("timemachine.json"), {}) or {}
        mc0, c0 = doc.get("mc") or {}, doc.get("costs") or {}
        sig.update(tm_p_target=mc0.get("p_target"), tm_p_stop=mc0.get("p_stop"), tm_avg_R=mc0.get("avg_R"),
                   tm_avg_R_net=c0.get("mc_avg_R_net"), tm_cost_R=c0.get("mc_cost_R"), stop_pct=c0.get("stop_pct"),
                   confidence=evidence.confidence(mc0.get("avg_R"), self.cfg))   # logged only: never sizes or blocks
        lean = mod("trader-timemachine", "timemachine").lean(doc.get("mc") or {}) if doc.get("mc") else None
        if lean is None or lean[0] <= self.s["min_edge"]:
            return "Time Machine: %s" % (doc.get("verdict") or "no edge")
        net = (doc.get("costs") or {}).get("mc_avg_R_net")
        if net is None:
            return "Time Machine: no average R after costs in its output, so no ticket"
        if net <= self.s["min_net_r"] and self.s["evidence_mode"]:
            sig["cost_block_ignored"] = True       # evidence mode: logged, not blocked
        elif net <= self.s["min_net_r"]:
            return ("Time Machine: average R after costs %+.3f (before %+.3f; costs %.3fR at a %.2f %% stop) is not "
                    "above autopilot.min_net_r %g" % (net, doc["costs"].get("mc_avg_R", 0), doc["costs"].get("mc_cost_R", 0),
                                                      doc["costs"].get("stop_pct", 0), self.s["min_net_r"]))
        self.run(["trader-alerts/alerts.py", "quote", sym, "--write", self.p("prices.json")], "a quote")
        self.write_portfolio(sym)
        code, out, err = self.run(["trader-budget/size.py", "--plan", self.p("plan.json"), "--config", cfgp,
                                   "--fx", fx, "--prices", self.p("prices.json"),
                                   "--portfolio", self.portfolio_path(), "--write", self.p("orders.json")],
                                  "trader-budget")
        if code != 0:
            return "trader-budget made no order (%s)" % (err or out).strip()[-160:]
        verdict = self.risk()
        sig.update(rr_net=verdict.get("reward_risk_net"), rr=verdict.get("reward_risk"), risk_verdict=verdict.get("verdict"))
        if verdict.get("verdict") != "PASS":
            return "trader-risk BLOCKED: %s" % "; ".join(verdict.get("reasons") or ["?"])
        order = self.order()
        mc = doc.get("mc") or {}
        return {"symbol": sym, "fingerprint": verdict["fingerprint"], "order": order, "risk": verdict,
                "verdict": doc.get("verdict") or "", "confidence": sig.get("confidence"),
                "tm": {"p_target": mc.get("p_target"), "p_stop": mc.get("p_stop"), "verdict": doc.get("verdict") or "",
                       "avg_R": mc.get("avg_R"), "avg_R_net": (doc.get("costs") or {}).get("mc_avg_R_net"),
                       "exit_model": mc.get("exit_model"), "win_share": round(lean[1], 4),
                       "break_even": round(lean[2], 4)}}

    def portfolio_path(self):
        return self.p("state", "portfolio.json")

    def write_portfolio(self, sym):
        """The real account for trader-budget and trader-risk (read-only, from Trading 212): the cash a buy of
        `sym` may use (after buys waiting to fill and reservations for other stocks; they take the cash buffer
        off themselves) and what is held, in dollars. Without it they see an empty account funded with the
        whole budget, so their cash and position checks would pass a buy the account cannot pay for. On a
        failed read the file is removed: they fall back to the budget, and the cash check at placing time
        (from Trading 212 again) still decides."""
        path = self.portfolio_path()
        try:
            rate = self.rate()
            summary = self.client.get(t212.SUMMARY) or {}
            pending = self.client.get(t212.ORDERS) or []
            positions = self.client.get(t212.POSITIONS) or []
            state = t212._read_json(self.p("state", "broker.json"), {}) or {}
            doc = t212.portfolio_snapshot(summary, pending, positions, rate, state,
                                          reserved=self.reserved_others(sym),
                                          now=datetime.datetime.utcfromtimestamp(_now()))
            t212._write_json(path, doc)
            return doc
        except Exception as e:                   # read-only and never fatal: the placing-time check still decides
            try:
                os.remove(path)
            except OSError:
                pass
            self.say("account snapshot for %s failed (%s): sizing and trader-risk use the budget; the cash check "
                     "at placing time decides" % (sym, t212.scrub(e, self.client._secrets)))
            return None

    def day_risk(self):
        """With "daily_loss_count": "open_risk": today's realised losses and open risk at the stops, from
        Trading 212 (read-only), into trader/state/day-risk.json for trader-risk. On any failure the file
        is removed, so trader-risk counts the old, stricter way (full risk of every entry today)."""
        dr = mod("trader-broker", "day_risk")
        try:
            cap = dr.caps_on(self.cfg)           # a cap on risk at the stops (per strategy, or one total)
            if dr.count_of(self.cfg) != "open_risk" and not cap:
                return
        except ValueError:
            return                               # trader-risk refuses the bad setting with the reason
        report = mod("trader-broker", "report")
        report.t212, report.tk = t212, tk
        try:
            dr.build(self.client, self.sd, _ny().date().isoformat(), report_mod=report, with_total=bool(cap))
        except Exception as e:
            self.say("day risk: could not be read from Trading 212 (%s); %s"
                     % (t212.scrub(e, self.client._secrets),
                        "the total risk is not known, so trader-risk blocks new buys" if cap
                        else "the daily loss counts the old way"))
            try:
                os.remove(dr.path(self.sd))
            except OSError:
                pass

    def risk(self):
        self.day_risk()
        self.run(["trader-risk/check.py", "--orders", self.p("orders.json"), "--config", self.p("config.json"),
                  "--portfolio", self.portfolio_path(), "--prices", self.p("prices.json"), "--fx", self.p("fx.json"),
                  "--state", self.p("state", "broker.json"), "--day-risk", self.p("state", "day-risk.json"),
                  "--out", self.p("state", "risk.json")], "trader-risk")
        doc = t212._read_json(self.p("state", "risk.json"), {}) or {}
        res = [r for r in doc.get("results") or [] if r.get("index") == 1]
        if doc.get("date") != _ny().date().isoformat() or not res:
            raise PilotError("trader-risk wrote no verdict for today")
        return res[0]

    def order(self):
        doc = t212._read_json(self.p("orders.json"), {}) or {}
        orders = doc.get("orders") or []
        if len(orders) != 1:
            raise PilotError("trader/orders.json should hold exactly one ticket, it holds %d" % len(orders))
        return orders[0]

    # ------------------------------------------------------------ the phone

    def rate(self):
        r = (t212._read_json(self.p("fx.json"), {}) or {}).get("usd_per_gbp")
        return float(r) if r else None

    def ticket_text(self, t):
        """The approval request (auto-buy off): plain English, with Approve and Reject buttons."""
        o, rv = t["order"], t["risk"]
        plan = o.get("plan") or {}
        rate = self.rate()
        loss = rv.get("max_loss")
        return M.ticket(t["symbol"], o.get("qty"), plan.get("entry"), plan.get("stop"),
                        (loss / rate) if loss and rate else None, t.get("tm"), _uk(t["expires"]),
                        round(self.s["expire_minutes"]))

    def new_ticket(self, built, status):
        now = _now()
        return {"id": _rand.token_hex(4), "nonce": _rand.token_hex(8), "symbol": built["symbol"],
                "fingerprint": built["fingerprint"], "order": built["order"], "risk": built["risk"],
                "verdict": built["verdict"], "tm": built.get("tm"), "confidence": built.get("confidence"), "created": now,
                "expires": now + self.s["expire_minutes"] * 60, "status": status, "message_id": None,
                "auto": status == "approving"}

    def auto_buy(self, built):
        """DEMO ONLY: place a ticket that passed every check, with the same checks at placing time as
        an Approve tap (fresh quote, no chase past max_chase_r, trader-risk again: daily loss, trades
        per day, allow and block lists), then tell the phone what was bought or why not."""
        if self.client.env != AUTOPILOT_ENV or not self.s["auto_buy"]:
            raise PilotError("automatic buying runs on the demo account only, with autopilot.auto_buy true")
        t = self.new_ticket(built, "approving")
        t["approved_at"] = _now()
        self.state["tickets"].append(t)
        self.save()
        phone = None
        try:
            self._approve(t, by="auto-buy")
            rec = self.placed_record(t)
            fill = self.fill_price(rec)
            text = self.bought_text(t, rec, fill)
            phone = self.announce(t, rec, fill)
            if self.s["evidence_mode"]:
                evidence.log_trade(self.sd, {"day": _ny().date().isoformat(), "symbol": t["symbol"], "list_from": self.list_from(),
                                             "fingerprint": t["fingerprint"], "t212_ticker": rec.get("t212_ticker"),
                                             "expected_entry": t.get("quote"), "qty": rec.get("qty"),
                                             "stop": rec.get("stop"), "target": rec.get("target"),
                                             "risk_gbp": rec.get("max_loss_gbp"), "cost_gbp": rec.get("cost_gbp"),
                                             "confidence": t.get("confidence"), "pool": t.get("pool"),
                                             "sizing": evidence.SIZING_NOW})
        except (PilotError, t212.T212Error) as e:
            text, phone = self.not_placed(t, e)
        self.save()
        if text is None:                        # no cash: logged here, summed up once per scan, no message of its own
            self.say("%s skipped, no free cash: %s" % (t["symbol"], t["note"]))
            return t
        self.event(text, push=phone is not None, phone=phone)
        return t

    def not_placed(self, t, e):
        """(log text, phone text) for a ticket that was not placed; (None, None) for no cash (no message of
        its own). The log keeps the full error; the phone gets one plain sentence, or nothing yet when the
        buy went in and only waits to fill (its message comes with the fill)."""
        msg = t212.scrub(e, self.client._secrets)
        t["note"] = msg
        if t212.is_no_cash(e):
            t["status"] = "no cash"
            if not isinstance(e, t212.NoCash):
                t["note"] = "Trading 212 refused it: insufficient funds"
            return None, None
        if isinstance(e, t212.T212Error) and e.code == 3:
            t["status"] = "entry placed, stop not placed"
            return ("!!! %s BOUGHT BUT STOP NOT PLACED (demo) !!! %s" % (t["symbol"], msg),
                    self.no_stop_phone(t, msg))
        if isinstance(e, t212.T212Error) and "UNCLEAR" in msg:
            t["status"] = "unclear"
            return ("!!! %s: UNCLEAR whether it was bought (demo). Check the app. !!! %s" % (t["symbol"], msg),
                    M.buy_unclear(t["symbol"]))
        t["status"] = "refused"
        return ("NOT PLACED (demo): %s passed the checks when built, but at placing time: %s" % (t["symbol"], msg),
                M.not_bought(t["symbol"], msg))

    def no_stop_phone(self, t, msg):
        """The buy went in but its stop did not. Not filled yet (the usual case): nothing now, the buy
        message comes with the fill and says the safety net is being set (the guard places it). Filled
        with the stop refused: say so now."""
        if "not filled yet" in msg or "has not filled" in msg:
            self.state.setdefault("announce", {})[t["symbol"].upper()] = {"ticket": t["id"], "done": False,
                                                                          "safety": "pending"}
            self.save()
            return None
        self.state.setdefault("announce", {})[t["symbol"].upper()] = {"ticket": t["id"], "done": True}
        self.save()
        return M.bought_no_safety_net(t["symbol"], (t["order"].get("plan") or {}).get("stop"))

    def placed_record(self, t):
        rec = {}
        for r in (t212._read_json(self.p("state", "broker.json"), {}) or {}).get("orders") or []:
            if r.get("fingerprint") == t["fingerprint"] and r.get("status") in ("placed", "stop_placed", "software_stop"):
                rec = r
        return rec

    def fill_price(self, rec):
        """The average price paid, once Trading 212 shows the position; None while the buy waits to fill."""
        try:
            for p in self.client.get(t212.POSITIONS) or []:
                if t212._o_ticker(p) == (rec or {}).get("t212_ticker") and (t212._num(p.get("quantity")) or 0) > 0:
                    return t212._num(p.get("averagePricePaid"))
        except t212.T212Error:
            pass
        return None

    def announce(self, t, rec, fill):
        """The phone's buy message: now when it has filled, else held until watch_positions sees the fill
        (one message per buy, with the real fill price)."""
        sym = t["symbol"].upper()
        if fill:
            self.state.setdefault("announce", {})[sym] = {"ticket": t["id"], "done": True}
            return self.buy_message(t, rec, fill)
        self.state.setdefault("announce", {})[sym] = {"ticket": t["id"], "done": False}
        return None

    def close_uk(self):
        """The end-of-day close (15:50 New York) on the Mac's UK clock, e.g. 8:50pm; None when it is off."""
        try:
            e = t212.eod_settings(self.cfg)
        except t212.T212Error:
            return None
        if not e:
            return None
        ny = _ny()
        h, m = t212.eod_time(e["at"], ny.date()) or e["at"]          # earlier on a 1:00 p.m. early close
        ny = ny.replace(hour=h, minute=m, second=0, microsecond=0)
        utc = tk.eastern_to_utc(ny.replace(tzinfo=None))
        return M.uk_clock(datetime.datetime.fromtimestamp(utc.replace(tzinfo=datetime.timezone.utc).timestamp()))

    def buy_message(self, t, rec, fill, safety=None):
        rec = rec or {}
        plan = t["order"].get("plan") or {}
        stop = t212._num(rec.get("stop")) or t212._num(plan.get("stop"))
        price = fill or t212._num(rec.get("entry")) or t212._num(plan.get("entry"))
        trail_from = None
        try:
            tr = t212.trail_settings(self.cfg)
        except t212.T212Error:
            tr = None
        if tr and tr.get("distance_r") is not None and price and stop and price > stop:
            trail_from = price + tr["activate_r"] * (price - stop)
        if safety is None:
            safety = {"stop_placed": "in", "software_stop": "software"}.get(rec.get("status"), "pending")
        return M.bought(t["symbol"], rec.get("qty") or t["order"].get("qty"), price, rec.get("cost_gbp"), stop,
                        rec.get("max_loss_gbp"), tm=t.get("tm"), trail_from=trail_from, close_uk=self.close_uk(),
                        safety=safety)

    def bought_text(self, t, rec=None, fill=None):
        """What was bought, for the log: from the placement record and the position Trading 212 shows."""
        rec = rec or {}
        odds = report_mod().tm_words(t.get("tm") or {})
        stop_how = ("a stop order at Trading 212, good till cancelled" if rec.get("status") == "stop_placed"
                    else "enforced by the guard in software: a market sell at the stop")
        lines = ["BOUGHT (demo, automatic%s): %s %s" % (", EVIDENCE MODE" if self.s["evidence_mode"] else "",
                                                        rec.get("qty") or t["order"].get("qty"), t["symbol"]),
                 "Entry: $%s%s" % (t212._fmt(fill) if fill else t212._fmt(rec.get("entry")),
                                   " (filled)" if fill else " (estimate; not filled yet)"),
                 "Cost: about %s with the FX fee" % _gbp(rec.get("cost_gbp")),
                 "Stop: $%s (%s)" % (t212._fmt(rec.get("stop")), stop_how),
                 "Target: $%s" % t212._fmt(rec.get("target")),
                 "Max loss at the stop: about %s" % _gbp(rec.get("max_loss_gbp")),
                 "Time Machine: %s" % odds,
                 "Reply /pause to stop further buys today."]
        return "\n".join(lines)

    def send_ticket(self, built):
        t = self.new_ticket(built, "pending")
        self.state["tickets"].append(t)
        self.save()
        t["message_id"] = self.phone.send(self.ticket_text(t), [("Approve", "ap:%s:%s" % (t["id"], t["nonce"])),
                                                                ("Reject", "rj:%s:%s" % (t["id"], t["nonce"]))])
        self.save()
        self.say("ticket %s sent: BUY %s %s" % (t["id"], built["order"].get("qty"), built["symbol"]))
        return t

    def expire(self):
        for t in self.state["tickets"]:
            if t["status"] == "pending" and _now() >= t["expires"]:
                t["status"] = "expired"
                self.save()
                self._edit(t, M.ticket_end(self.ticket_text(t), "expired"))
                self.say("ticket %s (%s) expired: nothing placed" % (t["id"], t["symbol"]))

    def _edit(self, t, text):
        try:
            self.phone.edit(t.get("message_id"), text)
        except phone_mod.PhoneError as e:
            self.say("could not update the phone message: %s" % e)

    def beat(self):
        """The heartbeat to the outside check (trader-broker/heartbeat.py), at most every 5 minutes. A failed
        ping is logged once until one gets through again. The address is never logged. Never raises."""
        was = self.hb.fails
        res = self.hb.beat()
        if res == "sent" and self.hb.last == self.hb.tried and (was or not getattr(self, "_hb_said", False)):
            self.say("heartbeat: the outside check heard from this Mac%s" % (" again" if was else ""))
            self._hb_said = True
        elif res == "failed" and self.hb.fails == 1:
            self.say("heartbeat: the ping to the outside check failed; trying again every 5 minutes")
        self.wallpaper()
        self.hexworld()

    # ------------------------------------------------------------ HexWorld (status only; trader-broker/hexworld.py)

    def hexworld(self):
        """The status on the owner's HexWorld dashboard: every 10 minutes and whenever it changes. While a
        "sell it?" request that went to Telegram is open, the same question is shown there (re-reported with
        the same words, so it keeps its id) and the owner's answer is looked for on every pass. It adds no
        question and decides nothing. Never raises."""
        hx = self.hx
        if not hx.on:
            return
        try:
            ask = self.hx_open_ask()
            if ask is not None:
                return self.hx_question(ask)
            changed = hx.ask is not None             # answered on Telegram, or expired: clear the island now
            hx.ask = hx.qid = None
            state, activity = self.hx_status()
            if changed or hx.due() or hx.last != (state, activity):
                hx.report(state, activity)
        except Exception as e:
            self.say("hexworld: status not worked out (%s); carrying on" % type(e).__name__)

    def hx_open_ask(self):
        """The oldest "sell it?" request that has gone to Telegram and has no answer yet, or None."""
        for a in self.news().load_asks(self.sd)["asks"]:
            if a.get("status") == "pending" and a.get("sent") and a.get("id") != self.hx.skip:
                return a
        return None

    def hx_status(self):
        """(state, activity) now: paused on a holdings mismatch means "needs you"; otherwise by the clock."""
        holdings = mod("trader-broker", "holdings")
        if self.pause_on_mismatch() and holdings.paused(self.sd):
            return "needs_you", hexworld.PAUSED
        ny = _ny()
        trading = bool(mod("trader-alerts", "alerts").trading_day(ny.date())[0])
        done = bool(self.state.get("summary_sent")) and self.state.get("day") == ny.date().isoformat()
        return hexworld.status_at(datetime.datetime.fromtimestamp(_now()), ny, trading, done)

    def hx_question(self, ask):
        hx = self.hx
        if hx.ask != ask["id"] or hx.qid is None or hx.due():
            reply = hx.report("needs_you", hexworld.ASK_ACTIVITY, question=M.hexworld_sell_question(ask), wait=True)
            if reply is None:
                return
            if hx.ask != ask["id"]:
                self.say("hexworld: showing the question: sell %s?" % ask["symbol"])
            hx.ask, hx.qid = ask["id"], reply.get("question_id")
        if not hx.qid:
            return
        got = hx.check() or {}
        if got.get("question_id") == hx.qid and got.get("answer") in ("approve", "reject"):
            self.hx_answer(ask, got["answer"] == "approve")

    def hx_answer(self, ask, approve):
        """The owner's Approve or Reject pressed on HexWorld: the same step as the tap on Telegram
        (news_ideas.answer, which acts once only), then a note on Telegram so that request is not left open."""
        try:
            outcome, done = self.news().answer(self.sd, ask["id"], ask["nonce"], approve)
        except Exception as e:
            self.hx.skip = ask["id"]                 # not tried again: Telegram still answers it
            self.say("hexworld: the answer to sell request %s could not be acted on (%s); answer on Telegram"
                     % (ask["id"], t212.scrub(e, self.client._secrets)))
            return
        if outcome in ("approved", "rejected"):
            self.say("sell request %s (%s): %s by you on HexWorld" % (ask["id"], done["symbol"], outcome))
            try:
                self.phone.edit(done.get("message_id"), M.news_sell_end(M.news_sell_ask(done), outcome))
            except phone_mod.PhoneError as e:
                self.say("could not update the phone message: %s" % e)
            phone_mod.push(self.sd, M.hexworld_answered(done, outcome), phone=self.phone)
        else:
            self.say("hexworld: an answer to sell request %s came too late (%s): nothing done" % (ask["id"], outcome))
        self.hx.ask = self.hx.qid = None
        self.hx.at = None                            # the next pass reports working or asleep: the island clears

    def hx_step(self, activity):
        """A fresh "working" line before a long step, so the check-in promise does not lapse. Never while a
        question is open (a "working" report would clear it). Never raises."""
        try:
            if self.hx.on and self.hx.ask is None and self.hx_open_ask() is None:
                self.hx.report("working", activity)
        except Exception:
            pass

    def wallpaper(self, force=False, last_trade=None, positions=None):
        """The desktop wallpaper's status (trader-broker/wallpaper.py): every 15 minutes, and at once after a
        trade. Two reads from Trading 212 here, the send itself in the background. Never raises."""
        if not self.wp.on or not (force or self.wp.due()):
            return
        fields = {"next": wallpaper.next_items(self.cfg)}
        if last_trade:
            fields["last_trade"] = last_trade
        try:
            summary = self.client.get(t212.SUMMARY) or {}
            if positions is None:
                positions = self.client.get(t212.POSITIONS) or []
            start = self.state.get("start_value") if self.state.get("day") == _ny().date().isoformat() else None
            fields.update(wallpaper.account_fields(summary, positions, start))
        except Exception as e:
            self.say("wallpaper: account not read (%s); sending the status without it"
                     % t212.scrub(e, self.client._secrets))
        self.wp.send(fields)

    def listen(self, wait):
        """Wait up to `wait` seconds for taps and commands from your phone, and act on them."""
        self.beat()
        try:
            ups = self.phone.updates(wait=wait)
        except phone_mod.PhoneError as e:
            self.say("phone poll failed: %s" % e)
            if not net.online():
                self.net_down = True
                return
            _sleep(min(wait, 10))
            return
        for u in ups:
            if u["kind"] == "tap":
                self.tap(u)
            elif u["kind"] == "text":
                self.command(u["text"])

    def command(self, text):
        cmd = text.strip().split()[0].lower() if text.strip() else ""
        if cmd == "/pause":
            self.state["paused"] = True
            self.save()
            self.phone.send(M.paused())
        elif cmd == "/resume":
            self.state["paused"] = False
            self.save()
            self.phone.send(M.resumed())
        elif cmd == "/status":
            self.phone.send(self.status_text())
        else:
            self.phone.send(M.help_text())

    def tap(self, u):
        ms = re.match(r"^(sa|sr):([0-9a-f]{8}):([0-9a-f]{16})$", u["data"])
        if ms:
            return self.sell_tap(u, ms.group(2), ms.group(3), ms.group(1) == "sa")
        m = re.match(r"^(ap|rj):([0-9a-f]{8}):([0-9a-f]{16})$", u["data"])
        t = None
        if m:
            t = next((x for x in self.state["tickets"] if x["id"] == m.group(2)), None)
        if t is None or not hmac.compare_digest(t["nonce"], m.group(3)):
            self.phone.answer(u["id"], M.TAP["unknown"])
            return
        if t["status"] != "pending":
            self.phone.answer(u["id"], M.TAP["already"] % t["status"])
            return
        if _now() >= t["expires"]:
            t["status"] = "expired"
            self.save()
            self.phone.answer(u["id"], M.TAP["expired"])
            self._edit(t, M.ticket_end(self.ticket_text(t), "expired"))
            return
        if m.group(1) == "rj":
            t["status"] = "rejected"
            self.save()
            self.phone.answer(u["id"], M.TAP["rejected"])
            self._edit(t, M.ticket_end(self.ticket_text(t), "rejected"))
            self.say("ticket %s (%s) rejected" % (t["id"], t["symbol"]))
            return
        t["status"] = "approving"         # a second tap, or a crash and restart, never places twice
        t["approved_at"] = _now()
        self.save()
        self.phone.answer(u["id"], M.TAP["approved"])
        self.approve(t)

    def approve(self, t):
        phone, end = None, "placed"
        try:
            text = self._approve(t)
            rec = self.placed_record(t)
            fill = self.fill_price(rec)
            phone = self.announce(t, rec, fill)
        except (PilotError, t212.T212Error) as e:
            msg = t212.scrub(e, self.client._secrets)
            if t["status"] == "approving":
                t["status"] = "refused"
            t["note"] = msg
            text, end = "NOT PLACED: %s" % msg, "refused"
            if isinstance(e, t212.T212Error) and e.code == 3:
                t["status"] = "entry placed, stop not placed"
                text, end = "!!! ENTRY PLACED, STOP NOT PLACED !!! %s" % msg, "no_stop"
                phone = self.no_stop_phone(t, msg)
            elif isinstance(e, t212.T212Error) and "UNCLEAR" in msg:
                t["status"] = "unclear"
                text, end = "!!! UNCLEAR whether it was placed. Check the app. !!! %s" % msg, "unclear"
        self.save()
        self._edit(t, M.ticket_end(self.ticket_text(t), end, t.get("note")))
        self.event("%s %s" % (t["symbol"], text), push=phone is not None, phone=phone)

    def _approve(self, t, by="phone approve"):
        """Fresh quote, chase limit, trader-risk again, then t212.py place with your Approve (or, on demo
        with auto_buy, the autopilot) as the yes."""
        if self.client.env != AUTOPILOT_ENV:
            raise PilotError("demo only")
        o = self.order()
        if tk.fingerprint(o) != t["fingerprint"]:
            raise PilotError("trader/orders.json changed since the ticket was sent")
        plan = o.get("plan") or {}
        entry, stop = float(plan["entry"]), float(plan["stop"])
        self.run(["trader-alerts/alerts.py", "quote", t["symbol"], "--write", self.p("prices.json")], "a quote")
        px = (t212._read_json(self.p("prices.json"), {}) or {}).get("prices", {}).get(t["symbol"])
        if px is None:
            raise PilotError("no fresh quote for %s, so it was not placed" % t["symbol"])
        limit = entry + self.s["max_chase_r"] * (entry - stop)
        if float(px) > limit:
            raise PilotError("%s is at $%.2f, more than %gR above the $%.2f entry (limit $%.2f): too late to chase"
                             % (t["symbol"], float(px), self.s["max_chase_r"], entry, limit))
        if float(px) <= stop:
            raise PilotError("%s is at $%.2f, at or under the $%.2f stop" % (t["symbol"], float(px), stop))
        t["quote"] = float(px)                  # the price expected when the order goes in (slippage report)
        rv = self.risk()
        if rv.get("fingerprint") != t["fingerprint"] or rv.get("verdict") != "PASS":
            raise PilotError("trader-risk no longer passes it: %s" % "; ".join(rv.get("reasons") or ["changed"]))

        def confirm(index, order, sz):
            if tk.fingerprint(order) != t["fingerprint"]:
                return False, "", "not the ticket you approved"
            return True, "%s %s at %s" % (by, t["id"], t212._utc_now().strftime("%H:%M:%SZ")), ""

        t["pool"] = self.pool_of(t["symbol"])
        args = argparse.Namespace(ticket_id=t["fingerprint"], resend=False, fx_rate=None, state_dir=self.sd,
                                  json=False, live=False, cash_check=True,
                                  reserved_gbp=self.reserved_others(t["symbol"]))
        buf = io.StringIO()
        with redirect_stdout(buf):
            res = t212.cmd_place(self.client, args, confirm=confirm)
        self.say(buf.getvalue().strip())
        if res is None:
            raise PilotError("place did not send it")
        t["status"] = "placed"
        if self.alloc_on():
            ny = _ny()
            if not allocation.settle(self.sd, ny.date().isoformat(), t["symbol"], "used", "bought"):
                allocation.log(self.sd, ny.date().isoformat(), "used", symbol=t["symbol"], pool="free",
                               why="bought from the free pool")
        entry_id = t212._ident((res.get("entry") or {}).get("id"))
        stop_note = ("stop at $%.2f is in, good till cancelled" % stop if res.get("stop")
                     else "the guard enforces the $%.2f stop in software (market sell at the stop)" % stop)
        return "PLACED on demo: BUY %s %s, order id %s; %s" % (o.get("qty"), t["symbol"], entry_id, stop_note)

    # ------------------------------------------------------------ fills, exits, summary

    def watch_positions(self):
        """Compare positions with the last look: more shares is a fill, fewer is an exit."""
        try:
            pos = self.client.get(t212.POSITIONS) or []
        except t212.T212Error as e:
            self.say("positions check failed: %s" % t212.scrub(e, self.client._secrets))
            return
        now = {}
        for p in pos:
            t = t212._o_ticker(p)
            if t:
                now[t] = {"qty": t212._num(p.get("quantity")) or 0, "price": t212._num(p.get("currentPrice")),
                          "avg": t212._num(p.get("averagePricePaid"))}
        before = self.state.get("positions")
        self.state["positions"] = now
        self.save()
        if before is None:
            return
        trade = None
        for t in sorted(set(before) | set(now)):
            b, n = (before.get(t) or {}).get("qty", 0), (now.get(t) or {}).get("qty", 0)
            if n > b + 1e-9:
                phone = self.fill_message(t, n - b, (now[t] or {}).get("avg"))
                self.event("FILLED (demo): bought %s %s at about $%s; you hold %s"
                           % (t212._qty(n - b), t, t212._fmt((now[t] or {}).get("avg")), t212._qty(n)),
                           push=phone is not None, phone=phone)
                trade = "BUY " + M.ticker(t)
            elif n + 1e-9 < b:
                px = (now.get(t) or before.get(t) or {}).get("price")
                phone = self.sale_message(t, b - n, px)
                self.event("EXIT (demo): sold %s %s near $%s; you hold %s"
                           % (t212._qty(b - n), t, t212._fmt(px), t212._qty(n) if n else "none"),
                           push=phone is not None, phone=phone)
                trade = "SELL " + M.ticker(t)
        if trade:
            self.wallpaper(force=True, last_trade="%s %s" % (_local(_now()).strftime("%H:%M"), trade), positions=pos)

    def _drift_ticker(self, t212_ticker):
        """True for a holding (drift, news, or an unknown label): its buy and sale have their own messages."""
        return t212_ticker in self.hold_tickers()

    def hold_tickers(self):
        """Every Trading 212 ticker whose latest buy record is a holding, not a day trade."""
        try:
            state = t212._read_json(self.p("state", "broker.json"), {}) or {}
            latest = {}
            for r in state.get("orders") or []:
                if (r.get("broker") == "trading212" and r.get("env") == self.client.env and r.get("t212_ticker")
                        and str(r.get("side", "")).lower() == "buy" and r.get("kind") == "entry"
                        and r.get("status") != "failed"):
                    latest[r["t212_ticker"]] = r
            return {t for t, r in latest.items() if t212.is_hold(r)}
        except Exception:
            return set()

    def fill_message(self, t212_ticker, qty, avg):
        """The one buy message, with the real fill price: for a buy the autopilot placed (unless it was already
        announced at placing time), or a plain one for a buy it did not place. Drift buys have their own."""
        sym = M.ticker(t212_ticker)
        a = (self.state.get("announce") or {}).get(sym)
        if a and a.get("done"):
            return None
        if a:
            a["done"] = True
            self.save()
            tkt = next((x for x in self.state["tickets"] if x["id"] == a.get("ticket")), None)
            if tkt is not None:
                return self.buy_message(tkt, self.placed_record(tkt) or self.any_record(tkt), avg, a.get("safety"))
        if self._drift_ticker(t212_ticker):
            return None
        return M.bought_simple(t212_ticker, qty, avg)

    def any_record(self, t):
        rec = {}
        for r in (t212._read_json(self.p("state", "broker.json"), {}) or {}).get("orders") or []:
            if r.get("fingerprint") == t["fingerprint"] and r.get("kind", "entry") == "entry":
                rec = r
        return rec

    def at_close(self, t212_ticker):
        """True for the 15:50 close's sales: those go in the evening report, a few minutes later."""
        eod = (t212._read_json(self.p("state", "t212-guard.json"), {}) or {}).get("eod") or {}
        if eod.get("date") == _ny().date().isoformat() and any(
                (x or {}).get("ticker") == t212_ticker for x in eod.get("sold") or []):
            return True
        try:
            e = t212.eod_settings(self.cfg)
        except t212.T212Error:
            e = None
        if not e:
            return False
        ny = _ny()
        return (ny.hour, ny.minute) >= tuple(t212.eod_time(e["at"], ny.date()) or e["at"])

    def sale_message(self, t212_ticker, qty, px):
        """One message per sale during the day, with the result from Trading 212's own fills. None for the
        15:50 close (the evening report has them) and for drift (DRIFT SELL after the close)."""
        if self.at_close(t212_ticker) or self._drift_ticker(t212_ticker):
            return None
        try:
            report = report_mod()
            day = _ny().date()
            since = tk.eastern_to_utc(datetime.datetime.combine(day - datetime.timedelta(days=report.HISTORY_DAYS),
                                                                datetime.time(0, 0)))
            closed, _ = report.round_trips(report.history(self.client, since))
            mine = [c for c in closed if c["ticker"] == t212_ticker and tk.to_eastern(c["exit_at"]).date() == day]
            if mine:
                c = mine[-1]
                guard = t212._read_json(self.p("state", "t212-guard.json"), {}) or {}
                rec, _ = report.ticket_for(M.ticker(t212_ticker), day.isoformat(),
                                           t212._read_json(self.p("state", "broker.json"), {}) or {}, {})
                why = report.exit_reason(c, guard, t212._num((rec or {}).get("stop")), day.isoformat())
                return M.sold(t212_ticker, c.get("qty"), c.get("entry"), c.get("exit"), why, c.get("pl"))
        except Exception as e:                  # the fill history is a nicety here: the evening report has it
            self.say("sale details for %s not read yet (%s)" % (t212_ticker, t212.scrub(e, self.client._secrets)))
        return M.sold_unknown(t212_ticker, qty, px)

    def status_text(self):
        """/status, in plain words. The full detail is in the logs and `autopilot.py status`."""
        st = self.state
        placed = sum(1 for t in st["tickets"] if t["status"] == "placed")
        alerts = mod("trader-alerts", "alerts")
        m = alerts.market_status(_utc())
        if m.get("open"):
            market = "open"
        else:
            market = "closed (%s)%s" % (m.get("reason") or "closed",
                                        "; next opens %s New York" % m["next_open"] if m.get("next_open") else "")
        g_ok, g_line = _guard_state(self.sd)
        if not g_ok and not m.get("open"):
            g_line = "not running (it starts at 1pm UK on trading days)"
        return M.status(st["day"], m.get("open"), market, g_ok, g_line, self.s["auto_buy"], st.get("paused"),
                        placed, self.holdings(), cash_line=self.limits_words(), extra=self.drift_lines())

    def limits_words(self):
        """Today's loss limits and how many companies it picks from, in one plain line."""
        c = self.cfg
        f = (((c.get("account_budget") or {}).get("last") or {}).get("figures") or {}) \
            if (c.get("account_budget") or {}).get("enabled") else {}
        per = f.get("max_loss_per_trade_gbp", c.get("max_loss_per_trade_gbp"))
        day = f.get("max_daily_loss_gbp", c.get("max_daily_loss_gbp"))
        n = len(t212.allowed_tickers(self.cfg) or [])
        cap = t212._num(c.get("max_total_risk_pct"))
        caps = c.get("risk_caps_pct") if isinstance(c.get("risk_caps_pct"), dict) else None
        budget = t212._num(c.get("budget_gbp"))
        if caps and budget:
            words = {"drift": "earnings trades", "news": "news ideas", "intraday": "day trades"}
            parts = ["%s on %s" % (M.gbp(budget * float(v) / 100.0), words.get(k, k)) for k, v in caps.items()
                     if t212._num(v)]
            return "Most I'll risk: %s a trade; at most %s at once; %s lost in a day on day trades. Choosing from %d companies" % (
                M.gbp(per), ", ".join(parts), M.gbp(day), n)
        if cap and budget:
            return "Most I'll risk: %s a trade, %s across everything held, %s lost in a day on day trades. Choosing from %d companies" % (
                M.gbp(per), M.gbp(budget * cap / 100.0), M.gbp(day), n)
        return "Most I'll risk: %s a trade, %s a day. Choosing from %d companies" % (M.gbp(per), M.gbp(day), n)

    def holdings(self):
        """[(ticker, qty, price, safety words)] for the phone, or [] when Trading 212 cannot be read."""
        try:
            pos = [p for p in self.client.get(t212.POSITIONS) or [] if (t212._num(p.get("quantity")) or 0) > 0]
            pending = self.client.get(t212.ORDERS) or [] if pos else []
        except t212.T212Error:
            return []
        soft = (t212._read_json(self.p("state", "t212-guard.json"), {}) or {}).get("software") or {}
        drift = set()
        if pos:
            try:
                drift = self.drift_buy().drift_tickers(t212._read_json(self.p("state", "broker.json"), {}) or {},
                                                       self.client.env)
            except Exception:
                drift = set()
        out = []
        for p in pos:
            ticker = t212._o_ticker(p)
            if ticker in drift:
                continue                          # drift holdings have their own lines
            qty = t212._num(p.get("quantity")) or 0
            stops, _ = t212.guard_sell_orders(pending, ticker)
            covered = sum(abs(t212._num(o.get("quantity")) or 0) for o in stops)
            if stops and covered + 1e-9 >= qty:
                how = M.safety_words("order", stops[0].get("stopPrice"))
            elif soft.get(ticker):
                how = M.safety_words("software", soft[ticker].get("stop"))
            elif stops:
                how = M.safety_words("partial", covered=covered, qty=qty)
            else:
                how = M.safety_words("none")
            out.append((ticker, qty, p.get("currentPrice"), how))
        return out

    def universe_line(self):
        try:
            return universe.briefing_line(self.cfg, self.sd)
        except Exception as e:
            return "Universe: ? (%s)" % e

    def status_extra(self):
        alerts = mod("trader-alerts", "alerts")
        m = alerts.market_status(_utc())
        lines = ["", "Market: %s%s" % ("OPEN" if m.get("open") else "closed (%s)" % (m.get("reason") or "closed"),
                                       "" if m.get("open") else "; next open %s New York" % m.get("next_open", "?")),
                 "Guard: %s" % _guard_state(self.sd)[1], "Keep-awake: %s" % _keep_awake()[1], self.budget_line(),
                 self.universe_line()]
        if self.s["evidence_mode"]:
            lines.append("EVIDENCE MODE is ON: %s" % self.evidence_day())
        lines += self.drift_lines()
        return "\n".join(lines)

    def record_day(self):
        """Start and close value of the account for today, for the morning briefing's result."""
        try:
            close = t212._num((self.client.get(t212.SUMMARY) or {}).get("totalValue"))
        except t212.T212Error:
            return
        path = self.p("state", "account-days.json")
        doc = t212._read_json(path, {}) or {}
        doc.setdefault("days", {})[self.state["day"]] = {"start": self.state.get("start_value"), "close": close}
        t212._write_json(path, doc)

    def send_summary(self):
        """The closing report (trader-broker/report.py), and today's value for the morning briefing."""
        self.hx_step(hexworld.EVENING)
        self.drift_scan()                         # a missed 15:35 scan runs now, so the report can show it
        self.record_day()
        report = mod("trader-broker", "report")
        report.t212, report.tk, report.phone_mod = t212, tk, phone_mod
        report._now = lambda: _now()              # the autopilot's clock
        try:
            ok, path, _ = report.send(self.client, self.sd, phone=self.phone)
            self.say("closing report %s (%s)" % ("sent" if ok else "NOT sent", path))
        except Exception as e:
            self.say("CLOSING REPORT (demo): could not be built (%s)" % t212.scrub(e, self.client._secrets))
            phone_mod.push(self.sd, M.report_failed("today's evening report"), phone=self.phone)
        self.state["summary_sent"] = True
        self.save()
        if self.s["evidence_mode"]:
            self.evidence_close(report)
        self.drift_resolve()
        self.drift_sells()
        self.daily_review(self.holdings_match())
        self.shadow_start()

    def shadow_start(self):
        """Kronos's opinion of each new drift and news buy, and the stop shadow of each holding its stop sold
        (trader-broker/shadow.py): review only, never an order. Started as a separate program and not waited
        for, so a slow Kronos run never holds up the autopilot. Never raises."""
        if os.environ.get("AUTOPILOT_SHADOW") != "1":
            return                        # set only by run-autopilot.sh: a terminal or a test starts nothing
        try:
            logs = os.path.join(self.sd, "logs")
            os.makedirs(logs, exist_ok=True)
            with open(os.path.join(logs, "shadow.log"), "a") as out:
                _spawn([sys.executable, os.path.join(HERE, "shadow.py"), "run", "--state-dir", self.sd], out)
            self.say("shadow: Kronos opinions and stop shadows started (trader/logs/shadow.log)")
        except Exception as e:
            self.say("shadow: not started (%s)" % t212.scrub(e, self.client._secrets))

    # ------------------------------------------------------------ the holdings record and the news strategy

    def news(self):
        """trader-broker/news_ideas.py and the holdings modules, with this autopilot's own t212 (one set of fakes)."""
        nw = mod("trader-broker", "news_ideas")
        h, ht = mod("trader-broker", "holdings"), mod("trader-broker", "holdings_t212")
        ht.t212, ht.holdings = t212, h
        nw.t212, nw.drift, nw.allocation, nw.holdings, nw.holdings_t212 = t212, mod("trader-broker", "drift"), allocation, h, ht
        return nw

    def pause_on_mismatch(self):
        h = self.cfg.get("holdings") if isinstance(self.cfg.get("holdings"), dict) else {}
        return h.get("pause_on_mismatch", True) is not False

    def hold_pause(self, recheck=True):
        """Why new buys are paused by the holdings match, or None. While paused, the match is run again (at
        most every 10 minutes, read-only) so buying comes back by itself once the record and Trading 212 agree."""
        try:
            h = mod("trader-broker", "holdings")
            p = h.paused(self.sd) if self.pause_on_mismatch() else None
            if p and recheck and _now() - getattr(self, "_pause_checked", 0) >= 600:
                self._pause_checked = _now()
                self.holdings_match()
                p = h.paused(self.sd)
            return h.pause_words(p) if p else None
        except Exception as e:
            self.say("holdings pause: could not be read (%s)" % t212.scrub(e, self.client._secrets))
            return None

    def holdings_match(self):
        """The daily match of the holdings record against Trading 212 (report only: it never places, cancels
        or fixes anything). New disagreements go to the phone once; a real disagreement pauses new buys until
        it is gone (one message when it starts, one when it ends). Never stops the day. Returns the result."""
        try:
            nw = self.news()
            rate = self.rate()
            if not rate:
                self.fx_fresh()
                rate = self.rate()
            if not rate:
                raise PilotError("no GBP/USD rate in trader/fx.json")
            report = mod("trader-broker", "report")
            report.t212, report.tk = t212, tk
            res = nw.holdings_t212.daily_match(self.client, self.sd, rate, _ny().date().isoformat(), report,
                                               ideas=nw.ideas_by_id(self.sd), pause=self.pause_on_mismatch())
            self.say(nw.holdings_t212.text(res))
            if res["pause"] == "started":         # one message: what disagrees, and that buying is paused
                keys = {m["key"] for m in res["pausing"]}
                rows = res["pausing"] + [m for m in res["new"] if m["key"] not in keys]
                phone_mod.push(self.sd, M.holdings_mismatch(rows, paused=True), phone=self.phone)
            elif res["new"]:
                phone_mod.push(self.sd, M.holdings_mismatch(res["new"], paused=bool(res["pausing"])), phone=self.phone)
            if res["pause"] == "ended":
                phone_mod.push(self.sd, M.holdings_match_again(), phone=self.phone)
            for ev, page in res["events"]:
                if ev == "closed" and page.get("strategy") == "news":
                    phone_mod.push(self.sd, M.news_sold(page), phone=self.phone)
            return res
        except Exception as e:
            self.say("holdings match: could not check today (%s)" % t212.scrub(e, self.client._secrets))
            return None

    def daily_review(self, res):
        """The daily review of what is held (trader-broker/review.py), after the closing report and the match.
        REPORT ONLY: it says what it would sell or ask about. Never stops the day."""
        review = None
        try:
            nw = self.news()
            rv = mod("trader-broker", "review")
            rv.t212, rv.drift, rv.holdings, rv.holdings_t212 = t212, nw.drift, nw.holdings, nw.holdings_t212
            cfg = self.drift_cfg()
            # new SEC filings and headlines on each holding (report only; off unless "hold_watch" is on)
            hw = mod("trader-broker", "hold_watch").run(self.sd, cfg, "review", say=self.say)
            # each holding's next results date, flagged when it falls before the sell date (report only; off unless on)
            ew = mod("trader-broker", "earnings_watch").run(self.sd, cfg, _ny().date(), say=self.say)
            review = rv.run(self.sd, cfg, res, _ny().date(), bars_fn=nw.drift.daily_bars, say=self.say,
                            push=lambda text: phone_mod.push(self.sd, text, phone=self.phone),
                            asks=nw.load_asks(self.sd)["asks"], verdicts=nw.todays_verdicts(self.sd, _ny().date()),
                            watch=hw["by_page"], earnings=ew["by_page"])
            self.fill_checks(nw)
        except Exception as e:
            self.say("daily review: could not be done (%s)" % t212.scrub(e, self.client._secrets))
        self.board(review)

    def board(self, review=None):
        """The evening strategy board (trader-broker/board.py): an HTML page, one card per strategy, sent to the
        phone as a file after the review. REPORT ONLY. A failure sends one short message; never stops the day."""
        try:
            mod("trader-broker", "board").run(self.sd, self.drift_cfg(), _ny().date(), phone=self.phone,
                                              say=self.say, review=review,
                                              push=lambda text: phone_mod.push(self.sd, text, phone=self.phone))
        except Exception as e:
            self.say("board: could not be done (%s)" % t212.scrub(e, self.client._secrets))

    def fill_checks(self, nw):
        """Each evening, REPORT ONLY: every drift and news fill against the price expected and the real market in the
        same minute (hold_slippage.py, Trading 212's order history read-only), then what each buy would have cost
        at 09:45, 10:00, 10:30 or with a limit order (entry_shadow.py). Never changes an order; never stops the day."""
        fc = self.drift_cfg().get("fill_checks")
        if not (isinstance(fc, dict) and fc.get("enabled") is True):
            return                  # off unless "fill_checks": {"enabled": true} (reads Trading 212's history and Yahoo)
        cache = {}

        def minutes(sym, day):
            key = (sym, str(day))
            if key not in cache:
                cache[key] = nw.drift.minute_bars(sym, day)
            return cache[key]
        today = _ny().date()
        try:
            hs = mod("trader-broker", "hold_slippage")
            got = hs.record(self.sd, today, fill_fn=nw.holdings_t212.fill_finder(self.client), minutes_fn=minutes,
                            say=self.say)
            if got.get("flag"):
                M = t212.messages()
                M.use(self.sd)
                phone_mod.push(self.sd, M.slippage_judged(got["flag"]), phone=self.phone)
        except Exception as e:
            self.say("slippage: could not be recorded (%s)" % t212.scrub(e, self.client._secrets))
        try:
            mod("trader-broker", "entry_shadow").run(self.sd, today, minutes, say=self.say)
        except Exception as e:
            self.say("entry shadow: could not be worked out (%s)" % str(e)[:200])

    def news_buy_due(self, ny):
        if self.state.get("news_buy") == self.state.get("day"):
            return False
        try:
            cfg = self.drift_cfg()
            nw = self.news()
            if not nw.active(cfg):
                return False
            h, m = _hm(nw.settings(cfg)["buy_at"], "09:35")
        except Exception:
            return False
        return ny >= ny.replace(hour=h, minute=m, second=0, microsecond=0)

    def news_buy_step(self):
        """The news buys (news_ideas.py), once a day, only with news.buy_enabled. Never stops the day."""
        self.state["news_buy"] = self.state.get("day")
        self.save()
        try:
            nw = self.news()
            cfg = self.drift_cfg()
            if not nw.active(cfg):
                return
            rate = self.rate()
            if not rate:
                self.fx_fresh()
                rate = self.rate()
            if not rate:
                raise PilotError("no GBP/USD rate in trader/fx.json")
            res = nw.buy_today(self.client, self.sd, cfg, _ny(), rate, self.drift_quote,
                               bool(self.state.get("paused")) or self.hold_pause() or False,
                               self.say, lambda text: phone_mod.push(self.sd, text, phone=self.phone))
            self.say("news buy: %s; bought %s; skipped %s" % (
                res["status"], ", ".join(b["symbol"] for b in res["bought"]) or "none",
                "; ".join("%s (%s)" % kv for kv in res["skipped"]) or "none"))
        except Exception as e:
            self.say("news buy step failed (nothing more is bought on news today): %s" % t212.scrub(e, self.client._secrets))
            phone_mod.push(self.sd, M.news_buy_failed(), phone=self.phone)

    def news_asks(self):
        """Send each waiting "sell it?" request (a news holding whose reason looks broken) with Approve and
        Reject. A request is only ever a question: nothing is sold here."""
        try:
            nw = self.news()
            for a in nw.asks_to_send(self.sd):
                mid = self.phone.send(M.news_sell_ask(a), [("Approve", "sa:%s:%s" % (a["id"], a["nonce"])),
                                                         ("Reject", "sr:%s:%s" % (a["id"], a["nonce"]))])
                nw.mark_sent(self.sd, a["id"], mid)
                self.say("asked on the phone: sell %s? (%s)" % (a["symbol"], a["why"]))
        except Exception as e:
            self.say("news sell requests: not sent (%s)" % t212.scrub(e, self.client._secrets))

    def sell_tap(self, u, ask_id, nonce, approve):
        """Your Approve or Reject on a "sell it?" request. Approve marks the holding for the guard, which sells
        it soon after the next US open (the 15:50 close is the backup); the autopilot itself never sells."""
        try:
            outcome, ask = self.news().answer(self.sd, ask_id, nonce, approve)
        except Exception as e:
            self.say("sell request %s: could not be answered (%s)" % (ask_id, t212.scrub(e, self.client._secrets)))
            self.phone.answer(u["id"], M.SELL_TAP["unknown"])
            return
        self.phone.answer(u["id"], M.SELL_TAP.get(outcome, M.SELL_TAP["unknown"]))
        if outcome in ("approved", "rejected"):
            self.say("sell request %s (%s): %s by you" % (ask_id, ask["symbol"], outcome))
            try:
                self.phone.edit(ask.get("message_id"), M.news_sell_end(M.news_sell_ask(ask), outcome))
            except phone_mod.PhoneError as e:
                self.say("could not update the phone message: %s" % e)

    # ------------------------------------------------------------ post-earnings drift (SHADOW, never an order)

    def drift_cfg(self):
        """The config as written (drift reads the universe itself), or {} when it cannot be read."""
        return t212._read_json(self.p("config.json"), {}) or {}

    def drift_scan(self):
        """Tomorrow's drift shortlist (trader-broker/drift.py), once a day, before the closing report.
        Shadow only: drift.py has no Trading 212 connection. Any error is reported and never stops the day."""
        if self.state.get("drift_scan") == self.state.get("day"):
            return
        self.state["drift_scan"] = self.state.get("day")
        self.save()
        try:
            drift = mod("trader-broker", "drift")
            cfg = self.drift_cfg()
            if not drift.enabled(cfg):
                return
            doc = drift.scan(self.sd, cfg)
            if doc is not None:
                self.say("drift scan (shadow): %s" % (doc.get("error") or "%d reports, %d qualified, %d shortlisted"
                                                      % (doc.get("rows", 0), doc.get("qualified", 0),
                                                         len(doc.get("shortlist") or []))))
        except Exception as e:
            self.say("drift scan failed (shadow, nothing affected): %s" % t212.scrub(e, self.client._secrets))

    def drift_resolve(self):
        """After the closing report: the drift log's virtual results. Never stops the day."""
        try:
            drift = mod("trader-broker", "drift")
            cfg = self.drift_cfg()
            if drift.enabled(cfg):
                self.say("drift: %d virtual results updated (shadow)" % drift.resolve(self.sd, cfg))
        except Exception as e:
            self.say("drift results failed (shadow, nothing affected): %s" % t212.scrub(e, self.client._secrets))

    def drift_buy(self):
        """trader-broker/drift_buy.py with this autopilot's own modules (one set of fakes in the tests)."""
        db = mod("trader-broker", "drift_buy")
        db.t212, db.allocation, db.drift = t212, allocation, mod("trader-broker", "drift")
        return db

    def drift_buy_due(self, ny):
        if self.state.get("drift_buy") == self.state.get("day"):
            return False
        try:
            cfg = self.drift_cfg()
            db = self.drift_buy()
            if not db.active(cfg):
                return False
            h, m = _hm(db.settings(cfg)["buy_at"], "09:33")
        except Exception:
            return False
        return ny >= ny.replace(hour=h, minute=m, second=0, microsecond=0)

    def drift_quote(self, sym):
        """A fresh quote (trader-alerts, the same as intraday) for a drift buy, or None."""
        self.run(["trader-alerts/alerts.py", "quote", sym, "--write", self.p("prices.json")], "a quote")
        doc = t212._read_json(self.p("prices.json"), {}) or {}
        px = t212._num((doc.get("prices") or {}).get(sym))
        d = (doc.get("detail") or {}).get(sym) or {}
        t = t212._iso_ts(d.get("time") or "") or t212._iso_ts(d.get("fetched") or "")
        if px and t is not None and 0 <= _now() - t <= 15 * 60:
            return px
        return None

    def drift_buy_step(self):
        """The morning drift buys (drift_buy.py), once a day, before the intraday window. Never stops the day."""
        self.state["drift_buy"] = self.state.get("day")
        self.save()
        try:
            db = self.drift_buy()
            cfg = self.drift_cfg()
            if not db.active(cfg):
                return
            rate = self.rate()
            if not rate:
                self.fx_fresh()
                rate = self.rate()
            if not rate:
                raise PilotError("no GBP/USD rate in trader/fx.json")
            res = db.buy_today(self.client, self.sd, cfg, _ny(), rate, self.drift_quote,
                               bool(self.state.get("paused")) or self.hold_pause() or False,
                               self.say, lambda text: phone_mod.push(self.sd, text, phone=self.phone))
            self.say("drift buy: %s; bought %s; skipped %s" % (
                res["status"], ", ".join(b["symbol"] for b in res["bought"]) or "none",
                "; ".join("%s (%s)" % kv for kv in res["skipped"]) or "none"))
        except Exception as e:
            self.say("drift buy step failed (nothing more is bought today): %s" % t212.scrub(e, self.client._secrets))
            phone_mod.push(self.sd, M.drift_failed(), phone=self.phone)

    def drift_sells(self):
        """After the close: DRIFT SELL for each drift position that was sold (sell date or stop). Read-only."""
        try:
            db = self.drift_buy()
            cfg = self.drift_cfg()
            if not db.drift_tickers(t212._read_json(self.p("state", "broker.json"), {}) or {}, self.client.env) \
                    and not db.load_jsonl(db.trades_path(self.sd)):
                return
            report = mod("trader-broker", "report")
            report.t212, report.tk = t212, tk
            for row, text in db.closed_since(self.client, self.sd, cfg, _ny().date(), report, self.rate()):
                phone_mod.push(self.sd, M.drift_sold(row), phone=self.phone)
                self.say(text)
        except Exception as e:
            self.say("drift sells: could not be checked (%s)" % t212.scrub(e, self.client._secrets))

    def drift_lines(self):
        """Drift holdings for /status and MARKET OPEN: day X of 20, gain or loss, stop, sell date."""
        try:
            db = self.drift_buy()
            if not db.drift_tickers(t212._read_json(self.p("state", "broker.json"), {}) or {}, self.client.env):
                return []                         # no drift buy ever: nothing to show, and no extra request
            rate = self.rate()
            if not rate:
                return []
            rows = db.read_holdings(self.client, self.sd, self.drift_cfg(), rate, _ny().date())
            return M.drift_holdings(rows)
        except Exception as e:
            self.say("drift holdings: no data (%s)" % t212.scrub(e, self.client._secrets))
            return ["\u26a0\ufe0f Couldn't read the few-weeks holdings just now."]

    def drift_due(self, ny):
        try:
            h, m = _hm((self.drift_cfg().get("drift") or {}).get("scan_at"), DRIFT_SCAN_AT)
        except Exception:
            h, m = _hm(DRIFT_SCAN_AT, DRIFT_SCAN_AT)
        return ny >= ny.replace(hour=h, minute=m, second=0, microsecond=0)

    def evidence_close(self, report):
        """After the closing report: today's virtual results, and every Friday the report."""
        try:
            n = evidence.resolve(self.sd, cfg=self.cfg)
            self.say("evidence: %d virtual results filled in" % n)
            ny = _ny()
            if evidence.due(self.cfg, ny.date().isoformat(), ny.weekday()):
                ok, _, r = evidence.send_report(self.client, self.sd, self.cfg, report, phone=self.phone)
                self.say("evidence report %s: %s" % ("sent" if ok else "NOT sent", r["status"]))
        except Exception as e:
            self.say("EVIDENCE REPORT (demo): could not be built (%s)" % t212.scrub(e, self.client._secrets))
            phone_mod.push(self.sd, M.report_failed("this week's summary"), phone=self.phone)

    # ------------------------------------------------------------ no internet

    def offline(self, next_cycle, step, last, summary_at):
        """Check every 2 minutes. Back within 30 minutes: carry on with the next scheduled cycle. Longer:
        buying is paused for the rest of the day (nothing is bought blind), and it keeps trying for the
        closing report. Once back, the phone is told what was missed. Returns the next cycle time."""
        self.net_down = False
        deadline = _now() + (summary_at - _ny()).total_seconds()
        w = net.wait_online(_sleep, _now, deadline=deadline, log=self.say, label="the autopilot")
        start = w["start"]
        paused = False
        if not w["ok"] and w["gave_up"]:
            paused = True
            self.state["paused"] = True
            self.state["paused_why"] = "no internet for %d minutes" % net.minutes(start, _now())
            self.save()
            self.say("AUTOPILOT OFFLINE for %d minutes: buying is PAUSED for the rest of today" % net.minutes(start, _now()))
            phone_mod.push(self.sd, M.offline_paused(net.minutes(start, _now())), phone=self.phone)
            w = net.wait_online(_sleep, _now, limit=max(0.0, deadline - _now()), deadline=deadline,
                                log=self.say, label="the autopilot")
        end = _now()
        slots, nc = [], next_cycle
        while nc <= _ny() and nc <= last:
            slots.append(nc.strftime("%H:%M"))
            nc += step
        missed = []
        if slots:
            missed.append("%d scan cycle%s (%s New York), so no tickets then" % (
                len(slots), "" if len(slots) == 1 else "s", ", ".join(slots)))
        extra = ["Anything bought or sold meanwhile is reported next."]
        if paused:
            extra.append("Buying stays paused for the rest of today because the outage lasted %d minutes or more. "
                         "Send /resume to start again." % (net.GIVE_UP_AFTER // 60))
        net.record(self.sd, "autopilot", start, end, missed, gave_up=paused)
        self.state["events"].append({"at": _ny().strftime("%H:%M"),
                                     "text": "offline %d min; missed %s" % (net.minutes(start, end), "; ".join(missed) or "nothing")})
        self.save()
        if w["ok"]:
            phone_mod.push(self.sd, M.back_online("The autopilot", net.hm(start), net.hm(end), net.minutes(start, end),
                                                  ["%d check%s for trades (%s New York)" % (
                                                      len(slots), "" if len(slots) == 1 else "s", ", ".join(slots))]
                                                  if slots else [], extra), phone=self.phone)
        return nc

    # ------------------------------------------------------------ always on: the phone at any hour

    def flush_phone(self):
        """Send what waited in the phone outbox, when there is any and the phone answers."""
        try:
            if (t212._read_json(phone_mod.outbox_path(self.sd), {}) or {}).get("items"):
                phone_mod.flush_outbox(self.phone, self.sd)
        except Exception as e:
            self.say("outbox not sent yet: %s" % e)

    def roll_day(self):
        if self.state.get("day") != _ny().date().isoformat():
            self.state = self._load_state()
            self.save()
            self.cfg = self.read_cfg()
            self.s = settings(self.cfg)

    def catch_up_briefing(self):
        """On a trading day, from 07:45 UK until the open: if the morning briefing has not started (the Mac was
        asleep at 07:30, say) or started over 40 minutes ago and never got through, run it. Once a day."""
        alerts = mod("trader-alerts", "alerts")
        ny = _ny()
        today = ny.date().isoformat()
        if not alerts.trading_day(ny.date())[0] or self.state.get("briefing_catchup") == today:
            return
        local = _local(_now())
        if (local.hour, local.minute) < BRIEFING_CATCHUP or (ny.hour, ny.minute) >= (9, 30):
            return
        mark = t212._read_json(self.p("state", "briefing.json"), {}) or {}
        if mark.get("sent") == today:
            return
        if mark.get("started") == today and _now() - float(mark.get("started_at") or 0) < 40 * 60:
            return
        self.state["briefing_catchup"] = today
        self.save()
        _spawn([sys.executable, os.path.join(HERE, "briefing.py"), "--state-dir", self.sd],
               os.path.join(self.sd, "logs", "briefing.log"))
        self.say("the morning briefing had not reached the phone: started it again")

    def catch_up_news(self):
        """A news run this Mac slept through (the 06:00 UK review, or the 08:30 New York update): start it now
        if it can still finish in time, else write it down as skipped. Each at most once a day. A run that did
        not finish is never bought on."""
        try:
            nw = self.news()
            cfg = self.drift_cfg()
            today = _ny().date().isoformat()
            for kind, what, why in nw.catch_up(self.sd, cfg, _utc(), _local(_now())):
                key = "news_catchup_" + kind
                if self.state.get(key) == today:
                    continue
                self.state[key] = today
                self.save()
                # started as its own process either way: it marks a late run as skipped and tells the phone
                _spawn([sys.executable, os.path.join(HERE, "news_ideas.py"), "run", "--kind", kind, "--state-dir", self.sd],
                       os.path.join(self.sd, "logs", "news.log"))
                self.say("news %s run: %s (%s)" % (kind, "had not started, so it was started now" if what == "run"
                                                   else "missed, and too late to finish in time", why))
        except Exception as e:
            self.say("news catch-up: %s" % t212.scrub(e, self.client._secrets))

    def universe_refresh(self):
        """The weekly universe build (trader-scanner/universe.py), in the background so the phone keeps
        answering. Due every universe.refresh_day after refresh_at (UK time on this Mac), or at the next
        chance outside market hours; a failed build is tried again after 6 hours."""
        alerts = mod("trader-alerts", "alerts")
        ny = _ny()
        session = bool(alerts.trading_day(ny.date())[0]) and (9, 0) <= (ny.hour, ny.minute) < (16, 30)
        try:
            ok, why = universe.due(self.read_cfg(), self.sd, _local(_now()), _now(), market_hours=session)
        except PilotError as e:
            ok, why = False, str(e)
        if not ok:
            return
        universe.mark_started(self.sd, _now())
        _spawn([sys.executable, os.path.join(ROOT, "trader-scanner", "universe.py"), "--state-dir", self.sd,
                "build", "--notify"], os.path.join(self.sd, "logs", "universe.log"))
        self.say("universe: %s, building it in the background" % why)

    def apply_budget(self):
        """account_budget: today's budget and loss limits from the account value, once a trading day."""
        ab = t212.budget_module()
        today = _ny().date().isoformat()
        try:
            if not ab.settings(self.cfg) or self.state.get("budget_day") == today:
                return
            value = t212._num((self.client.get(t212.SUMMARY) or {}).get("totalValue"))
            r, changed = ab.apply(value, self.p("config.json"), today)
        except (ab.BudgetError, t212.T212Error) as e:
            self.say("BUDGET NOT UPDATED (demo): %s. Yesterday's budget and limits stay." % t212.scrub(e, self.client._secrets))
            phone_mod.push(self.sd, M.budget_not_updated(), phone=self.phone, once_key="budget-" + today)
            return
        self.cfg = self.read_cfg()
        self.s = settings(self.cfg)
        self.state["budget_day"] = today
        self.save()
        self.say("budget %s: %s" % ("updated" if changed else "already set today", ab.plain(r).replace("\n", ";")))

    def budget_line(self):
        c = self.cfg
        last = ((c.get("account_budget") or {}).get("last") or {})
        f = last.get("figures") or {}
        if (c.get("account_budget") or {}).get("enabled") and f:
            return ("Budget (from the GBP {:,.2f} account on {}): invest up to GBP {:,.2f}, keep GBP {:,.2f} cash; "
                    "max loss GBP {:,.2f} a trade, GBP {:,.2f} a day{}".format(
                        f["account_value"], last.get("date"), f["invest_gbp"], f["cash_gbp"],
                        f["max_loss_per_trade_gbp"], f["max_daily_loss_gbp"],
                        " (capped by max_budget_gbp)" if f.get("capped") else ""))
        b = c.get("budget_gbp")
        return "Budget (fixed): GBP {}, cash buffer {}%, max loss GBP {} a trade, GBP {} a day".format(
            b, c.get("cash_buffer_pct"), c.get("max_loss_per_trade_gbp"), c.get("max_daily_loss_gbp"))

    def open_message(self, first=None, last=None):
        """The confirmation at the open: guard and autopilot running, what is held and its safety net."""
        g_ok, g_line = _guard_state(self.sd)
        if not g_ok:
            g_line = "NOT RUNNING, so nothing is checking the safety nets. Restart it (see CLAUDE.md)"
        aj = _launchd(AUTOPILOT_LABEL)

        def uk(ny):
            if ny is None:
                return None
            utc = tk.eastern_to_utc(ny.replace(tzinfo=None))
            return M.uk_clock(datetime.datetime.fromtimestamp(utc.replace(tzinfo=datetime.timezone.utc).timestamp()))
        return M.market_open(uk(_ny()), g_ok, g_line, aj["running"], self.s["auto_buy"], self.state.get("paused"),
                             self.holdings(), uk(first), uk(last), self.drift_lines(),
                             every=self.s["every_minutes"])

    def evidence_day(self):
        alerts = mod("trader-alerts", "alerts")
        try:
            start, _ = evidence.settings(self.cfg)
        except evidence.EvidenceError as e:
            return "but %s" % e
        d, today, n = datetime.date.fromisoformat(start), _ny().date(), 0
        while d <= today:
            n += 1 if alerts.trading_day(d)[0] else 0
            d += datetime.timedelta(days=1)
        return "forward test since %s, no end date, trading day %d" % (start, n)

    def serve(self, max_loops=None):
        """Always on (launchd keeps it alive): answer /status, /pause and /resume at any hour, deliver the outbox,
        catch up a missed briefing, and run each trading day."""
        alerts = mod("trader-alerts", "alerts")
        self.say("always on: the phone gets an answer at any hour")
        n = 0
        while max_loops is None or n < max_loops:
            n += 1
            self.beat()          # first, so a step that keeps failing (e.g. Trading 212 down) never stops it
            try:
                self.roll_day()
                self.flush_phone()
                self.catch_up_briefing()
                self.catch_up_news()
                self.universe_refresh()
                self.news_asks()
                st = alerts.market_status(_utc())
                if st.get("opens") and not self.state.get("summary_sent"):
                    self.day()
                    continue
                if getattr(self, "net_down", False):
                    self.net_down = False
                    _sleep(60)
                    continue
                self.listen(POLL_WAIT)
            except Exception as e:
                self.say("serve: %s; carrying on" % t212.scrub(e, self.client._secrets))
                _sleep(30)

    # ------------------------------------------------------------ the day

    def day(self):
        """Wait for the open, run the cycles, watch positions, answer taps, then the summary. One day."""
        alerts = mod("trader-alerts", "alerts")
        st = alerts.market_status(_utc())
        if not st.get("opens"):
            self.say("market closed today (%s): nothing to do" % (st.get("reason") or "closed"))
            return "closed"
        o_h, o_m = _hm(st["opens"], "09:30")
        c_h, c_m = _hm(st["closes"], "16:00")
        b_h, b_m = _hm(self.cfg.get("no_entries_before"), "09:45")
        a_h, a_m = _hm(self.cfg.get("no_entries_after"), "15:30")
        ny = _ny()
        open_at = ny.replace(hour=o_h, minute=o_m, second=0)
        close_at = ny.replace(hour=c_h, minute=c_m, second=0)
        first = ny.replace(hour=b_h, minute=b_m, second=0)
        last = min(ny.replace(hour=a_h, minute=a_m, second=0), close_at)
        e_h, e_m = _hm((self.cfg.get("eod_close") or {}).get("at"), EOD_DEFAULT)
        e_h, e_m = t212.eod_time((e_h, e_m), ny.date()) or (e_h, e_m)     # 12:50 on a 1:00 p.m. early close
        summary_at = min(ny.replace(hour=e_h, minute=e_m, second=0), close_at) + datetime.timedelta(minutes=REPORT_AFTER)
        if ny >= summary_at:
            if not self.state.get("summary_sent"):
                self.send_summary()
            return "after the close"
        self.apply_budget()
        if ny < open_at:
            self.say("waiting for the open (%s New York); answering the phone meanwhile" % st["opens"])
            while _ny() < open_at:
                self.beat()
                self.flush_phone()
                self.catch_up_briefing()
                self.catch_up_news()
                if getattr(self, "net_down", False):
                    self.net_down = False
                    _sleep(min(60.0, max(1.0, (open_at - _ny()).total_seconds())))
                    continue
                self.listen(int(max(1, min(POLL_WAIT, (open_at - _ny()).total_seconds() + 5))))
        self.cfg = self.read_cfg()
        if self.state.get("start_value") is None:
            try:
                self.state["start_value"] = t212._num((self.client.get(t212.SUMMARY) or {}).get("totalValue"))
            except t212.T212Error:
                pass
            self.save()
        if self.state.get("open_sent") != self.state["day"]:
            self.holdings_match()                   # report only: the record against Trading 212, before the open message
            phone_mod.push(self.sd, self.open_message(first, last), phone=self.phone)
            self.state["open_sent"] = self.state["day"]
            self.save()
        step = datetime.timedelta(minutes=self.s["every_minutes"])
        next_cycle = first
        last_pos = 0
        while True:
            ny = _ny()
            if ny >= summary_at:
                break
            self.beat()
            self.expire()
            if getattr(self, "net_down", False):
                next_cycle = self.offline(next_cycle, step, last, summary_at)
                continue
            if self.drift_buy_due(ny):
                self.drift_buy_step()                   # drift buys first each morning, before 09:45
            if self.news_buy_due(ny):
                self.news_buy_step()                    # then news buys (only with news.buy_enabled)
            self.news_asks()
            if ny >= next_cycle and next_cycle <= last:
                try:
                    self.cycle_started = _now()
                    line = self.cycle()
                    took = _now() - self.cycle_started
                    self.say("cycle (%dm %02ds): %s" % (took // 60, took % 60, line))
                    self.slow_cycle(took)
                except (PilotError, t212.T212Error) as e:
                    self.say("cycle failed: %s" % t212.scrub(e, self.client._secrets))
                    if getattr(e, "network", False) and not net.online():
                        self.net_down = True
                while next_cycle <= ny:
                    next_cycle += step
            if self.drift_due(ny) and self.state.get("drift_scan") != self.state.get("day"):
                self.drift_scan()
            if _now() - last_pos >= POSITIONS_EVERY and ny < close_at + datetime.timedelta(minutes=2):
                self.watch_positions()
                last_pos = _now()
            self.listen(POLL_WAIT)
        self.expire()
        if not self.state.get("summary_sent"):
            self.send_summary()
        return "done"


# ---------------------------------------------------------------- command line

def make_client(state_dir, environ):
    env = t212.pick_env(False, environ)          # T212_ENV=live without --live is refused here
    if env != AUTOPILOT_ENV:
        raise PilotError("demo only")
    key, secret = t212.credentials(environ)
    c = t212.Client(env, key, secret, state_dir=state_dir)
    c.environ = environ
    return c


def main(argv=None, environ=None):
    ap = argparse.ArgumentParser(description="Autopilot (demo only): tickets to your phone, placed on your Approve.")
    ap.add_argument("--state-dir", default=os.path.join(ROOT, "trader"))
    sub = ap.add_subparsers(dest="cmd")
    sub.required = True
    sub.add_parser("run", help="the trading day: wait for the open, cycles, taps, fills, summary")
    sub.add_parser("cycle", help="one cycle now, then wait for your tap until the ticket expires")
    sub.add_parser("report", help="send today's closing report to your phone now")
    sub.add_parser("summary", help="the same as report")
    s = sub.add_parser("status", help="what it has done today")
    s.add_argument("--send", action="store_true", help="also send it to the phone")
    o = sub.add_parser("open-check", help="the market-open confirmation, now")
    o.add_argument("--send", action="store_true", help="send it to the phone")
    sub.add_parser("serve", help="always on: answer the phone at any hour and run each trading day (launchd)")
    a = ap.parse_args(argv)
    environ = os.environ if environ is None else environ
    client = None
    try:
        client = make_client(a.state_dir, environ)
        phone = phone_mod.open_phone(a.state_dir, environ)
        cfg = t212.with_universe(tk.read_config(os.path.join(a.state_dir, "config.json")), a.state_dir)
        problems = check_ready(cfg, client.env, phone)
        if problems and a.cmd == "serve" and phone is not None:
            wallpaper_reporter(a.state_dir, environ, client, lambda text: None).stopped()   # not trading
            hexworld.Reporter(*hexworld.address(environ)).report("needs_you", hexworld.NOT_READY, minutes=15, wait=True)
            return serve_unready(a.state_dir, client, phone, problems, environ)
        if problems:
            raise PilotError("not starting:\n  - " + "\n  - ".join(problems))
        pilot = Pilot(client, phone, a.state_dir)
        if a.cmd == "serve":
            pilot.hb = heartbeat.Heartbeat(heartbeat.url_from(environ, heartbeat.SERVE_ENV))
            pilot.wp = wallpaper_reporter(a.state_dir, environ, client, pilot.say)
            pilot.hx = hexworld.Reporter(*hexworld.address(environ), log=pilot.say)
            stop_on_sigterm()
            try:
                pilot.serve()
            finally:
                pilot.wp.stopped()               # the wallpaper shows "stopped"; at most a few seconds
            return 0
        if a.cmd == "open-check":
            text = "\U0001f9ea <b>Test, not the real open</b>\n" + pilot.open_message()
            print(M.plain(text))
            if a.send:
                pilot.phone.send(text)
            return 0
        if a.cmd == "status":
            text = pilot.status_text()
            print(M.plain(text))
            print(M.plain(pilot.status_extra()))
            if a.send:
                pilot.phone.send(text)
            print("keep-awake: %s; %s" % (_keep_awake()[1], _on_mains()[1]))
            if not _on_mains()[0]:
                print("WARNING: %s" % _on_mains()[1])
            for t in pilot.state["tickets"]:
                print("  %s %s %s: %s" % (t["id"], t["symbol"], t["order"].get("qty"), t["status"]))
            return 0
        if a.cmd in ("report", "summary"):
            pilot.send_summary()
            return 0
        if a.cmd == "cycle":
            pilot.say("cycle: " + pilot.cycle())
            while pilot.pending():
                pilot.listen(POLL_WAIT)
                pilot.expire()
            return 0
        pilot.day()
        return 0
    except (PilotError, t212.T212Error, tk.TicketError, phone_mod.PhoneError) as e:
        msg = t212.scrub(e, client._secrets) if client else str(e)
        sys.stderr.write("autopilot: %s\n" % msg)
        phone_mod.push(a.state_dir, M.stopped(), environ=environ)
        if a.cmd == "serve":                         # the island shows HELP!; launchd starts it again
            hexworld.Reporter(*hexworld.address(environ)).report("needs_you", hexworld.STOPPED, minutes=15, wait=True)
        return 2


def wallpaper_reporter(state_dir, environ, client, log):
    url, key = wallpaper.address(environ)
    return wallpaper.Reporter(url, key, os.path.join(state_dir, "state", "wallpaper.json"), log=log,
                              mode="Practice" if client.env == AUTOPILOT_ENV else "Live")


def stop_on_sigterm():
    """launchd stops the autopilot with SIGTERM: turn it into a normal exit, so the "stopped" status is sent."""
    def stop(signum, frame):
        raise SystemExit(0)
    try:
        signal.signal(signal.SIGTERM, stop)
    except (ValueError, OSError):
        pass


def serve_unready(state_dir, client, phone, problems, environ, max_loops=None):
    """Not ready to trade, but still on: answer every command with the reason, re-check every 5 minutes,
    and say so on the phone once a day (not on every launchd restart)."""
    why = "Autopilot NOT RUNNING (demo):\n  - " + "\n  - ".join(problems)
    sys.stderr.write("autopilot: %s\n" % why)
    mark = os.path.join(state_dir, "state", "autopilot-unready.json")
    today = _ny().date().isoformat()
    if (t212._read_json(mark, {}) or {}).get("day") != today:
        phone_mod.push(state_dir, M.not_running(problems), phone=phone)
        t212._write_json(mark, {"day": today})
    started, n = _now(), 0
    while (max_loops is None or n < max_loops) and _now() - started < 300:
        n += 1
        try:
            for u in phone.updates(wait=POLL_WAIT):
                if u["kind"] == "text":
                    phone.send(M.not_running(problems))
                elif u["kind"] == "tap":
                    phone.answer(u["id"], M.TAP["not_running"])
        except phone_mod.PhoneError:
            _sleep(60)
    return 3                                     # launchd starts it again: the checks run afresh


if __name__ == "__main__":
    sys.exit(main())
