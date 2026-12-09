"""Tests for chargebot. Run: python3 -m unittest -v (from this folder)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, time, timedelta, timezone
from unittest import mock
from zoneinfo import ZoneInfo

import chargebot as cb

TZ = ZoneInfo("America/Toronto")

# Shape of a real ChargeLab charger response, with identifying details removed.
CHARGER = {
    "chargerId": "charger-1",
    "name": "ABC-12",
    "type": "Level 2",
    "location": {"timeZone": "America/Toronto"},
    "ports": [{"portId": "1", "status": "AVAILABLE", "connectorTypes": ["J1772"]}],
    "currentPrice": {
        "currency": "CAD",
        "flatRate": 0.0,
        "idleRate": 0.0,
        "ratePerKilowattHour": 0.0,
        "ratePerEffectiveHour": 3.0,
        "ratePerHourPluggedIn": 0.0,
        "pricingType": "BILLED_BY_EFFECTIVE_CHARGING_TIME",
        "unitPrice": 3.0,
    },
    "priceSchedule": {
        "type": "TIERED",
        "dayPrices": [],
        "tierPrices": [
            {"unitPrice": 3, "currency": "CAD", "pricingType": "BILLED_BY_EFFECTIVE_CHARGING_TIME", "duration": 18000, "durationUnit": "SECONDS"},
            {"unitPrice": 3, "currency": "CAD", "pricingType": "BILLED_BY_TIME_PLUGGED_IN", "duration": 0, "durationUnit": "SECONDS"},
        ],
    },
}


def local(h, m=0, day=8):
    return datetime(2026, 12, day, h, m, tzinfo=TZ).astimezone(timezone.utc)


def session_json(start_local, energy=0.0, cost=0.0, status="CHARGING", stop=False, sid="sess-1"):
    return {
        "sessionId": sid,
        "chargerId": "charger-1",
        "portId": "1",
        "createTime": start_local.astimezone(TZ).isoformat(timespec="milliseconds") + "[America/Toronto]",
        "status": status,
        "runningTotals": {"cost": cost, "currency": "CAD", "consumedEnergyKilowattHours": energy},
        "idleFeeStatus": "NOT_IMPOSED",
        "stopInitiated": stop,
    }


def make_engine(**overrides):
    # Pin the cadence these timelines were written for; DefaultScheduleTests covers the defaults.
    overrides = {"remind_before": (30, 10), "nag_every": 15, "sms_from_minutes_before": 10, **overrides}
    cfg = cb.Config(charger_name="ABC-12", **overrides)
    pricing = cb.parse_pricing(CHARGER, cfg)
    state = {"version": 1, "session": None, "last_seen_available": None}
    return cb.Engine(cfg, state, pricing, TZ, "https://charge.id/abc-12")


def run_timeline(engine, start, end, port_at, session_at=None, step=5):
    """Tick every `step` minutes; returns [(local HH:MM, note_or_action)]."""
    out = []
    t = start
    while t <= end:
        session = session_at(t) if session_at else None
        for action in engine.tick(t, port_at(t), session):
            if isinstance(action, cb.StopSession):
                out.append((t.astimezone(TZ).strftime("%H:%M"), action))
                for note in engine.after_stop(t, session, ok=True):
                    out.append((t.astimezone(TZ).strftime("%H:%M"), note))
            else:
                out.append((t.astimezone(TZ).strftime("%H:%M"), action))
        t += timedelta(minutes=step)
    return out


def kinds(events):
    return [(when, getattr(a, "kind", "STOP")) for when, a in events]


class ParsingTests(unittest.TestCase):
    def test_parse_chargelab_timestamp(self):
        dt = cb.parse_ts("2026-12-08T12:49:42.352-05:00[America/Toronto]")
        self.assertEqual(dt.astimezone(timezone.utc), datetime(2026, 12, 8, 17, 49, 42, 352000, tzinfo=timezone.utc))
        self.assertEqual(cb.parse_ts("2026-12-08T17:49:42Z").hour, 17)
        self.assertEqual(cb.parse_ts("2026-12-08T17:49:42.1-05:00").microsecond, 100000)

    def test_tiered_pricing(self):
        p = cb.parse_pricing(CHARGER, cb.Config())
        self.assertEqual(p.window_s, 18000)
        self.assertEqual(p.over_rate, 3.0)
        self.assertEqual(p.charging_rate, 3.0)
        self.assertEqual(p.currency, "CAD")
        self.assertIn("First 5h", p.describe())

    def test_pricing_overrides(self):
        p = cb.parse_pricing(CHARGER, cb.Config(window_minutes=240, over_rate=2.5))
        self.assertEqual((p.window_s, p.over_rate, p.source), (14400, 2.5, "override"))

    def test_pricing_without_plugged_in_tier(self):
        charger = dict(CHARGER, priceSchedule={"type": "TIERED", "tierPrices": [CHARGER["priceSchedule"]["tierPrices"][0] | {"duration": 0}]})
        self.assertIsNone(cb.parse_pricing(charger, cb.Config()).window_s)

    def test_quiet_hours(self):
        self.assertEqual(cb.parse_quiet_hours(None), (time(0), time(8)))
        self.assertEqual(cb.parse_quiet_hours("22:30 - 6:45"), (time(22, 30), time(6, 45)))
        self.assertIsNone(cb.parse_quiet_hours("off"))
        with self.assertRaises(cb.ConfigError):
            cb.parse_quiet_hours("late")

    def test_session_from_api(self):
        s = cb.SessionInfo.from_api(session_json(local(12, 49), energy=20.26, cost=12.01))
        self.assertEqual(s.start, local(12, 49))
        self.assertTrue(s.active)
        self.assertEqual((s.energy_kwh, s.cost), (20.26, 12.01))
        self.assertFalse(cb.SessionInfo.from_api(session_json(local(12, 49), status="COMPLETED")).active)

    def test_parse_login(self):
        self.assertEqual(cb.parse_login("abc"), ("abc", None))
        self.assertEqual(cb.parse_login('{"refresh_token": "r", "device_key": "d"}'), ("r", "d"))
        with self.assertRaises(cb.AuthError):
            cb.parse_login('{"nope": 1}')

    def test_sms_safe(self):
        self.assertEqual(cb.sms_safe("⚠️ Unplug now: $3.00/hr has started"), "Unplug now: $3.00/hr has started")
        self.assertEqual(cb.sms_safe("💸 Still plugged in · 45m over"), "Still plugged in - 45m over")

    def test_formatting(self):
        self.assertEqual(cb.fmt_clock(local(17, 49), TZ), "5:49 PM")
        self.assertEqual(cb.fmt_clock(local(0, 5), TZ), "12:05 AM")
        self.assertEqual(cb.fmt_clock(local(7, 0), TZ), "7 AM")
        self.assertEqual(cb.fmt_dur(timedelta(minutes=252)), "4h 12m")
        self.assertEqual(cb.fmt_dur(timedelta(minutes=45)), "45m")


class BasicModeTests(unittest.TestCase):
    """No charge.id login: only the public charger status is known."""

    def test_full_afternoon(self):
        engine = make_engine(quiet_hours=None)
        port = lambda t: "SESSION" if local(12, 50) <= t < local(18, 20) else "AVAILABLE"
        events = run_timeline(engine, local(12, 0), local(18, 30), port)
        self.assertEqual(
            kinds(events),
            [
                ("12:50", "start"),
                ("17:15", "before-30"),  # start assumed 12:45 (last "available" check) -> deadline 17:45
                ("17:35", "before-10"),
                ("17:45", "deadline"),
                ("18:00", "over"),
                ("18:15", "over"),
                ("18:20", "summary"),
            ],
        )
        notes = dict(events)
        self.assertEqual(notes["12:50"].title, "🔌 Unplug by ~5:45 PM")
        self.assertEqual(notes["12:50"].message, "Then $3/hr.")
        self.assertEqual(notes["17:45"].priority, 5)
        self.assertEqual(notes["18:15"].title, "💸 30m over · ~$1.50")
        self.assertEqual(notes["18:15"].message, "+$3/hr until you unplug.")
        self.assertEqual(notes["18:20"].title, "🔓 Session ended · ~$1.75 in fees")
        self.assertFalse(any(n.sms for _, n in events))  # SMS not configured

    def test_unplugged_in_time_has_no_fees(self):
        engine = make_engine(quiet_hours=None)
        port = lambda t: "SESSION" if local(12, 50) <= t < local(16, 0) else "AVAILABLE"
        events = run_timeline(engine, local(12, 0), local(16, 30), port)
        self.assertEqual(kinds(events), [("12:50", "start"), ("16:00", "summary")])
        self.assertEqual(events[-1][1].title, "🔓 Session ended · no fees")

    def test_sms_escalation(self):
        engine = make_engine(quiet_hours=None, twilio_sid="AC1", twilio_token="t", twilio_from="+1", sms_to="+2")
        port = lambda t: "SESSION" if local(12, 50) <= t < local(18, 30) else "AVAILABLE"
        events = run_timeline(engine, local(12, 0), local(18, 30), port)
        sms = {when: n.sms for when, n in events}
        self.assertEqual(
            sms,
            {"12:50": False, "17:15": False, "17:35": True, "17:45": True, "18:00": False, "18:15": True, "18:30": False},
        )

    def test_missed_checks_send_only_the_most_urgent(self):
        engine = make_engine(quiet_hours=None)
        engine.tick(local(12, 45), "AVAILABLE", None)
        self.assertEqual([n.kind for n in engine.tick(local(12, 50), "SESSION", None)], ["start"])
        # The scheduler stalls for five hours.
        notes = engine.tick(local(17, 50), "SESSION", None)
        self.assertEqual([n.kind for n in notes], ["deadline"])
        self.assertEqual(engine.tick(local(17, 55), "SESSION", None), [])
        self.assertEqual([n.kind for n in engine.tick(local(18, 5), "SESSION", None)], ["over"])

    def test_session_already_running_when_bot_starts(self):
        engine = make_engine(quiet_hours=None)
        notes = engine.tick(local(19, 50), "SESSION", None)
        self.assertEqual(notes[0].kind, "start")
        self.assertIn("Spotted late", notes[0].message)

    def test_offline_charger_keeps_reminding(self):
        engine = make_engine(quiet_hours=None)
        engine.tick(local(12, 45), "AVAILABLE", None)
        engine.tick(local(12, 50), "SESSION", None)
        self.assertEqual([n.kind for n in engine.tick(local(17, 45), "OFFLINE", None)], ["deadline"])

    def test_unknown_status_with_nothing_tracked_is_ignored(self):
        engine = make_engine()
        self.assertEqual(engine.tick(local(12, 0), "OFFLINE", None), [])
        self.assertIsNone(engine.state["session"])


class DefaultScheduleTests(unittest.TestCase):
    def test_defaults_are_1h_30m_15m_then_every_10(self):
        with mock.patch.dict(os.environ, {"CHARGER_NAME": "ABC-12"}, clear=True):
            cfg = cb.Config.from_env()
        self.assertEqual((cfg.remind_before, cfg.nag_every, cfg.sms_from_minutes_before), ((60, 30, 15), 10, 15))
        cfg.quiet_hours = None
        cfg.twilio_sid, cfg.twilio_token, cfg.twilio_from, cfg.sms_to = "AC1", "t", "+1", "+2"
        engine = cb.Engine(cfg, {"version": 1, "session": None}, cb.parse_pricing(CHARGER, cfg), TZ, "https://charge.id/abc-12")
        port = lambda t: "SESSION" if local(12, 50) <= t < local(18, 20) else "AVAILABLE"
        events = run_timeline(engine, local(12, 0), local(18, 20), port)
        self.assertEqual(
            [(w, n.kind, n.sms) for w, n in events],
            [
                ("12:50", "start", False),  # deadline ~17:45
                ("16:45", "before-60", False),
                ("17:15", "before-30", False),
                ("17:30", "before-15", True),
                ("17:45", "deadline", True),
                ("17:55", "over", False),  # nags every 10 min; texts at most every 30
                ("18:05", "over", False),
                ("18:15", "over", True),
                ("18:20", "summary", False),
            ],
        )


class QuietHoursTests(unittest.TestCase):
    def test_default_midnight_to_8am(self):
        engine = make_engine(quiet_hours=cb.Config().quiet_hours)
        port = lambda t: "SESSION" if t >= local(21, 0) else "AVAILABLE"
        events = run_timeline(engine, local(20, 50), local(8, 30, day=9), port)
        notes = dict(events)
        self.assertEqual(notes["21:00"].message, "Then $3/hr. That's after 12 AM: ~$18.25 by 8 AM if left in.")  # 1:55-8 AM
        self.assertEqual(notes["23:45"].kind, "bedtime")
        self.assertEqual(notes["01:25"].priority, 2)  # silent after midnight
        self.assertEqual(notes["08:00"].kind, "over")  # first loud nag at 8 AM
        self.assertEqual(notes["08:00"].priority, 5)

    def test_overnight_window(self):
        engine = make_engine(quiet_hours=(time(23), time(7)))
        port = lambda t: "SESSION" if t >= local(21, 0) else "AVAILABLE"
        events = run_timeline(engine, local(20, 50), local(7, 30, day=9), port)
        self.assertEqual(
            kinds(events),
            [
                ("21:00", "start"),  # start ~20:55 -> deadline ~01:55
                ("22:45", "bedtime"),
                ("01:25", "before-30"),
                ("01:45", "before-10"),
                ("01:55", "deadline"),
                ("07:00", "over"),  # nothing during quiet hours, then a nag first thing
                ("07:15", "over"),
                ("07:30", "over"),
            ],
        )
        notes = dict(events)
        self.assertEqual(notes["21:00"].message, "Then $3/hr. That's after 11 PM: ~$15.25 by 7 AM if left in.")  # 1:55-7 AM = 5h05m
        self.assertEqual(notes["22:45"].priority, 4)
        for when in ("01:25", "01:45", "01:55"):
            self.assertEqual(notes[when].priority, 2, when)  # silent while you sleep
        self.assertEqual(notes["07:00"].priority, 5)
        self.assertIn("5h 5m over", notes["07:00"].title)
        self.assertEqual(notes["22:45"].message, "Free until ~1:55 AM. ~$15.25 by 7 AM if left in.")


class LoggedInTests(unittest.TestCase):
    """With a charge.id login: exact start time, energy and cost."""

    def charging_until(self, done_at, start=None):
        start = start or local(12, 49)

        def session_at(t):
            minutes = (min(t, done_at) - start).total_seconds() / 60
            energy = max(0.0, minutes) * 0.139  # about 8.3 kW
            return cb.SessionInfo.from_api(session_json(start, energy=round(energy, 3), cost=round(energy * 0.36, 2)))

        return session_at

    def test_done_then_reminders(self):
        engine = make_engine(quiet_hours=None)
        port = lambda t: "SESSION" if local(12, 50) <= t < local(18, 0) else "AVAILABLE"
        sess = self.charging_until(local(15, 20))
        events = run_timeline(engine, local(12, 50), local(18, 0), port, lambda t: sess(t) if port(t) == "SESSION" else None)
        self.assertEqual(
            kinds(events),
            [
                ("12:50", "start"),
                ("15:30", "done"),  # energy flat for 10 minutes
                ("17:20", "before-30"),  # exact deadline 17:49
                ("17:40", "before-10"),
                ("17:50", "deadline"),
                ("18:00", "summary"),
            ],
        )
        notes = dict(events)
        self.assertEqual(notes["12:50"].title, "🔌 Unplug by 5:49 PM")  # no "~": exact time
        self.assertEqual(notes["15:30"].title, "✅ Charging done")
        self.assertRegex(notes["15:30"].message, r"^\d+\.\d kWh · \$\d+\.\d\d\. Free until 5:49 PM\.$")
        self.assertEqual(notes["17:20"].message, "Free until 5:49 PM.")
        self.assertIn("sessionId=sess-1", notes["12:50"].url)

    def test_still_charging_after_window_is_lower_priority(self):
        engine = make_engine(quiet_hours=None, twilio_sid="AC1", twilio_token="t", twilio_from="+1", sms_to="+2")
        sess = self.charging_until(local(23, 0))
        events = run_timeline(engine, local(12, 50), local(18, 20), lambda t: "SESSION", sess)
        notes = dict(events)
        self.assertIn("Still charging", notes["17:50"].message)
        self.assertEqual(notes["18:05"].kind, "over")
        self.assertEqual(notes["18:05"].priority, 4)
        self.assertFalse(notes["18:05"].sms)


class AutoStopTests(unittest.TestCase):
    def setUp(self):
        self.start = local(12, 49)

    def session_at_factory(self, cost_after_stop):
        stopped = {"at": None}
        start = self.start

        def session_at(t):
            minutes = (min(t, local(15, 20)) - start).total_seconds() / 60
            energy = round(minutes * 0.139, 3)
            cost = round(energy * 0.36, 2)
            if stopped["at"]:
                extra = cost_after_stop(t - stopped["at"])
                return cb.SessionInfo.from_api(session_json(start, energy, cost + extra, status="COMPLETED", stop=True), active=False)
            return cb.SessionInfo.from_api(session_json(start, energy, cost))

        return session_at, stopped

    def run_with_stop(self, cost_after_stop, end):
        engine = make_engine(quiet_hours=None, auto_stop=True)
        session_at, stopped = self.session_at_factory(cost_after_stop)
        events = []
        t = local(12, 50)
        while t <= end:
            s = session_at(t)
            for a in engine.tick(t, "SESSION", s):
                if isinstance(a, cb.StopSession):
                    events.append((t.astimezone(TZ).strftime("%H:%M"), a))
                    stopped["at"] = t
                    events += [(t.astimezone(TZ).strftime("%H:%M"), n) for n in engine.after_stop(t, s, ok=True)]
                else:
                    events.append((t.astimezone(TZ).strftime("%H:%M"), a))
            t += timedelta(minutes=5)
        return engine, events

    def test_stop_just_before_window_closes(self):
        engine, events = self.run_with_stop(lambda dt: 0.0, local(19, 0))
        self.assertEqual(
            kinds(events),
            [
                ("12:50", "start"),
                ("15:30", "done"),
                ("17:20", "before-30"),
                ("17:40", "before-10"),
                ("17:45", "STOP"),
                ("17:45", "stopped"),
                ("18:00", "stop_confirmed"),  # cost flat for 15 minutes
            ],
        )
        stopped = next(n for _, n in events if getattr(n, "kind", "") == "stopped")
        self.assertEqual(stopped.title, "🛑 Session stopped")
        self.assertEqual(events[-1][1].title, "✅ Billing stopped")
        self.assertEqual(events[-1][1].message, "Total $7.56. Unplug whenever.")
        self.assertTrue(engine.state["session"]["stop_effective"])
        # Unplugging later: no fees, because billing ended at the stop.
        notes = engine.tick(local(21, 0), "AVAILABLE", None)
        self.assertEqual(notes[0].title, "🔓 Session ended · no fees")

    def test_meter_keeps_running_after_stop(self):
        engine, events = self.run_with_stop(lambda dt: dt.total_seconds() / 3600 * 3.0, local(18, 10))
        ks = kinds(events)
        self.assertIn(("17:45", "STOP"), ks)
        self.assertIn(("17:50", "stop_ineffective"), ks)
        self.assertTrue(engine.state["auto_stop_disabled"])
        # Normal reminders resume straight away.
        self.assertIn(("17:50", "deadline"), ks)
        self.assertIn(("18:05", "over"), ks)

    def test_failed_lookup_after_stop_is_not_taken_as_success(self):
        engine = make_engine(quiet_hours=None, auto_stop=True)
        idle = cb.SessionInfo.from_api(session_json(self.start, 20.0, 7.2))
        engine.tick(local(17, 30), "SESSION", idle)
        engine.tick(local(17, 45), "SESSION", idle)
        engine.after_stop(local(17, 45), idle, ok=True)
        engine.session_lookup_ok = False
        self.assertEqual(engine.tick(local(17, 50), "SESSION", None), [])
        self.assertIsNone(engine.state["session"]["stop_effective"])
        engine.session_lookup_ok = True
        notes = engine.tick(local(17, 55), "SESSION", None)  # really gone now
        self.assertEqual([n.kind for n in notes], ["stop_confirmed"])

    def test_no_stop_while_still_charging(self):
        engine = make_engine(quiet_hours=None, auto_stop=True)
        start = self.start

        def charging(t):
            energy = round((t - start).total_seconds() / 60 * 0.139, 3)
            return cb.SessionInfo.from_api(session_json(start, energy, energy * 0.36))

        events = run_timeline(engine, local(12, 50), local(18, 30), lambda t: "SESSION", charging)
        self.assertFalse(any(isinstance(a, cb.StopSession) for _, a in events))

    def test_failed_stop_is_not_retried(self):
        engine = make_engine(quiet_hours=None, auto_stop=True)
        start = self.start
        idle = lambda t: cb.SessionInfo.from_api(session_json(start, 20.0, 7.2))
        engine.tick(local(17, 30), "SESSION", idle(local(17, 30)))
        actions = engine.tick(local(17, 45), "SESSION", idle(local(17, 45)))
        self.assertTrue(any(isinstance(a, cb.StopSession) for a in actions))
        notes = engine.after_stop(local(17, 45), idle(local(17, 45)), ok=False, error="HTTP 403")
        self.assertEqual(notes[0].kind, "stop_failed")
        self.assertFalse(any(isinstance(a, cb.StopSession) for a in engine.tick(local(17, 50), "SESSION", idle(local(17, 50)))))


class FakeHttp:
    def __init__(self, routes):
        self.routes = routes  # list of (method, url_contains, status, body)
        self.calls = []

    def request(self, method, url, headers=None, body=None, label="request"):
        self.calls.append({"method": method, "url": url, "headers": headers or {}, "body": body, "label": label})
        for m, needle, status, payload in self.routes:
            if m == method and needle in url:
                data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                return status, data
        return 404, b"{}"


class RunTickTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = os.path.join(self.tmp.name, "state", "s.json")
        self.env = mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "false"})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def charger_with(self, status):
        charger = json.loads(json.dumps(CHARGER))
        charger["ports"][0]["status"] = status
        return {"entities": [charger]}

    def test_basic_mode_sends_push(self):
        cfg = cb.Config(charger_name="ABC-12", ntfy_topic="my-secret-topic", quiet_hours=None)
        http = FakeHttp([("GET", "/core/v1/chargers", 200, self.charger_with("AVAILABLE")), ("POST", "ntfy.sh", 200, {})])
        with contextlib.redirect_stdout(io.StringIO()):
            cb.run_tick(cfg, self.state, http=http, now=local(12, 45))
            http.routes[0] = ("GET", "/core/v1/chargers", 200, self.charger_with("SESSION"))
            cb.run_tick(cfg, self.state, http=http, now=local(12, 50))
        lookup = http.calls[0]
        self.assertIn("filter_eq%5Bname%5D=ABC-12", lookup["url"])
        self.assertIn("role=DRIVER", lookup["url"])
        pushes = [c for c in http.calls if c["method"] == "POST"]
        self.assertEqual(len(pushes), 1)
        payload = json.loads(pushes[0]["body"])
        self.assertEqual(payload["topic"], "my-secret-topic")
        self.assertEqual(payload["click"], "https://charge.id/abc-12")
        self.assertIn("Unplug by", payload["title"])
        with open(self.state, encoding="utf-8") as fh:
            saved = json.load(fh)
        self.assertEqual(saved["session"]["sent"], ["start"])

    def test_logged_in_flow_and_auto_stop(self):
        cfg = cb.Config(charger_name="ABC-12", ntfy_topic="t", chargelab_login='{"refresh_token":"R","device_key":"D"}', auto_stop=True, quiet_hours=None)
        idle = session_json(local(12, 49), energy=20.0, cost=7.2)
        http = FakeHttp(
            [
                ("GET", "/core/v1/chargers", 200, self.charger_with("SESSION")),
                ("POST", "cognito-idp.us-east-1.amazonaws.com", 200, {"AuthenticationResult": {"AccessToken": "ACCESS"}}),
                ("GET", "/core/v1/sessions?", 200, {"entities": [idle]}),
                ("POST", "/stop", 200, {}),
                ("POST", "ntfy.sh", 200, {}),
            ]
        )
        with contextlib.redirect_stdout(io.StringIO()):
            cb.run_tick(cfg, self.state, http=http, now=local(17, 30))
            cb.run_tick(cfg, self.state, http=http, now=local(17, 45))
        auths = [c for c in http.calls if "cognito" in c["url"]]
        self.assertEqual(len(auths), 1)  # the access token is reused on the second check
        self.assertEqual(auths[0]["headers"]["X-Amz-Target"], "AWSCognitoIdentityProviderService.GetTokensFromRefreshToken")
        self.assertEqual(json.loads(auths[0]["body"]), {"ClientId": cb.DEFAULT_COGNITO_CLIENT_ID, "RefreshToken": "R", "DeviceKey": "D"})
        with open(self.state, encoding="utf-8") as fh:
            raw_state = fh.read()
        self.assertNotIn("ACCESS", raw_state)  # tokens are stored encrypted
        listing = next(c for c in http.calls if "/core/v1/sessions?" in c["url"])
        self.assertEqual(listing["headers"]["Authorization"], "Bearer ACCESS")
        self.assertIn("filter_eq%5Bstatus%5D=CHARGING", listing["url"])
        stop = next(c for c in http.calls if c["url"].endswith("/core/v1/sessions/sess-1/stop?role=DRIVER"))
        self.assertEqual(stop["method"], "POST")
        titles = [json.loads(c["body"])["title"] for c in http.calls if "ntfy" in c["url"]]
        self.assertIn("🛑 Session stopped", titles)

    def test_expired_login_falls_back_and_warns_once(self):
        cfg = cb.Config(charger_name="ABC-12", ntfy_topic="t", chargelab_login="R", quiet_hours=None)
        http = FakeHttp(
            [
                ("GET", "/core/v1/chargers", 200, self.charger_with("AVAILABLE")),
                ("POST", "cognito-idp", 400, {"__type": "NotAuthorizedException", "message": "Refresh Token has expired"}),
                ("POST", "ntfy.sh", 200, {}),
            ]
        )
        with contextlib.redirect_stdout(io.StringIO()):
            cb.run_tick(cfg, self.state, http=http, now=local(12, 0))
            cb.run_tick(cfg, self.state, http=http, now=local(12, 5))
        warnings = [json.loads(c["body"]) for c in http.calls if "ntfy" in c["url"]]
        self.assertEqual(len(warnings), 1)
        self.assertIn("NotAuthorizedException", warnings[0]["message"])

    def test_outage_warns_after_30_minutes(self):
        cfg = cb.Config(charger_name="ABC-12", ntfy_topic="t")
        http = FakeHttp([("GET", "/core/v1/chargers", 503, {"message": "down"}), ("POST", "ntfy.sh", 200, {})])
        with contextlib.redirect_stdout(io.StringIO()):
            for minute in range(0, 45, 5):
                cb.run_tick(cfg, self.state, http=http, now=local(12, minute))
        warnings = [json.loads(c["body"]) for c in http.calls if "ntfy" in c["url"]]
        self.assertEqual(len(warnings), 1)
        self.assertIn("can't reach the charger", warnings[0]["title"])

    def test_public_ci_logs_stay_bland(self):
        cfg = cb.Config(charger_name="ABC-12", quiet_hours=None)  # no notifier: would print messages
        http = FakeHttp([("GET", "/core/v1/chargers", 200, self.charger_with("SESSION"))])
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}), contextlib.redirect_stdout(out):
            cb.run_tick(cfg, self.state, http=http, now=local(12, 50))
        self.assertEqual(out.getvalue().strip(), "ok")

    def test_sms_goes_to_twilio(self):
        cfg = cb.Config(charger_name="ABC-12", twilio_sid="AC123", twilio_token="tok", twilio_from="+15550001111", sms_to="+15550002222")
        http = FakeHttp([("POST", "api.twilio.com", 201, {})])
        notifier = cb.Notifier(cfg, http, lambda *a, **k: None)
        notifier.send(cb.Notify("deadline", "⚠️ Unplug now", "Costs $3.00/hr.", 5, sms=True))
        call = http.calls[0]
        self.assertTrue(call["url"].endswith("/Accounts/AC123/Messages.json"))
        self.assertTrue(call["headers"]["Authorization"].startswith("Basic "))
        self.assertIn(b"Body=Unplug+now%0ACosts+%243.00%2Fhr.", call["body"])


class CognitoFake:
    """Answers Cognito calls by X-Amz-Target. `valid` holds refresh tokens that still work."""

    def __init__(self, valid, rotate=False, initiate_only=False):
        self.valid, self.rotate, self.initiate_only = set(valid), rotate, initiate_only
        self.calls = []
        self.counter = 0

    def request(self, method, url, headers=None, body=None, label="request"):
        action = headers["X-Amz-Target"].split(".")[-1]
        data = json.loads(body)
        token = data.get("RefreshToken") or data.get("AuthParameters", {}).get("REFRESH_TOKEN")
        self.calls.append((action, token))
        if action == "GetTokensFromRefreshToken" and self.initiate_only:
            return 400, json.dumps({"__type": "UnknownOperationException", "message": ""}).encode()
        if token not in self.valid:
            return 400, json.dumps({"__type": "NotAuthorizedException", "message": "Invalid Refresh Token"}).encode()
        self.counter += 1
        result = {"AccessToken": f"ACCESS{self.counter}", "ExpiresIn": 3600}
        if self.rotate and action == "GetTokensFromRefreshToken":
            new_token = f"R{self.counter + 1}"
            self.valid.discard(token)
            self.valid.add(new_token)
            result["RefreshToken"] = new_token
        return 200, json.dumps({"AuthenticationResult": result}).encode()


class LoginTests(unittest.TestCase):
    def auth(self, http, login="R1", store=None, now=1000.0):
        clock = lambda: now  # noqa: E731
        return cb.CognitoAuth(http, login, "client", "us-east-1", store, clock=clock)

    def test_vault_round_trip_and_tamper_detection(self):
        vault = cb.TokenVault("secret-a")
        sealed = vault.seal("hello token")
        self.assertNotIn("hello", sealed)
        self.assertEqual(vault.open(sealed), "hello token")
        self.assertIsNone(cb.TokenVault("secret-b").open(sealed))  # wrong key
        tampered = sealed[:-6] + ("A" if sealed[-6] != "A" else "B") + sealed[-5:]
        self.assertIsNone(vault.open(tampered))
        self.assertIsNone(vault.open("not base64!"))

    def test_access_token_is_reused_until_near_expiry(self):
        http, store = CognitoFake({"R1"}), {}
        self.assertEqual(self.auth(http, store=store, now=1000).access_token(), "ACCESS1")
        self.assertEqual(self.auth(http, store=store, now=1000 + 3000).access_token(), "ACCESS1")
        self.assertEqual(self.auth(http, store=store, now=1000 + 3500).access_token(), "ACCESS2")
        self.assertEqual(len(http.calls), 2)

    def test_rotated_refresh_tokens_are_saved_and_used(self):
        http, store = CognitoFake({"R1"}, rotate=True), {}
        self.auth(http, store=store, now=0).access_token()
        self.assertNotIn("R2", json.dumps(store))  # sealed, not plain text
        # An hour later the original R1 is dead; the saved R2 must be used.
        self.assertEqual(self.auth(http, store=store, now=4000).access_token(), "ACCESS2")
        self.assertEqual(http.calls[-1], ("GetTokensFromRefreshToken", "R2"))
        self.assertEqual(self.auth(http, store=store, now=8000).access_token(), "ACCESS3")
        self.assertEqual(http.calls[-1], ("GetTokensFromRefreshToken", "R3"))

    def test_falls_back_to_initiate_auth(self):
        http = CognitoFake({"R1"}, initiate_only=True)
        self.assertEqual(self.auth(http).access_token(), "ACCESS1")
        self.assertEqual([a for a, _ in http.calls], ["GetTokensFromRefreshToken", "InitiateAuth"])

    def test_stale_saved_token_falls_back_to_the_secret(self):
        http, store = CognitoFake({"R1"}), {}
        auth = self.auth(http, store=store)
        store["refresh"] = auth.vault.seal("OLD")
        self.assertEqual(auth.access_token(), "ACCESS1")
        self.assertEqual([t for _, t in http.calls], ["OLD", "R1"])
        self.assertNotIn("refresh", store)

    def test_new_secret_resets_saved_tokens(self):
        http, store = CognitoFake({"R1", "NEW"}, rotate=False), {}
        self.auth(http, login="R1", store=store, now=0).access_token()
        self.auth(http, login="NEW", store=store, now=10).access_token()
        self.assertEqual(http.calls[-1], ("GetTokensFromRefreshToken", "NEW"))

    def test_expired_login_raises(self):
        with self.assertRaises(cb.AuthError) as ctx:
            self.auth(CognitoFake(set())).access_token()
        self.assertIn("NotAuthorizedException", str(ctx.exception))


class CliTests(unittest.TestCase):
    def test_unconfigured_exits_cleanly(self):
        with mock.patch.dict(os.environ, {"CHARGER_NAME": ""}), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cb.main(["run"]), 0)
        self.assertIn("isn't set up yet", out.getvalue())

    def test_bad_config_is_reported(self):
        with mock.patch.dict(os.environ, {"CHARGER_NAME": "ABC-12", "QUIET_HOURS": "bedtime"}), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cb.main(["run"]), 2)


if __name__ == "__main__":
    unittest.main()
