#!/usr/bin/env python3
"""chargebot: unplug reminders for building EV chargers on the ChargeLab platform.

Some building chargers switch to billing you by the hour for simply being
plugged in once a session has run too long. A typical schedule is "first 5 h:
pay only while the car is drawing power; after that: $3/h while plugged in,
charging or not". The charger never tells you when that switch is coming.

chargebot watches your charger and:
  * tells you the moment you plug in when you need to unplug by
  * warns you before bed if the free window ends overnight
  * reminds you 1 hour, 30 and 15 minutes before the switch, then nags every
    10 minutes (push + SMS) with a running cost until you unplug
  * with your charge.id login (optional): uses exact session times, tells you
    when charging is done, reports real costs, and can stop the session for
    you (auto-stop), checking afterwards that billing actually stopped

Works with chargers on ChargeLab-powered networks (charge.id and other
white-label brands). Standard library only, Python 3.10+. See README.md.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import http.client
import json
import os
import re
import secrets
import sys
import time as _time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

__version__ = "1.0.0"

DEFAULT_API_BASE = "https://api.chargelab.io"
DEFAULT_SITE_BASE = "https://charge.id"
# Public values from the charge.id web app's own config (window.ENV).
# Override with CHARGELAB_COGNITO_CLIENT_ID / CHARGELAB_COGNITO_REGION if they change.
DEFAULT_COGNITO_CLIENT_ID = "70ecu0f57h1e5n9cg7vitjqtqs"
DEFAULT_COGNITO_REGION = "us-east-1"
USER_AGENT = f"chargebot/{__version__}"

SESSION_PORT_STATUSES = {"SESSION"}
# A session is only over when charge.id says so: a completeTime, or one of these statuses.
# Anything else (CHARGING, or a status we haven't seen) counts as still running.
FINISHED_SESSION_STATUSES = {"SUCCESSFUL", "COMPLETED", "FAILED", "CANCELLED", "CANCELED", "ENDED", "FINISHED"}
FREE_PORT_STATUSES = {"AVAILABLE"}
ENERGY_STEP_KWH = 0.1  # less than this added over IDLE_MINUTES = "not charging"
STOP_CONFIRM_MINUTES = 15  # verification window after an auto-stop
STATE_PAD = 8192  # the saved state is padded to a multiple of this, so its size reveals nothing


class ConfigError(Exception):
    pass


class ApiError(Exception):
    def __init__(self, label: str, status: int | None, detail: str = ""):
        self.label, self.status, self.detail = label, status, detail
        text = f"{label} failed"
        if status is not None:
            text += f" (HTTP {status})"
        if detail:
            text += f": {detail}"
        super().__init__(text)


class AuthError(Exception):
    pass


class AuthUnavailable(AuthError):
    """The login service couldn't be reached: says nothing about whether the login is good."""


# --------------------------------------------------------------------------- helpers


def parse_ts(value: str) -> datetime:
    """Parse ChargeLab timestamps like '2026-03-17T09:15:00.123-04:00[America/New_York]'."""
    s = re.sub(r"\[[^\]]*\]$", "", value.strip())
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    m = re.match(r"^(.*T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(.*)$", s)
    if m:  # Python 3.10 only accepts 3- or 6-digit fractions
        frac = f".{m.group(2)[:6].ljust(6, '0')}" if m.group(2) else ""
        s = m.group(1) + frac + m.group(3)
    dt = datetime.fromisoformat(s)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def iso(dt: datetime | None) -> str | None:
    return dt.astimezone(timezone.utc).isoformat() if dt else None


def from_iso(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def fmt_clock(dt: datetime, tz: ZoneInfo) -> str:
    local = dt.astimezone(tz)
    hour = local.hour % 12 or 12
    suffix = "AM" if local.hour < 12 else "PM"
    return f"{hour} {suffix}" if local.minute == 0 else f"{hour}:{local.minute:02d} {suffix}"


def fmt_dur(td: timedelta) -> str:
    mins = max(0, int(round(td.total_seconds() / 60)))
    hours, mins = divmod(mins, 60)
    if hours and mins:
        return f"{hours}h {mins}m"
    return f"{hours}h" if hours else f"{mins}m"


def fmt_money(amount: float, currency: str = "CAD") -> str:
    symbol = {"CAD": "$", "USD": "$", "AUD": "$", "EUR": "€", "GBP": "£"}.get(currency)
    return f"{symbol}{amount:,.2f}" if symbol else f"{amount:,.2f} {currency}"


def _to_seconds(duration, unit) -> float:
    value = float(duration or 0)
    unit = (unit or "SECONDS").upper()
    return value * {"SECONDS": 1, "MINUTES": 60, "HOURS": 3600, "DAYS": 86400}.get(unit, 1)


_SMS_REPLACEMENTS = str.maketrans({"–": "-", "—": "-", "’": "'", "‘": "'", "“": '"', "”": '"', "·": "-", "…": "..."})


def sms_safe(text: str) -> str:
    """Plain-ASCII SMS text. Emoji and fancy punctuation switch SMS to an encoding
    with 70-character segments, which splits messages and costs more."""
    text = text.translate(_SMS_REPLACEMENTS).encode("ascii", "ignore").decode()
    return re.sub(r"[ \t]{2,}", " ", re.sub(r"(?m)^ +", "", text)).strip()


# --------------------------------------------------------------------------- config


def _env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    if value is None or not value.strip():
        return default
    return value.strip()


def _env_bool(name: str, default: bool = False) -> bool:
    value = _env(name)
    if value is None:
        return default
    return value.lower() in {"1", "true", "yes", "on", "y"}


def _env_int(name: str, default: int) -> int:
    value = _env(name)
    try:
        return int(value) if value is not None else default
    except ValueError:
        raise ConfigError(f"{name} should be a whole number (got {value!r})") from None


def _env_float(name: str) -> float | None:
    value = _env(name)
    try:
        return float(value) if value is not None else None
    except ValueError:
        raise ConfigError(f"{name} should be a number (got {value!r})") from None


def parse_quiet_hours(value: str | None) -> tuple[time, time] | None:
    if value is None:
        value = "00:00-08:00"
    compact = value.replace(" ", "").lower()
    if compact in {"off", "none", "no", "false", "0", ""}:
        return None
    m = re.match(r"^(\d{1,2})(?::(\d{2}))?-(\d{1,2})(?::(\d{2}))?$", compact)
    if not m:
        raise ConfigError(f"QUIET_HOURS should look like 00:00-08:00 or off (got {value!r})")
    h1, m1, h2, m2 = int(m.group(1)), int(m.group(2) or 0), int(m.group(3)), int(m.group(4) or 0)
    if h1 > 23 or h2 > 23 or m1 > 59 or m2 > 59:
        raise ConfigError(f"QUIET_HOURS has an impossible time (got {value!r})")
    start, end = time(h1, m1), time(h2, m2)
    return None if start == end else (start, end)


def parse_minutes_list(value: str | None, default: tuple[int, ...]) -> tuple[int, ...]:
    if value is None:
        return default
    try:
        mins = sorted({int(x) for x in value.replace(" ", "").split(",") if x}, reverse=True)
    except ValueError:
        raise ConfigError(f"REMIND_BEFORE should look like 30,10 (got {value!r})") from None
    return tuple(m for m in mins if m > 0)


@dataclass
class Config:
    charger_name: str = ""
    port_id: str | None = None
    ntfy_topic: str | None = None
    ntfy_server: str = "https://ntfy.sh"
    ntfy_token: str | None = None
    twilio_sid: str | None = None
    twilio_token: str | None = None
    twilio_from: str | None = None
    sms_to: str | None = None
    chargelab_login: str | None = None
    auto_stop: bool = False
    remind_before: tuple[int, ...] = (60, 30, 15)
    nag_every: int = 10
    sms_every: int = 30
    sms_from_minutes_before: int = 15
    quiet_hours: tuple[time, time] | None = (time(0, 0), time(8, 0))
    bedtime_lead: int = 15
    window_minutes: float | None = None
    over_rate: float | None = None
    idle_minutes: int = 10
    auto_stop_lead: int = 5
    timezone: str | None = None
    debug: bool = False
    api_base: str = DEFAULT_API_BASE
    site_base: str = DEFAULT_SITE_BASE
    cognito_client_id: str = DEFAULT_COGNITO_CLIENT_ID
    cognito_region: str = DEFAULT_COGNITO_REGION

    @classmethod
    def from_env(cls) -> "Config":
        return cls(
            charger_name=_env("CHARGER_NAME", "") or "",
            port_id=_env("CHARGER_PORT"),
            ntfy_topic=_env("NTFY_TOPIC"),
            ntfy_server=_env("NTFY_SERVER", "https://ntfy.sh") or "https://ntfy.sh",
            ntfy_token=_env("NTFY_TOKEN"),
            twilio_sid=_env("TWILIO_ACCOUNT_SID"),
            twilio_token=_env("TWILIO_AUTH_TOKEN"),
            twilio_from=_env("TWILIO_FROM"),
            sms_to=_env("SMS_TO"),
            chargelab_login=_env("CHARGELAB_LOGIN"),
            auto_stop=_env_bool("AUTO_STOP"),
            remind_before=parse_minutes_list(_env("REMIND_BEFORE"), (60, 30, 15)),
            nag_every=max(5, _env_int("NAG_EVERY", 10)),
            sms_every=max(5, _env_int("SMS_EVERY", 30)),
            sms_from_minutes_before=_env_int("SMS_FROM_MINUTES_BEFORE", 15),
            quiet_hours=parse_quiet_hours(_env("QUIET_HOURS")),
            bedtime_lead=_env_int("BEDTIME_LEAD", 15),
            window_minutes=_env_float("WINDOW_MINUTES"),
            over_rate=_env_float("OVER_RATE"),
            idle_minutes=max(5, _env_int("IDLE_MINUTES", 10)),
            auto_stop_lead=_env_int("AUTO_STOP_LEAD", 5),
            timezone=_env("TIMEZONE"),
            debug=_env_bool("DEBUG"),
            api_base=(_env("CHARGELAB_API_BASE", DEFAULT_API_BASE) or DEFAULT_API_BASE).rstrip("/"),
            site_base=(_env("CHARGELAB_SITE_BASE", DEFAULT_SITE_BASE) or DEFAULT_SITE_BASE).rstrip("/"),
            cognito_client_id=_env("CHARGELAB_COGNITO_CLIENT_ID", DEFAULT_COGNITO_CLIENT_ID)
            or DEFAULT_COGNITO_CLIENT_ID,
            cognito_region=_env("CHARGELAB_COGNITO_REGION", DEFAULT_COGNITO_REGION) or DEFAULT_COGNITO_REGION,
        )

    @property
    def has_ntfy(self) -> bool:
        return bool(self.ntfy_topic)

    @property
    def has_sms(self) -> bool:
        return all([self.twilio_sid, self.twilio_token, self.twilio_from, self.sms_to])


# --------------------------------------------------------------------------- pricing / sessions


@dataclass
class Pricing:
    window_s: float | None  # seconds from session start until plugged-in billing starts
    over_rate: float  # per hour while plugged in, after the window
    currency: str
    charging_rate: float | None  # per hour of actual charging, during the window
    source: str  # "schedule", "override" or "none"

    def describe(self) -> str:
        if self.window_s is None:
            return "No plugged-in fee found in this charger's pricing."
        money = lambda x: fmt_money(x, self.currency)  # noqa: E731
        if self.window_s == 0:
            return f"Billed {money(self.over_rate)}/hr for all time plugged in."
        first = fmt_dur(timedelta(seconds=self.window_s))
        during = (
            f"pay only while charging ({money(self.charging_rate)}/hr)"
            if self.charging_rate is not None
            else "normal rate"
        )
        return f"First {first}: {during}. After that: {money(self.over_rate)}/hr while plugged in."


def parse_pricing(charger: dict, cfg: Config) -> Pricing:
    current = charger.get("currentPrice") or {}
    schedule = charger.get("priceSchedule") or {}
    currency = current.get("currency") or "CAD"
    window: float | None = None
    rate = 0.0
    charging_rate: float | None = None
    source = "none"

    if (schedule.get("type") or "").upper() == "TIERED":
        elapsed = 0.0
        for tier in schedule.get("tierPrices") or []:
            ptype = (tier.get("pricingType") or "").upper()
            if ptype == "BILLED_BY_TIME_PLUGGED_IN":
                window, rate, source = elapsed, float(tier.get("unitPrice") or 0), "schedule"
                currency = tier.get("currency") or currency
                break
            if ptype == "BILLED_BY_EFFECTIVE_CHARGING_TIME" and charging_rate is None:
                charging_rate = float(tier.get("unitPrice") or 0)
            seconds = _to_seconds(tier.get("duration"), tier.get("durationUnit"))
            if seconds <= 0:  # open-ended tier: nothing comes after it
                break
            elapsed += seconds
    elif (current.get("pricingType") or "").upper() == "BILLED_BY_TIME_PLUGGED_IN":
        window = 0.0
        rate = float(current.get("unitPrice") or current.get("ratePerHourPluggedIn") or 0)
        source = "schedule"

    if cfg.window_minutes is not None:
        window, source = cfg.window_minutes * 60, "override"
    if cfg.over_rate is not None:
        rate = cfg.over_rate
        source = "override" if window is not None else source
    return Pricing(window, rate, currency, charging_rate, source)


@dataclass
class SessionInfo:
    id: str
    start: datetime
    status: str | None
    energy_kwh: float | None
    cost: float | None
    currency: str
    stop_initiated: bool
    active: bool

    @classmethod
    def from_api(cls, data: dict, active: bool | None = None) -> "SessionInfo":
        totals = data.get("runningTotals") or {}
        status = data.get("status")
        energy = totals.get("consumedEnergyKilowattHours")
        cost = totals.get("cost")
        return cls(
            id=str(data.get("sessionId")),
            start=parse_ts(data["createTime"]),
            status=status,
            energy_kwh=float(energy) if energy is not None else None,
            cost=float(cost) if cost is not None else None,
            currency=totals.get("currency") or "CAD",
            stop_initiated=bool(data.get("stopInitiated")),
            active=session_running(data) if active is None else active,
        )


def session_running(data: dict) -> bool:
    return not (data.get("completeTime") or str(data.get("status") or "").upper() in FINISHED_SESSION_STATUSES)


# --------------------------------------------------------------------------- engine


@dataclass
class Notify:
    kind: str
    title: str
    message: str
    priority: int = 3  # ntfy: 1 min, 2 low, 3 default, 4 high, 5 urgent
    tags: tuple[str, ...] = ()
    sms: bool = False
    url: str | None = None
    marks: tuple[str, ...] = ()  # one-shot reminder kinds this alert covers (undone if delivery fails)


@dataclass
class StopSession:
    session_id: str


# Most urgent wins when several reminders fall due in one check. Bedtime outranks the
# 60- and 30-minute reminders (it's the last loud alert before quiet hours) but not 15.
_RANK = {"start": 0, "done": 1, "bedtime": 3.05, "deadline": 5, "over": 6}


def _rank(kind: str) -> float:
    if kind.startswith("before-"):
        return 3 + 1 / (int(kind.split("-", 1)[1]) + 1)  # 15 min out outranks 30 min out
    return _RANK.get(kind, 0)


def quiet_period_at(quiet_hours: tuple[time, time] | None, tz: ZoneInfo, dt: datetime) -> tuple[datetime, datetime] | None:
    """The quiet-hours stretch containing dt, as aware datetimes, or None."""
    if not quiet_hours:
        return None
    qs, qe = quiet_hours
    local = dt.astimezone(tz)
    day, t = local.date(), local.time()
    at = lambda d, tt: datetime.combine(d, tt, tzinfo=tz)  # noqa: E731
    if qs < qe:  # e.g. 00:00-08:00
        return (at(day, qs), at(day, qe)) if qs <= t < qe else None
    if t >= qs:  # e.g. 23:00-07:00, before midnight
        return at(day, qs), at(day + timedelta(days=1), qe)
    if t < qe:  # after midnight
        return at(day - timedelta(days=1), qs), at(day, qe)
    return None


def apply_quiet(note: Notify, quiet_hours, tz: ZoneInfo, now: datetime) -> Notify:
    """One policy for every alert: silent and no SMS during quiet hours. The bedtime
    warning is exempt: it exists to be heard, even if a delayed check sends it late."""
    if note.kind != "bedtime" and "bedtime" not in note.marks and quiet_period_at(quiet_hours, tz, now):
        note.priority = min(note.priority, 2)
        note.sms = False
    return note


NAG_BACKOFF = ((timedelta(hours=1), None), (timedelta(hours=6), 30), (timedelta(hours=24), 60))


class Engine:
    """Decides what to say and do on each check. Pure logic: no network calls."""

    def __init__(self, cfg: Config, state: dict, pricing: Pricing, tz: ZoneInfo, charger_url: str):
        self.cfg, self.state, self.pricing, self.tz = cfg, state, pricing, tz
        self.charger_url = charger_url
        self.session_lookup_ok = True  # False when the session lookup failed this check

    # ---- formatting
    def clock(self, dt: datetime, approx: bool = False) -> str:
        return ("~" if approx else "") + fmt_clock(dt, self.tz)

    def money(self, amount: float) -> str:
        return fmt_money(amount, self.pricing.currency)

    def money_short(self, amount: float) -> str:
        """$3 rather than $3.00 for whole amounts."""
        text = self.money(amount)
        return text[:-3] if text.endswith(".00") else text

    @property
    def rate(self) -> str:
        return f"{self.money_short(self.pricing.over_rate)}/hr"

    def url_for(self, rec: dict | None) -> str:
        if rec and rec.get("id"):
            return f"{self.charger_url}?sessionId={urllib.parse.quote(rec['id'])}"
        return self.charger_url

    # ---- quiet hours
    def quiet_period(self, dt: datetime) -> tuple[datetime, datetime] | None:
        return quiet_period_at(self.cfg.quiet_hours, self.tz, dt)

    def in_quiet(self, dt: datetime) -> bool:
        return self.quiet_period(dt) is not None

    def finish(self, notes: list, now: datetime) -> list:
        for note in notes:
            if isinstance(note, Notify):
                apply_quiet(note, self.cfg.quiet_hours, self.tz, now)
        return notes

    @property
    def trusted(self) -> bool:
        """True when session data from the charge.id login can be relied on this check."""
        return bool(self.cfg.chargelab_login) and self.session_lookup_ok

    # ---- session bookkeeping
    def deadline(self, rec: dict) -> datetime | None:
        window = self.pricing.window_s
        if window is None or window <= 0:
            return None
        return from_iso(rec["start"]) + timedelta(seconds=window)

    def _new_record(self, now: datetime, session: SessionInfo | None) -> dict:
        last_free = from_iso(self.state.get("last_seen_available"))
        late = False
        if session:
            start, estimated = session.start, False
        elif last_free and now - last_free <= timedelta(minutes=45):
            # Plugged in somewhere between the last "available" check and now. Assume the
            # earlier time so reminders come early rather than late.
            start, estimated = last_free, True
        else:
            start, estimated, late = now, True, True
        return {
            "id": session.id if session else None,
            "start": iso(start),
            "estimated": estimated,
            "late": late,
            "seen_at": iso(now),
            "last_busy_at": iso(now),
            "free_seen_at": None,
            "sent": [],
            "last_nag": None,
            "last_sms": None,
            "energy": None,
            "energy_known": True,
            "energy_mark": None,
            "energy_mark_at": None,
            "charging_seen_at": None,
            "ever_charged": False,
            "last_cost": None,
            "stop_requested_at": None,
            "stop_readings": [],
            "stop_effective": None,
            "stop_failed": False,
        }

    def _track_energy(self, rec: dict, now: datetime, s: SessionInfo) -> None:
        if s.energy_kwh is None:
            rec["energy_known"] = False  # unknown is not the same as "not charging"
            return
        rec["energy_known"] = True
        rec["energy"] = s.energy_kwh
        mark = rec.get("energy_mark")
        if mark is None:
            rec["energy_mark"], rec["energy_mark_at"] = s.energy_kwh, iso(now)
            if s.energy_kwh >= 0.5:
                rec["ever_charged"] = True
        elif s.energy_kwh - mark >= ENERGY_STEP_KWH:
            rec["energy_mark"], rec["energy_mark_at"] = s.energy_kwh, iso(now)
            rec["charging_seen_at"] = iso(now)
            rec["ever_charged"] = True
        elif s.energy_kwh < mark - 0.01:  # counter went backwards: start over
            rec["energy_mark"], rec["energy_mark_at"] = s.energy_kwh, iso(now)

    def charging_state(self, rec: dict, now: datetime) -> str | None:
        """'charging', 'idle', or None when there isn't enough data."""
        if not rec.get("energy_known", True):
            return None
        mark_at = from_iso(rec.get("energy_mark_at"))
        if mark_at is None:
            return None
        if now - mark_at >= timedelta(minutes=self.cfg.idle_minutes):
            return "idle"
        if rec.get("charging_seen_at") and rec.get("charging_seen_at") == rec.get("energy_mark_at"):
            return "charging"
        return None

    def _billing_paused(self, rec: dict) -> bool:
        return bool(rec.get("stop_requested_at")) and rec.get("stop_effective") is not False

    # ---- main entry point
    def tick(self, now: datetime, port_status: str | None, session: SessionInfo | None) -> list:
        return self.finish(self._tick(now, port_status, session), now)

    def _tick(self, now: datetime, port_status: str | None, session: SessionInfo | None) -> list:
        state = self.state
        out: list = []
        rec = state.get("session")
        busy = port_status in SESSION_PORT_STATUSES
        free = port_status in FREE_PORT_STATUSES
        active = session is not None and session.active
        state["last_tick"] = iso(now)
        if free:
            state["last_seen_available"] = iso(now)

        if free:
            state.pop("port_hold", None)
            state.pop("unmatched_busy_at", None)
        if active:
            state.pop("unmatched_busy_at", None)

        if rec is not None:
            paused_done = rec.get("stop_effective") is True
            if active:
                rec.pop("missing_at", None)
            if self.trusted and rec.get("id") and not active:
                # Over only when charge.id says so (the session reports finished), or the
                # cable is out. A session that simply vanished must be missing on two checks
                # in a row, so one bad answer can't end tracking.
                over = session is not None or free
                if session is None and not free:
                    if rec.get("missing_at"):
                        over = True
                    else:
                        rec["missing_at"] = iso(now)
                if over and rec.get("stop_requested_at") and rec.get("stop_effective") is None:
                    pass  # auto-stop verification below will settle it
                elif over:
                    state["session"] = None
                    if busy:
                        state["port_hold"] = True  # cable still in: don't start a ghost session
                    return out if paused_done else out + [self._summary(now, rec)]
            elif free and not active:
                if paused_done or self.trusted:
                    state["session"] = None
                    return out if paused_done else out + [self._summary(now, rec)]
                # Basic mode: wait for a second "available" reading so one glitch can't
                # end the session and restart the 5-hour clock.
                if rec.get("free_seen_at"):
                    state["session"] = None
                    return out + [self._summary(now, rec)]
                rec["free_seen_at"] = iso(now)
                return out

        if rec is not None and (busy or active):
            rec["free_seen_at"] = None

        if rec is None:
            starts = busy or active
            if self.trusted and not active:
                # Logged in, the port says "in use", but no charge.id session matches. Right
                # after a session ended with the cable still in, that's expected. Otherwise
                # (a session from another account, an API mismatch) fall back to watching the
                # port, after two checks in a row so a blip doesn't start anything.
                if not busy or state.get("port_hold"):
                    starts = False
                elif not state.get("unmatched_busy_at"):
                    state["unmatched_busy_at"] = iso(now)
                    starts = False
            if not starts:
                return out
            state.pop("unmatched_busy_at", None)
            rec = self._new_record(now, None if (self.trusted and not active) else session)
            state["session"] = rec
        elif session and active and rec.get("id") and session.id != rec["id"]:
            if rec.get("stop_effective") is not True:
                out.append(self._summary(now, rec))  # the old one ended between checks
            rec = self._new_record(now, session)
            state["session"] = rec
        elif session and active and not rec.get("id"):
            if abs(session.start - from_iso(rec["start"])) <= timedelta(minutes=45):
                rec.update(id=session.id, start=iso(session.start), estimated=False, late=False)
            else:  # the estimate belonged to an earlier session
                rec = self._new_record(now, session)
                state["session"] = rec

        if busy or active:
            rec["last_busy_at"] = iso(now)
        if session:
            self._track_energy(rec, now, session)
            if session.cost is not None:
                rec["last_cost"] = session.cost

        out += self._check_stop_effect(now, rec, session)
        stop = self._maybe_auto_stop(now, rec, session)
        if stop:
            out.append(stop)
        else:
            note = self._pick_reminder(now, rec, session)
            if note:
                out.append(note)
        return out

    # ---- reminders
    def _pick_reminder(self, now: datetime, rec: dict, session: SessionInfo | None) -> Notify | None:
        if self._billing_paused(rec):
            return None
        D = self.deadline(rec)
        start = from_iso(rec["start"])
        sent = set(rec["sent"])
        cstate = self.charging_state(rec, now) if session else None
        due: list[str] = []

        if "start" not in sent:
            due.append("start")
        if (
            session
            and "done" not in sent
            and cstate == "idle"
            and rec.get("ever_charged")
            and (D is None or now < D)
        ):
            due.append("done")
        if D is not None and now < D:
            period = self.quiet_period(D)
            if period and "bedtime" not in sent:
                bedtime = period[0] - timedelta(minutes=self.cfg.bedtime_lead)
                if start < bedtime <= now:
                    due.append("bedtime")
            for mins in self.cfg.remind_before:
                kind = f"before-{mins}"
                at = D - timedelta(minutes=mins)
                if kind not in sent and start < at <= now:
                    due.append(kind)
        if D is not None and now >= D and "deadline" not in sent:
            due.append("deadline")

        if due:
            best = max(due, key=_rank)
            rec["sent"].extend(k for k in due if k not in rec["sent"])
            note = self._compose(now, rec, best, D, cstate, also=due)
            note.marks = tuple(due)
            if "bedtime" in due and best != "bedtime" and self.cfg.has_sms:
                note.sms = True  # it carries the bedtime warning: same treatment
                rec["last_sms"] = iso(now)
            return note

        # Recurring nag once the window has closed: never during quiet hours, backing off
        # after the first hour, and giving up after a day (the charger may simply never
        # report "available" again).
        if D is not None and now >= D and not self.in_quiet(now):
            over = now - D
            every = None
            for limit, minutes in NAG_BACKOFF:
                if over < limit:
                    every = minutes or self.cfg.nag_every
                    break
            if every is None:
                return None
            last = from_iso(rec.get("last_nag"))
            if last is None or now - last >= timedelta(minutes=every, seconds=-30):
                return self._compose(now, rec, "over", D, cstate, also=["over"])
        return None

    def _compose(self, now, rec, kind, D, cstate, also) -> Notify:
        """Short alerts: the title says what matters, the body adds one line."""
        approx = bool(rec.get("estimated"))
        energy, cost = rec.get("energy"), rec.get("last_cost")
        url = self.url_for(rec)
        until = self.clock(D, approx) if D is not None else ""
        charging = " Still charging." if cstate == "charging" else ""
        late = " (Spotted late: start may be earlier.)" if rec.get("late") and "start" in also else ""

        def overnight(period) -> str:
            cost_by_morning = (period[1] - D).total_seconds() / 3600 * self.pricing.over_rate
            return f"~{self.money(cost_by_morning)} by {self.clock(period[1])}."

        if kind == "start":
            if D is None:
                note = Notify("start", "🔌 Plugged in", self.pricing.describe() + late, 3, ("electric_plug",), url=url)
            else:
                msg = f"Then {self.rate}."
                period = self.quiet_period(D)
                if period:
                    msg += f" Left in overnight: {overnight(period)}"
                note = Notify("start", f"🔌 Unplug by {until}", msg + late, 3, ("electric_plug",), url=url)
        elif kind == "done":
            bits = []
            if energy is not None:
                bits.append(f"{energy:.1f} kWh")
            if cost is not None:
                bits.append(self.money(cost))
            msg = (" · ".join(bits) + ". ") if bits else ""
            msg += f"Free until {until}." if D is not None else self.pricing.describe()
            note = Notify("done", "✅ Charging done", msg + late, 3, ("white_check_mark",), url=url)
        elif kind == "bedtime":
            period = self.quiet_period(D)
            msg = f"Free until {until}." + (f" Left in overnight: {overnight(period)}" if period else "")
            note = Notify("bedtime", "🌙 Unplug before bed", msg + late, 4, ("crescent_moon",), url=url)
        elif kind.startswith("before-"):
            left = D - now
            prio = 4 if left <= timedelta(minutes=self.cfg.sms_from_minutes_before + 1) else 3
            msg = f"Free until {until}.{charging}"
            period = self.quiet_period(D) if "bedtime" in also else None
            if period:
                msg += f" Left in overnight: {overnight(period)}"
            note = Notify(kind, f"⏰ {fmt_dur(left)} left to unplug", msg + late, prio, ("alarm_clock",), url=url)
        elif kind == "deadline":
            note = Notify("deadline", "⚠️ Unplug now", f"{self.rate} started at {until}.{charging}{late}", 5, ("warning",), url=url)
        else:  # over
            over = now - D
            extra = over.total_seconds() / 3600 * self.pricing.over_rate
            prio = 4 if cstate == "charging" else 5
            title = f"💸 {fmt_dur(over)} over · ~{self.money(extra)}"
            note = Notify("over", title, f"+{self.rate} until you unplug.{charging}{late}", prio, ("money_with_wings",), url=url)

        if kind.startswith("before-") or kind in {"deadline", "over"}:
            rec["last_nag"] = iso(now)
        note.sms = self._wants_sms(now, rec, kind, D, cstate)
        if note.sms:
            rec["last_sms"] = iso(now)
        return note

    def _wants_sms(self, now, rec, kind, D, cstate) -> bool:
        if not self.cfg.has_sms:
            return False
        if kind == "bedtime":
            return True
        if self.in_quiet(now):
            return False
        if kind == "deadline":
            return True
        if kind.startswith("before-"):
            return D is not None and D - now <= timedelta(minutes=self.cfg.sms_from_minutes_before + 1)
        if kind == "over":
            if cstate == "charging":
                return False
            last = from_iso(rec.get("last_sms"))
            return last is None or now - last >= timedelta(minutes=self.cfg.sms_every, seconds=-30)
        return False

    def _summary(self, now: datetime, rec: dict) -> Notify:
        start = from_iso(rec["start"])
        D = self.deadline(rec)
        approx = bool(rec.get("estimated"))
        # The last check that still saw the car plugged in: the unplug happened after it,
        # but a late check shouldn't invent fees.
        end = from_iso(rec.get("last_busy_at")) or now
        stopped_at = from_iso(rec.get("stop_requested_at"))
        if stopped_at and rec.get("stop_effective") is not False:
            end = min(end, stopped_at)
        over = end - D if D is not None and end > D else timedelta(0)
        parts = [f"~{fmt_dur(end - start)}" if approx or end < now - timedelta(minutes=6) else fmt_dur(end - start)]
        if rec.get("energy") is not None:
            parts.append(f"{rec['energy']:.1f} kWh")
        if rec.get("last_cost") is not None:
            parts.append(f"{self.money(rec['last_cost'])} total")
        if over > timedelta(minutes=5):
            extra = over.total_seconds() / 3600 * self.pricing.over_rate
            title = f"🔓 Session ended · ~{self.money(extra)} in fees"
        else:
            title = "🔓 Session ended · no fees"
        return Notify("summary", title, " · ".join(parts) + ".", 2, ("unlock",))

    # ---- auto-stop
    def _maybe_auto_stop(self, now, rec, session) -> StopSession | None:
        if not (self.cfg.auto_stop and session and session.active and not session.stop_initiated):
            return None
        if self.state.get("auto_stop_disabled") or rec.get("stop_requested_at") or rec.get("stop_failed"):
            return None
        D = self.deadline(rec)
        if D is None or now < D - timedelta(minutes=self.cfg.auto_stop_lead):
            return None
        # Only stop a car that has charged and has since stopped drawing power. A car that
        # hasn't charged yet may be waiting on its own schedule; one still charging is
        # buying real energy with the hourly rate.
        if not rec.get("ever_charged") or self.charging_state(rec, now) != "idle":
            return None
        return StopSession(session.id)

    def after_stop(self, now: datetime, session: SessionInfo | None, ok: bool, error: str = "") -> list[Notify]:
        rec = self.state.get("session")
        if rec is None:
            return []
        if ok:
            rec["stop_requested_at"] = iso(now)
            rec["stop_readings"] = []
            msg = "Charging was done. Checking that billing stopped."
            return self.finish([Notify("stopped", "🛑 Session stopped", msg, 3, ("octagonal_sign",), url=self.url_for(rec))], now)
        rec["stop_failed"] = True
        msg = f"Unplug to avoid {self.rate}. ({error or 'unknown error'})"
        note = Notify("stop_failed", "⚠️ Couldn't stop the session", msg, 4, ("warning",), self.cfg.has_sms, self.url_for(rec))
        return self.finish([note], now)

    def _check_stop_effect(self, now, rec, session) -> list[Notify]:
        """After an auto-stop, decide whether billing really ended.

        - The session is gone or no longer CHARGING (it completed): billing for it is over.
        - It's still an open session (charge.id can keep the session, and its plugged-in
          billing, running until the cable comes out): watch the cost once the 5-hour
          switch has passed; two readings rising by 10 cents or more = still billing.
        - No answer either way 20 minutes after billing would have started: say so and
          go back to normal reminders."""
        at = from_iso(rec.get("stop_requested_at"))
        if not at or rec.get("stop_effective") is not None:
            return []
        D = self.deadline(rec) or at
        missing_at = from_iso(rec.get("missing_at"))
        if session is None and self.session_lookup_ok and missing_at and missing_at < now:
            return self._stop_settled(rec, True)
        if session is not None and not session.active:
            return self._stop_settled(rec, True)
        if session is not None and session.cost is not None and now >= D:
            readings = rec.setdefault("stop_readings", [])
            readings.append(session.cost)
            if len(readings) >= 2 and readings[-1] - readings[0] >= 0.10:
                return self._stop_settled(rec, False)
        if now >= max(at, D) + timedelta(minutes=STOP_CONFIRM_MINUTES + 5):
            rec["stop_effective"] = False  # back to reminders, but don't blame auto-stop
            note = Notify(
                "stop_unverified",
                "⚠️ Couldn't confirm billing stopped",
                "Unplug to be safe.",
                4,
                ("warning",),
                url=self.url_for(rec),
            )
            return [note]
        return []

    def _stop_settled(self, rec, ended: bool) -> list[Notify]:
        rec["stop_effective"] = ended
        if ended:
            cost = rec.get("last_cost")
            msg = (f"Total {self.money(cost)}. " if cost is not None else "") + "Unplug whenever."
            return [Notify("stop_confirmed", "✅ Billing stopped", msg, 2, ("white_check_mark",), url=self.url_for(rec))]
        self.state["auto_stop_disabled"] = True
        msg = f"Unplug to end the {self.rate}. Auto-stop is now off."
        return [Notify("stop_ineffective", "⚠️ Stop didn't end billing", msg, 5, ("warning",), self.cfg.has_sms, self.url_for(rec))]


# --------------------------------------------------------------------------- network


class Http:
    def __init__(self, timeout: float = 20, retries: int = 2):
        self.timeout, self.retries = timeout, retries

    def request(self, method, url, headers=None, body=None, label="request") -> tuple[int, bytes]:
        merged = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        merged.update(headers or {})
        for attempt in range(self.retries + 1):
            req = urllib.request.Request(url, data=body, headers=merged, method=method)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    return resp.status, resp.read()
            except urllib.error.HTTPError as err:
                data = err.read() or b""
                if (err.code >= 500 or err.code == 429) and attempt < self.retries:
                    try:
                        wait = min(10.0, float(err.headers.get("Retry-After") or 0))
                    except (TypeError, ValueError):
                        wait = 0.0
                    _time.sleep(max(wait, 2 * (attempt + 1)))
                    continue
                return err.code, data
            except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as err:
                if attempt < self.retries:
                    _time.sleep(2 * (attempt + 1))
                    continue
                raise ApiError(label, None, type(err).__name__) from None
        raise ApiError(label, None, "gave up")  # pragma: no cover


def _error_detail(data: bytes) -> str:
    try:
        parsed = json.loads(data)
    except (ValueError, TypeError):
        return ""
    if isinstance(parsed, dict):
        return str(parsed.get("message") or parsed.get("code") or parsed.get("errorCode") or "")[:200]
    return ""


class ChargeLab:
    """The same endpoints the charge.id driver web app uses."""

    def __init__(self, http: Http, base: str = DEFAULT_API_BASE):
        self.http, self.base = http, base.rstrip("/")

    def _get(self, path, label, token=None, ok404=False):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        status, data = self.http.request("GET", self.base + path, headers, label=label)
        if status == 404 and ok404:
            return None
        if status != 200:
            raise ApiError(label, status, _error_detail(data))
        try:
            return json.loads(data)
        except ValueError:
            raise ApiError(label, status, "response wasn't JSON") from None

    def charger(self, name: str) -> dict:
        query = urllib.parse.urlencode({"filter_eq[name]": name, "role": "DRIVER"})
        data = self._get(f"/core/v1/chargers?{query}", "charger lookup")
        entities = data.get("entities") or []
        for entity in entities:
            if str(entity.get("name", "")).lower() == name.lower():
                return entity
        if entities:
            return entities[0]
        raise ApiError("charger lookup", 404, "no charger with that name")

    def session(self, session_id: str, token: str | None = None) -> dict | None:
        path = f"/core/v1/sessions/{urllib.parse.quote(session_id)}?role=DRIVER"
        return self._get(path, "session lookup", token, ok404=True)

    def active_sessions(self, token: str) -> list[dict]:
        query = urllib.parse.urlencode({"filter_eq[status]": "CHARGING", "role": "DRIVER"})
        data = self._get(f"/core/v1/sessions?{query}", "active sessions", token)
        return data.get("entities") or []

    def stop(self, session_id: str, token: str) -> None:
        url = f"{self.base}/core/v1/sessions/{urllib.parse.quote(session_id)}/stop?role=DRIVER"
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        status, data = self.http.request("POST", url, headers, b"", label="stop session")
        if status >= 300:
            raise ApiError("stop session", status, _error_detail(data))


def parse_login(value: str) -> tuple[str, str | None]:
    value = value.strip()
    if value.startswith("{"):
        try:
            data = json.loads(value)
        except ValueError:
            raise AuthError("CHARGELAB_LOGIN looks like JSON but isn't valid") from None
        token = data.get("refresh_token") or data.get("refreshToken")
        if not token:
            raise AuthError("CHARGELAB_LOGIN has no refresh_token")
        return token, data.get("device_key") or data.get("deviceKey")
    return value, None


class TokenVault:
    """Encrypts login tokens before they go into the state file.

    On GitHub Actions the state lives in the Actions cache of a public repo, so
    tokens are sealed with a key derived from the CHARGELAB_LOGIN secret: a
    workflow without access to that secret can't read them. Stdlib only:
    HMAC-SHA256 in counter mode for the keystream, plus an HMAC tag."""

    def __init__(self, secret: str):
        root = hmac.new(b"chargebot-vault-v1", secret.encode(), hashlib.sha256).digest()
        self._enc = hmac.new(root, b"enc", hashlib.sha256).digest()
        self._mac = hmac.new(root, b"mac", hashlib.sha256).digest()
        self.fingerprint = hmac.new(root, b"fingerprint", hashlib.sha256).hexdigest()[:16]

    def _stream(self, nonce: bytes, length: int) -> bytes:
        out = bytearray()
        counter = 0
        while len(out) < length:
            out += hmac.new(self._enc, nonce + counter.to_bytes(8, "big"), hashlib.sha256).digest()
            counter += 1
        return bytes(out[:length])

    def seal(self, plaintext: str) -> str:
        data = plaintext.encode()
        nonce = secrets.token_bytes(16)
        body = bytes(a ^ b for a, b in zip(data, self._stream(nonce, len(data))))
        tag = hmac.new(self._mac, nonce + body, hashlib.sha256).digest()
        return base64.urlsafe_b64encode(nonce + body + tag).decode()

    def open(self, sealed: str) -> str | None:
        try:
            raw = base64.urlsafe_b64decode(sealed.encode())
        except (ValueError, TypeError):
            return None
        if len(raw) < 48:
            return None
        nonce, body, tag = raw[:16], raw[16:-32], raw[-32:]
        if not hmac.compare_digest(tag, hmac.new(self._mac, nonce + body, hashlib.sha256).digest()):
            return None
        return bytes(a ^ b for a, b in zip(body, self._stream(nonce, len(body)))).decode()


class CognitoAuth:
    """Turns the long-lived charge.id refresh token into a short-lived access token.

    charge.id signs in with emailed codes (no password), so a refresh token copied
    from the browser is the only way in. The bot reuses each access token until it
    nears expiry (about an hour). If charge.id rotates refresh tokens, the
    replacement is saved, encrypted, in `store` (part of the state file)."""

    def __init__(self, http: Http, login: str, client_id: str, region: str, store: dict | None = None,
                 clock=_time.time):
        self.http, self.client_id, self.region, self.clock = http, client_id, region, clock
        self.secret_refresh_token, self.device_key = parse_login(login)
        self.vault = TokenVault(login.strip())
        self.store = store if store is not None else {}
        if self.store.get("fp") != self.vault.fingerprint:  # new or changed CHARGELAB_LOGIN
            self.store.clear()
            self.store["fp"] = self.vault.fingerprint
        self._token: str | None = None

    def access_token(self) -> str:
        if self._token:
            return self._token
        cached = self.store.get("access")
        if cached and self.store.get("access_expires", 0) - self.clock() > 120:
            token = self.vault.open(cached)
            if token:
                self._token = token
                return token
        rotated = self.vault.open(self.store["refresh"]) if self.store.get("refresh") else None
        candidates = [t for t in (rotated, self.secret_refresh_token) if t]
        last_error: AuthError | None = None
        for refresh_token in dict.fromkeys(candidates):  # newest first, no duplicates
            try:
                result = self._refresh(refresh_token)
            except AuthUnavailable:
                raise  # can't tell anything about the token; try again next check
            except AuthError as err:
                last_error = err
                continue
            access = result.get("AccessToken")
            if not access:
                last_error = AuthError("login refresh returned no access token")
                continue
            self.store["access"] = self.vault.seal(access)
            self.store["access_expires"] = self.clock() + float(result.get("ExpiresIn") or 3600)
            new_refresh = result.get("RefreshToken")
            if new_refresh and new_refresh != refresh_token:
                self.store["refresh"] = self.vault.seal(new_refresh)
            elif refresh_token is not rotated:
                self.store.pop("refresh", None)
            self._token = access
            return access
        self.store.pop("access", None)
        raise last_error or AuthError("no refresh token")

    def _refresh(self, refresh_token: str) -> dict:
        """GetTokensFromRefreshToken (what charge.id's own site uses; returns a new refresh
        token when rotation is on), falling back to the older InitiateAuth flow."""
        body = {"ClientId": self.client_id, "RefreshToken": refresh_token}
        if self.device_key:
            body["DeviceKey"] = self.device_key
        try:
            return self._call("GetTokensFromRefreshToken", body)
        except AuthError as err:
            if not str(err).startswith(("UnknownOperation", "InvalidAction", "UnsupportedOperation")):
                raise
        params = {"REFRESH_TOKEN": refresh_token}
        if self.device_key:
            params["DEVICE_KEY"] = self.device_key
        return self._call("InitiateAuth", {"AuthFlow": "REFRESH_TOKEN_AUTH", "ClientId": self.client_id, "AuthParameters": params})

    def _call(self, action: str, body: dict) -> dict:
        headers = {
            "Content-Type": "application/x-amz-json-1.1",
            "X-Amz-Target": f"AWSCognitoIdentityProviderService.{action}",
        }
        url = f"https://cognito-idp.{self.region}.amazonaws.com/"
        try:
            status, data = self.http.request("POST", url, headers, json.dumps(body).encode(), label="login refresh")
        except ApiError as err:
            raise AuthUnavailable(str(err)) from None
        try:
            parsed = json.loads(data or b"{}")
        except ValueError:
            parsed = {}
        if status != 200:
            kind = str(parsed.get("__type", "")).split("#")[-1]
            text = f"{kind or 'HTTP ' + str(status)}: {parsed.get('message', '')}".strip(": ")
            if status >= 500 or status == 429 or kind in {"TooManyRequestsException", "LimitExceededException", "InternalErrorException"}:
                raise AuthUnavailable(text)
            raise AuthError(text)
        return parsed.get("AuthenticationResult") or {}


class Notifier:
    def __init__(self, cfg: Config, http: Http, log):
        self.cfg, self.http, self.log = cfg, http, log

    def ntfy_payload(self, note: Notify) -> dict:
        payload = {
            "topic": self.cfg.ntfy_topic,
            "title": note.title,
            "message": note.message,
            "priority": note.priority,
            "tags": list(note.tags),
        }
        if note.url:
            payload["click"] = note.url
            payload["actions"] = [{"action": "view", "label": "Open charger", "url": note.url, "clear": True}]
        return payload

    def send(self, note: Notify) -> bool:
        """True if the alert reached at least one channel (or there's no channel to try)."""
        delivered = False
        if self.cfg.has_ntfy:
            headers = {"Content-Type": "application/json"}
            if self.cfg.ntfy_token:
                headers["Authorization"] = f"Bearer {self.cfg.ntfy_token}"
            body = json.dumps(self.ntfy_payload(note)).encode()
            try:
                status, data = self.http.request("POST", self.cfg.ntfy_server.rstrip("/") + "/", headers, body, "ntfy publish")
                if status >= 300:
                    self.log(f"push failed: HTTP {status} {_error_detail(data)}", detail=True)
                else:
                    delivered = True
            except ApiError as err:
                self.log(f"push failed: {err}", detail=True)
        if note.sms and self.cfg.has_sms:
            delivered = self.send_sms(f"{note.title}\n{note.message}") or delivered
        if not (self.cfg.has_ntfy or self.cfg.has_sms):
            self.log(f"[{note.kind}] {note.title}: {note.message}", detail=True)
            return True
        if delivered:
            self.log(f"sent {note.kind}", detail=True)
        return delivered

    def send_sms(self, text: str) -> bool:
        text = sms_safe(text)
        url = f"https://api.twilio.com/2010-04-01/Accounts/{urllib.parse.quote(self.cfg.twilio_sid)}/Messages.json"
        body = urllib.parse.urlencode({"To": self.cfg.sms_to, "From": self.cfg.twilio_from, "Body": text}).encode()
        auth = base64.b64encode(f"{self.cfg.twilio_sid}:{self.cfg.twilio_token}".encode()).decode()
        headers = {"Authorization": f"Basic {auth}", "Content-Type": "application/x-www-form-urlencoded"}
        try:
            status, data = self.http.request("POST", url, headers, body, "sms send")
        except ApiError as err:
            self.log(f"sms failed: {err}", detail=True)
            return False
        if status >= 300:
            self.log(f"sms failed: HTTP {status} {_error_detail(data)}", detail=True)
            return False
        return True


# --------------------------------------------------------------------------- state


def state_key(cfg: Config) -> str | None:
    """Key material for sealing the state file: the ntfy topic is a high-entropy secret
    that never rotates. Without one (local testing), the state stays plain JSON."""
    return f"{cfg.charger_name}\n{cfg.ntfy_topic}" if cfg.ntfy_topic else None


def _fresh_state() -> dict:
    return {"version": 1, "session": None, "last_seen_available": None}


def load_state(path: str, key: str | None = None) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (FileNotFoundError, ValueError, OSError):
        return _fresh_state()  # missing or unreadable: start fresh rather than crash
    if isinstance(data, dict) and data.get("version") == 2:
        text = TokenVault("state\n" + key).open(str(data.get("sealed", ""))) if key else None
        try:
            data = json.loads(text) if text else None
        except ValueError:
            data = None
        if data is None:
            fresh = _fresh_state()
            fresh["_reset"] = True  # sealed with another key: NTFY_TOPIC or CHARGER_NAME changed
            return fresh
    if isinstance(data, dict) and data.get("version") == 1:
        return data
    return _fresh_state()


def save_state(path: str, state: dict, key: str | None = None) -> None:
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    if key:
        text = json.dumps(state, sort_keys=True, separators=(",", ":"))
        text += " " * (-len(text) % STATE_PAD)  # pad to a fixed size bucket
        payload = json.dumps({"version": 2, "sealed": TokenVault("state\n" + key).seal(text)})
    else:
        payload = json.dumps(state, indent=1, sort_keys=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(payload)
    os.replace(tmp, path)


# --------------------------------------------------------------------------- orchestration


def make_logger(cfg: Config):
    # On GitHub Actions in a public repo the run logs are public: keep them bland
    # unless DEBUG is on.
    public = os.environ.get("GITHUB_ACTIONS") == "true" and not cfg.debug

    def log(message: str, detail: bool = False) -> None:
        if detail and public:
            return
        print(message, flush=True)

    return log


def select_port(charger: dict, port_id: str | None) -> dict:
    ports = charger.get("ports") or []
    if port_id:
        for port in ports:
            if str(port.get("portId")) == str(port_id):
                return port
        raise ConfigError(f"Charger has no port {port_id!r}")
    return ports[0] if ports else {}


def charger_page_url(cfg: Config) -> str:
    return f"{cfg.site_base}/{urllib.parse.quote(cfg.charger_name.lower())}"


def find_my_session(cl: ChargeLab, token: str, charger: dict, port: dict, state: dict) -> SessionInfo | None:
    mine = [
        s
        for s in cl.active_sessions(token)
        if s.get("chargerId") == charger.get("chargerId")
        and (not port.get("portId") or str(s.get("portId")) == str(port.get("portId")))
    ]
    if mine:
        data = mine[0]
        if "createTime" not in data or "runningTotals" not in data:
            data = cl.session(str(data.get("sessionId")), token) or data
        return SessionInfo.from_api(data, active=True)
    rec = state.get("session") or {}
    if rec.get("id"):  # the session we were tracking left the active list: ask about it directly
        data = cl.session(rec["id"], token)
        if data:
            return SessionInfo.from_api(data)  # its own status says whether it's really over
    return None


def _note_failure(state: dict, now: datetime, err: Exception, send, log) -> None:
    log(f"error: {err}")
    first = from_iso(state.get("failing_since")) or now
    state["failing_since"] = iso(first)
    warned = from_iso(state.get("failure_warned_at"))
    if now - first >= timedelta(minutes=30) and (warned is None or now - warned >= timedelta(hours=12)):
        state["failure_warned_at"] = iso(now)
        send(Notify("bot_error", "⚠️ chargebot can't reach the charger", f"Keeping time-based reminders going. ({err})", 4, ("warning",)))


def _note_auth_problem(state: dict, now: datetime, err: Exception, send, log, fingerprint: str = "") -> None:
    """Warn about the login once, and only after it has failed for 15 minutes straight.
    The bot keeps working in basic mode, so there's no need to nag: one alert per
    episode, until the login works again or the secret changes."""
    log(f"login problem: {err}")
    first = from_iso(state.get("auth_failing_since")) or now
    state["auth_failing_since"] = iso(first)
    already = state.get("auth_warned_at") and state.get("auth_warned_fp") == fingerprint
    if now - first >= timedelta(minutes=15) and not already:
        state["auth_warned_at"], state["auth_warned_fp"] = iso(now), fingerprint
        msg = f"Reminders keep working in basic mode. Redo the login step only if you want the extras back. ({err})"
        send(Notify("auth_error", "⚠️ charge.id login expired", msg, 3, ("key",)))


def _note_crash(state: dict, now: datetime, err: Exception, send) -> None:
    warned = from_iso(state.get("crash_warned_at"))
    if warned is None or now - warned >= timedelta(hours=6):
        state["crash_warned_at"] = iso(now)
        send(Notify("bot_error", "⚠️ chargebot hit an error", f"{type(err).__name__}: {err}"[:300], 4, ("warning",)))


def _snapshot(state: dict) -> dict | None:
    rec = state.get("session")
    if not rec:
        return None
    return {"start": rec.get("start"), "sent": list(rec.get("sent", [])), "last_nag": rec.get("last_nag"), "last_sms": rec.get("last_sms")}


def _undo_reminder(state: dict, note: Notify, snap: dict | None) -> None:
    """A reminder that didn't reach the phone is retried on the next check."""
    rec = state.get("session")
    if not rec:
        return
    rec["sent"] = [k for k in rec.get("sent", []) if k not in note.marks]
    same = snap is not None and snap.get("start") == rec.get("start")
    rec["last_nag"] = snap["last_nag"] if same else None
    rec["last_sms"] = snap["last_sms"] if same else None


REMINDER_KINDS = ("start", "done", "bedtime", "deadline", "over")
OUTBOX_MAX_AGE = timedelta(hours=2)


def _queue(state: dict, note: Notify, now: datetime) -> None:
    item = asdict(note)
    item["tags"], item["marks"], item["queued_at"] = list(note.tags), list(note.marks), iso(now)
    state["outbox"] = (state.get("outbox") or [])[-4:] + [item]


def _flush_outbox(state: dict, now: datetime, send) -> None:
    """Retry alerts (summaries, errors) that didn't get through last time; give up after 2 hours."""
    kept = []
    for item in state.pop("outbox", None) or []:
        queued = from_iso(item.get("queued_at")) or now
        if now - queued > OUTBOX_MAX_AGE:
            continue
        fields = {k: item[k] for k in ("kind", "title", "message", "priority", "sms", "url") if k in item}
        note = Notify(tags=tuple(item.get("tags") or ()), **fields)
        if not send(note):
            kept.append(item)
    if kept:
        state["outbox"] = kept


def _deliver(engine: Engine, actions: list, snap, notifier: Notifier, cl: ChargeLab, token, session, now, log) -> None:
    for action in actions:
        if isinstance(action, StopSession):
            try:
                cl.stop(action.session_id, token)
                notes = engine.after_stop(now, session, ok=True)
            except ApiError as err:
                notes = engine.after_stop(now, session, ok=False, error=str(err))
            for note in notes:
                notifier.send(note)
            continue
        delivered = notifier.send(action)
        if delivered:
            continue
        if action.kind in REMINDER_KINDS or action.kind.startswith("before-"):
            _undo_reminder(engine.state, action, snap)  # the engine will send it again, fresh
        else:
            _queue(engine.state, action, now)


def run_tick(cfg: Config, state_path: str, http: Http | None = None, now: datetime | None = None, notifier=None) -> int:
    log = make_logger(cfg)
    http = http or Http()
    now = now or datetime.now(timezone.utc)
    notifier = notifier or Notifier(cfg, http, log)
    key = state_key(cfg)
    state = load_state(state_path, key)

    def send(note: Notify) -> bool:
        try:
            tz = ZoneInfo(state.get("tz") or cfg.timezone or "UTC")
        except (ValueError, KeyError):
            tz = ZoneInfo("UTC")
        return notifier.send(apply_quiet(note, cfg.quiet_hours, tz, now))

    try:
        if state.pop("_reset", False):
            send(Notify("bot_error", "⚠️ chargebot started fresh",
                        "Its saved data couldn't be read (did NTFY_TOPIC or CHARGER_NAME change?). "
                        "A session in progress may show estimated times.", 3, ("warning",)))
        _flush_outbox(state, now, send)
        return _run_tick(cfg, state, state_path, key, http, now, notifier, send, log)
    except Exception as err:  # never fail silently: tell the phone, keep the state
        log(f"unexpected error: {type(err).__name__}")
        try:
            _note_crash(state, now, err, send)
        except Exception:
            pass
        return 0
    finally:
        save_state(state_path, state, key)


def _run_tick(cfg, state, state_path, key, http, now, notifier, send, log) -> int:
    cl = ChargeLab(http, cfg.api_base)
    try:
        charger = cl.charger(cfg.charger_name)
    except ApiError as err:
        _note_failure(state, now, err, send, log)
        # Keep the clock-based reminders going from what the last good check saw.
        if state.get("session") and state.get("pricing") and state.get("tz"):
            engine = Engine(cfg, state, Pricing(**state["pricing"]), ZoneInfo(state["tz"]), charger_page_url(cfg))
            engine.session_lookup_ok = False
            snap = _snapshot(state)
            _deliver(engine, engine.tick(now, None, None), snap, notifier, cl, None, None, now, log)
        return 0
    state.pop("failing_since", None)

    try:
        port = select_port(charger, cfg.port_id)
        tz = ZoneInfo(cfg.timezone or (charger.get("location") or {}).get("timeZone") or "UTC")
    except (ConfigError, ValueError, KeyError) as err:
        log(f"config error: {err}")
        return 2
    try:
        pricing = parse_pricing(charger, cfg)
    except Exception as err:  # odd pricing data: keep using what worked last time
        if not state.get("pricing"):
            raise
        log(f"pricing unreadable ({type(err).__name__}); using the last known rules")
        pricing = Pricing(**state["pricing"])
    state["tz"], state["pricing"] = tz.key, asdict(pricing)

    session = None
    token = None
    lookup_ok = True
    if cfg.chargelab_login:
        auth_store = state.setdefault("auth", {})
        auth = None
        try:
            auth = CognitoAuth(http, cfg.chargelab_login, cfg.cognito_client_id, cfg.cognito_region, auth_store)
            token = auth.access_token()
            save_state(state_path, state, key)  # a rotated login must survive anything that follows
            state.pop("auth_failing_since", None)
            state.pop("auth_warned_at", None)
            session = find_my_session(cl, token, charger, port, state)
        except AuthUnavailable as err:
            lookup_ok = False
            log(f"login service unreachable: {err}")
        except AuthError as err:
            lookup_ok = False
            _note_auth_problem(state, now, err, send, log, auth.vault.fingerprint if auth else "")
        except ApiError as err:
            lookup_ok = False
            if err.status == 401:
                auth_store.pop("access", None)
                auth_store.pop("access_expires", None)
                _note_auth_problem(state, now, err, send, log, auth.vault.fingerprint if auth else "")
            else:
                log(f"session lookup failed: {err}", detail=True)
        except Exception as err:  # malformed session data: basic mode for this check
            lookup_ok = False
            log(f"session data unreadable ({type(err).__name__}); using basic mode this check", detail=True)

    engine = Engine(cfg, state, pricing, tz, charger_page_url(cfg))
    engine.session_lookup_ok = lookup_ok
    snap = _snapshot(state)
    _deliver(engine, engine.tick(now, port.get("status"), session), snap, notifier, cl, token, session, now, log)
    log(f"port={port.get('status')} session={'yes' if state.get('session') else 'no'}", detail=True)
    log("ok")
    return 0


def run_check(cfg: Config, http: Http | None = None, state_path: str | None = None) -> int:
    """Setup report. Goes to your phone when notifications are set up, so nothing personal
    lands in public CI logs."""
    log = make_logger(cfg)
    http = http or Http()
    notifier = Notifier(cfg, http, log)
    lines: list[str] = []
    ok = True
    cl = ChargeLab(http, cfg.api_base)
    try:
        charger = cl.charger(cfg.charger_name)
        port = select_port(charger, cfg.port_id)
        tz_name = cfg.timezone or (charger.get("location") or {}).get("timeZone") or "UTC"
        pricing = parse_pricing(charger, cfg)
        lines.append(f"✅ Found charger {charger.get('name')} (port status: {port.get('status', 'unknown')}).")
        lines.append(f"Pricing: {pricing.describe()}")
        if pricing.source == "none":
            lines.append("⚠️ No plugged-in fee found. Set WINDOW_MINUTES and OVER_RATE to tell me the rules.")
        lines.append(f"Time zone: {tz_name}.")
    except (ApiError, ConfigError) as err:
        ok = False
        charger, port = None, {}
        lines.append(f"❌ Couldn't look up the charger: {err}")

    if cfg.quiet_hours:
        q = cfg.quiet_hours
        lines.append(f"Quiet hours: {q[0].strftime('%H:%M')}–{q[1].strftime('%H:%M')}.")
    else:
        lines.append("Quiet hours: off.")
    lines.append(f"Reminders: {', '.join(f'{m} min' for m in cfg.remind_before)} before, then every {cfg.nag_every} min.")
    lines.append(f"SMS: {'on' if cfg.has_sms else 'off'}.")

    if cfg.chargelab_login:
        try:
            state = load_state(state_path, state_key(cfg)) if state_path else {}
            token = CognitoAuth(http, cfg.chargelab_login, cfg.cognito_client_id, cfg.cognito_region, state.setdefault("auth", {})).access_token()
            if state_path:
                save_state(state_path, state, state_key(cfg))
            found = find_my_session(cl, token, charger, port, {}) if charger else None
            lines.append(
                "✅ charge.id login works"
                + (f": active session since {fmt_clock(found.start, ZoneInfo(tz_name))}." if found else " (no active session right now).")
            )
        except (AuthError, ApiError) as err:
            ok = False
            lines.append(f"❌ charge.id login failed: {err}")
        paused = state_path and load_state(state_path, state_key(cfg)).get("auto_stop_disabled")
        lines.append("Auto-stop: " + ("off" if not cfg.auto_stop else "paused (Stop didn't end billing)" if paused else "on") + ".")
    else:
        lines.append("charge.id login: not set (basic mode; times are estimated from the charger's status).")

    report = "\n".join(lines)
    if cfg.has_ntfy or cfg.has_sms:
        notifier.send(Notify("check", "chargebot setup check", report, 3, ("clipboard",)))
        log("setup report sent to your phone")
        log(report, detail=True)
    else:
        log(report, detail=True)
        log("Add NTFY_TOPIC to get reminders (and this report) on your phone.")
    return 0 if ok else 1


def run_test(cfg: Config, http: Http | None = None) -> int:
    log = make_logger(cfg)
    if not (cfg.has_ntfy or cfg.has_sms):
        log("No notification channel configured: set NTFY_TOPIC (and optionally Twilio SMS).")
        return 1
    notifier = Notifier(cfg, http or Http(), log)
    notifier.send(
        Notify(
            "test",
            "👋 chargebot test",
            "Notifications work.",
            3,
            ("wave",),
            sms=cfg.has_sms,
            url=charger_page_url(cfg) if cfg.charger_name else None,
        )
    )
    log("test notification sent")
    return 0


def load_env_file(path: str) -> None:
    with open(path, encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key, value = key.strip(), value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            else:
                value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
            os.environ.setdefault(key, value)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Unplug reminders for ChargeLab building chargers.")
    parser.add_argument("command", nargs="?", default="run", choices=["run", "loop", "check", "test"])
    parser.add_argument("--state", default=".chargebot-state.json", help="where to keep state between checks")
    parser.add_argument("--interval", type=int, default=120, help="seconds between checks in loop mode")
    parser.add_argument("--env-file", help="read KEY=VALUE settings from this file")
    args = parser.parse_args(argv)

    if args.env_file:
        load_env_file(args.env_file)
    try:
        cfg = Config.from_env()
    except ConfigError as err:
        print(f"config error: {err}", file=sys.stderr)
        return 2
    if not cfg.charger_name:
        print("chargebot isn't set up yet: set CHARGER_NAME (see README.md).")
        return 0

    if args.command == "check":
        return run_check(cfg, state_path=args.state)
    if args.command == "test":
        return run_test(cfg)
    if args.command == "loop":
        print(f"chargebot {__version__}: checking every {args.interval}s (Ctrl+C to stop)")
        while True:
            try:
                run_tick(cfg, args.state)
            except Exception as err:  # keep the loop alive no matter what
                print(f"error: {err}", file=sys.stderr)
            _time.sleep(max(30, args.interval))
    return run_tick(cfg, args.state)


if __name__ == "__main__":
    sys.exit(main())
