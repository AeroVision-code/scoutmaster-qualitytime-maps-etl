"""
Step 5 of the task: the harvest forecast (Eyebro, database version 2 of the design page "Eyebro harvest forecast").

Per broccoli calendar that is planted and not harvested yet, and per active scenario (GET model-scenarios):
    1. skip it when that calendar and scenario already have a DONE run for the run date (yesterday, Dutch time);
    2. get the weather of the calendar: measured from planting up to the run date, forecast after it;
    3. store the run as PENDING, run the model (scripts/harvest_model.py), and store it as DONE with the result,
       or as FAILED with a reason (POST calendars/{id}/harvest-forecast).

The task runs every hour, so a calendar is done once a day: the first run after the weather of yesterday is complete.
Until FAIL_FROM_HOUR_UTC, a calendar whose weather is not complete yet is skipped without a row and tried again an
hour later. From then on it becomes FAILED with WEATHER_INCOMPLETE, and later runs of the day still try it again.

A failed model or a failed POST never stops the other calendars. A run that stays PENDING means the task stopped
during it; the next hour picks it up again.
"""

import datetime as dt
import json

import requests

from scripts import harvest_model

BROCCOLI_CROP_CODE = 2040206
WEATHER_VARIABLES = ("temperature_min", "temperature_max", "shortwave_radiation_sum")
# Forecast days to ask for after the run date. The weather route stops at its last forecast day anyway.
FORECAST_DAYS = 20
# From this hour (UTC) incomplete weather is a failure. The weather of yesterday is usually complete at 14:00 UTC.
FAIL_FROM_HOUR_UTC = 14
# The first day of the model: the first of these events.
START_EVENT_TYPES = ("sow", "plant")
MAX_ERROR_CHARS = 4000

try:
    from zoneinfo import ZoneInfo
    _NL = ZoneInfo("Europe/Amsterdam")
except Exception:  # no time zone data in the image: a fixed winter offset is close enough for a date
    _NL = dt.timezone(dt.timedelta(hours=1))


def run_date_for(now_utc):
    """The run date at a moment: yesterday in the Netherlands, the last day with measured weather."""
    return now_utc.astimezone(_NL).date() - dt.timedelta(days=1)


def _date(value):
    return dt.date.fromisoformat(str(value)[:10]) if value else None


def season(events):
    """
    (first day, harvest day) of a calendar from its events ({"event_type", "date"} dicts). The first day is the
    earliest sow or plant event. A harvest on 31 December of this year or later is a placeholder and counts as none.
    """
    starts = [_date(e.get("date")) for e in events if e.get("event_type") in START_EVENT_TYPES and e.get("date")]
    harvest = next((_date(e.get("date")) for e in events if e.get("event_type") == "harvest" and e.get("date")), None)
    if harvest is not None and harvest.month == 12 and harvest.day == 31 and harvest.year >= dt.date.today().year:
        harvest = None
    return (min(starts) if starts else None), harvest


def growing_broccoli(calendars, run_date):
    """
    The calendars that get a forecast: broccoli, planted on or before the run date, and not harvested by then.

    Args:
        calendars (list[dict]): {"id", "crop": {"code", "variety_code", "variety_name"}, "events": [...]}.

    Returns:
        list[tuple[dict, date]]: The calendar and its first day.
    """
    out = []
    for c in calendars:
        crop = c.get("crop") or {}
        if not isinstance(crop, dict) or crop.get("code") != BROCCOLI_CROP_CODE:
            continue
        first, harvest = season(c.get("events") or [])
        if first is None or first > run_date:
            continue
        if harvest is not None and harvest <= run_date:
            continue
        out.append((c, first))
    return out


def split_weather(days, first, run_date):
    """
    The weather route's days as the model's input.

    Returns:
        tuple: (observed days up to the run date, forecast days after it, the dates from the first day up to the
        run date that have no measured value for one of the variables).
    """
    observed, forecast = {}, []
    for d in days or []:
        day = _date(d.get("date"))
        if day is None or any(d.get(k) is None for k in WEATHER_VARIABLES):
            continue
        row = {"date": day.isoformat(), **{k: d[k] for k in WEATHER_VARIABLES}}
        if day <= run_date:
            if d.get("kind") == "observed":
                observed[day] = row
        else:
            forecast.append(row)
    missing, day = [], first
    while day <= run_date:
        if day not in observed:
            missing.append(day)
        day += dt.timedelta(days=1)
    return [observed[k] for k in sorted(observed)], sorted(forecast, key=lambda r: r["date"]), missing


class ForecastApi:
    """The routes of this step, on the task's ScoutMaster API login."""

    def __init__(self, sm_api):
        self.sm = sm_api

    def _get(self, endpoint, params=None):
        r = requests.get(f"{self.sm.host}{endpoint}", headers=self.sm._get_headers(), params=params, timeout=60)
        r.raise_for_status()
        return r.json()

    def scenarios(self):
        """The active scenarios."""
        return self._get("model-scenarios").get("data") or []

    def done(self, run_date):
        """{(calendar id, model, scenario code)} of the runs that are DONE for the run date."""
        out, page = set(), 1
        while True:
            body = self._get("model-runs", {"run_date": run_date.isoformat(), "status": "DONE", "page": page,
                                            "limit": 1000})
            for run in body.get("data") or []:
                out.add((int(run["cultivation_id"]), run["model"], run["scenario"]))
            if page >= ((body.get("pagination") or {}).get("total_pages") or 1):
                return out
            page += 1

    def weather(self, calendar_id, first, run_date):
        to = run_date + dt.timedelta(days=FORECAST_DAYS)
        body = self._get(f"calendars/{calendar_id}/weather", {
            "from": first.isoformat(), "to": to.isoformat(), "variables": ",".join(WEATHER_VARIABLES)})
        return (body.get("data") or {}).get("days") or []

    def forecast(self, calendar_id, run_date, model, scenario):
        """The DONE forecast of a calendar and scenario for the run date ({run_date, ..., result}), or None."""
        body = self._get(f"calendars/{calendar_id}/harvest-forecast", {
            "run_date": run_date.isoformat(), "model": model, "scenario": scenario})
        return (body.get("data") or {}).get("forecast")

    def save(self, calendar_id, run):
        """POST one run. The body goes as JSON text, so dates in the result are written as strings."""
        r = requests.post(f"{self.sm.host}calendars/{calendar_id}/harvest-forecast",
                          headers={**self.sm._get_headers(), "Content-Type": "application/json"},
                          data=json.dumps(run, default=str), timeout=60)
        if not r.ok:
            raise RuntimeError(f"POST harvest-forecast {calendar_id} answered {r.status_code}: {r.text[:300]}")
        return r.json().get("data")


def _error(e):
    return f"{type(e).__name__}: {e}"[:MAX_ERROR_CHARS]


def run_step(api, calendars, now_utc=None, log=print):
    """
    Make the forecasts of one run of the task.

    Args:
        api (ForecastApi): The routes (a fake one in the tests).
        calendars (list[dict]): The calendars of the projects with the Eyebro service, events already parsed.
        now_utc (datetime): The moment of the run (default: now).

    Returns:
        dict: Counts: done, failed, skipped_done, waiting (weather not complete yet), errors (left PENDING or not
        stored).
    """
    now_utc = now_utc or dt.datetime.now(dt.timezone.utc)
    run_date = run_date_for(now_utc)
    may_fail_weather = now_utc.astimezone(dt.timezone.utc).hour >= FAIL_FROM_HOUR_UTC
    counts = {"done": 0, "failed": 0, "skipped_done": 0, "waiting": 0, "errors": 0}

    scenarios = []
    for s in api.scenarios():
        if s.get("model") not in harvest_model.MODELS:
            log(f"   ⚠️ scenario {s.get('code')}: model {s.get('model')} is not in this task → skipped")
            continue
        scenarios.append(s)
    targets = growing_broccoli(calendars, run_date)
    log(f"   run date {run_date}: {len(targets)} growing broccoli calendar(s), {len(scenarios)} scenario(s)")
    if not targets or not scenarios:
        return counts
    done = api.done(run_date)

    for c, first in targets:
        cid = int(c["id"])
        todo = [s for s in scenarios if (cid, s["model"], s["code"]) not in done]
        counts["skipped_done"] += len(scenarios) - len(todo)
        if not todo:
            continue
        log(f"\n   CALENDAR {cid}: first day {first}, {len(todo)} scenario(s) to run")

        try:
            observed, forecast, missing = split_weather(api.weather(cid, first, run_date), first, run_date)
        except Exception as e:
            log(f"   ❌ weather unreadable, tried again next hour: {_error(e)}")
            counts["errors"] += 1
            continue
        if missing and not may_fail_weather:
            log(f"   ⏳ weather not complete yet ({len(missing)} day(s) missing, last {missing[-1]}) → next hour")
            counts["waiting"] += 1
            continue

        crop = c.get("crop") or {}
        for s in todo:
            model_version = harvest_model.MODELS[s["model"]].MODEL_VERSION
            base = {"run_date": run_date.isoformat(), "model": s["model"], "scenario": s["code"],
                    "model_version": model_version}
            try:
                if missing:
                    api.save(cid, {**base, "status": "FAILED", "failure_reason_code": "WEATHER_INCOMPLETE",
                                   "error": f"{len(missing)} day(s) without measured weather, "
                                            f"from {missing[0]} to {missing[-1]}"})
                    log(f"   ❌ {s['code']}: FAILED, weather incomplete ({len(missing)} day(s))")
                    counts["failed"] += 1
                    continue
                api.save(cid, {**base, "status": "PENDING"})
                try:
                    result = harvest_model.run(
                        s["model"], s.get("settings") or {}, first, run_date, observed, forecast,
                        variety_code=crop.get("variety_code"), variety_name=crop.get("variety_name"))
                except Exception as e:
                    api.save(cid, {**base, "status": "FAILED", "failure_reason_code": "MODEL_ERROR",
                                   "error": _error(e)})
                    log(f"   ❌ {s['code']}: FAILED, model error: {_error(e)}")
                    counts["failed"] += 1
                    continue
                api.save(cid, {**base, "status": "DONE", "result": result})
                harvest = result.get("harvest") or {}
                log(f"   ✅ {s['code']}: DONE, harvest {harvest.get('first_date')} to {harvest.get('last_date')}")
                counts["done"] += 1
            except Exception as e:
                log(f"   ❌ {s['code']}: not stored: {_error(e)}")
                counts["errors"] += 1
    return counts
