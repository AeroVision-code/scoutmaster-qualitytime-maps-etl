"""
Tests of step 5, the harvest forecast (scripts/harvest_forecast.py), with fake routes and the real model.

Run from the repository root:  python -m unittest discover tests

The example field of test_harvest_model.py: Ironman planted 10 March 2026. A task run on 6 May 2026 has 5 May as
its run date, so the weather route gives measured days up to 5 May and forecast days after it.
"""

import copy
import datetime as dt
import json
import unittest
from pathlib import Path

from scripts import harvest_forecast as hf

DATA = Path(__file__).parent / "data"
EXAMPLE = json.loads((DATA / "lz_example_input.json").read_text(encoding="utf-8"))
EXPECTED = json.loads((DATA / "lz_example_result_original.json").read_text(encoding="utf-8"))
AFTERNOON = dt.datetime(2026, 5, 6, 15, 30, tzinfo=dt.timezone.utc)   # after FAIL_FROM_HOUR_UTC
MORNING = dt.datetime(2026, 5, 6, 8, 30, tzinfo=dt.timezone.utc)      # before it
SETTINGS = {"clock": "thesis", "target_weight_g": 500, "groups": 10, "spread_pct": 11.69,
            "first_harvest_pct": 20, "last_harvest_pct": 90}
SCENARIOS = [
    {"id": 1, "model": "lindemann-zutz", "code": "original", "settings": SETTINGS, "is_default": False},
    {"id": 2, "model": "lindemann-zutz", "code": "verdonk", "settings": {**SETTINGS, "clock": "fitted"},
     "is_default": True},
]


def route_days():
    """The example weather as the weather route gives it."""
    return ([{**d, "kind": "observed", "provider": "KNMI"} for d in EXAMPLE["weather_observed"]]
            + [{**d, "kind": "forecast", "provider": "OpenMeteo"} for d in EXAMPLE["weather_forecast"]])


def calendar(cid=101, crop_code=hf.BROCCOLI_CROP_CODE, events=None, variety="Ironman"):
    return {"id": cid, "crop": {"code": crop_code, "name": "Broccoli", "variety_code": 9, "variety_name": variety},
            "events": events if events is not None else [
                {"event_type": "plant", "date": "2026-03-10T00:00:00Z"},
                {"event_type": "harvest", "date": "2026-12-31T00:00:00Z"}]}


class FakeApi:
    """The four routes, in memory, with the store rules of the API (PENDING never replaces DONE)."""

    def __init__(self, scenarios=SCENARIOS, days=None, fail_save_for=()):
        self._scenarios = scenarios
        self.days = route_days() if days is None else days
        self.runs = {}          # (calendar, model, scenario, run_date) -> run
        self.posts = []
        self.weather_calls = []
        self.fail_save_for = set(fail_save_for)

    def scenarios(self):
        return self._scenarios

    def done(self, run_date):
        return {(k[0], k[1], k[2]) for k, r in self.runs.items()
                if k[3] == run_date.isoformat() and r["status"] == "DONE"}

    def weather(self, calendar_id, first, run_date):
        self.weather_calls.append((calendar_id, first, run_date))
        return copy.deepcopy(self.days)

    def save(self, calendar_id, run):
        if calendar_id in self.fail_save_for:
            raise RuntimeError("POST harvest-forecast answered 500")
        run = json.loads(json.dumps(run, default=str))
        self.posts.append((calendar_id, run))
        key = (calendar_id, run["model"], run["scenario"], run["run_date"])
        if self.runs.get(key, {}).get("status") == "DONE" and run["status"] == "PENDING":
            return self.runs[key]
        self.runs[key] = run
        return run


def quiet(*_):
    pass


class RunDate(unittest.TestCase):
    def test_yesterday_in_the_netherlands(self):
        self.assertEqual(hf.run_date_for(AFTERNOON), dt.date(2026, 5, 5))
        # 23:30 UTC on 5 May is already 6 May in the Netherlands (summer time)
        self.assertEqual(hf.run_date_for(dt.datetime(2026, 5, 5, 23, 30, tzinfo=dt.timezone.utc)), dt.date(2026, 5, 5))


class WhichCalendars(unittest.TestCase):
    RUN = dt.date(2026, 5, 5)

    def test_growing_broccoli_only(self):
        cals = [
            calendar(1),
            calendar(2, crop_code=1234),                                                       # not broccoli
            calendar(3, events=[{"event_type": "plant", "date": "2026-05-20"}]),               # not planted yet
            calendar(4, events=[{"event_type": "plant", "date": "2026-03-10"},
                                {"event_type": "harvest", "date": "2026-05-01"}]),             # harvested
            calendar(5, events=[{"event_type": "harvest", "date": "2026-06-01"}]),             # no first day
            calendar(6, events=[{"event_type": "sow", "date": "2026-02-01"},
                                {"event_type": "plant", "date": "2026-03-10"},
                                {"event_type": "harvest", "date": "2026-06-01"}]),             # planned harvest later
        ]
        got = {c["id"]: first for c, first in hf.growing_broccoli(cals, self.RUN)}
        self.assertEqual(got, {1: dt.date(2026, 3, 10), 6: dt.date(2026, 2, 1)})

    def test_placeholder_harvest_is_no_harvest(self):
        first, harvest = hf.season([{"event_type": "plant", "date": "2026-03-10"},
                                    {"event_type": "harvest", "date": f"{dt.date.today().year}-12-31"}])
        self.assertEqual((first, harvest), (dt.date(2026, 3, 10), None))


class Weather(unittest.TestCase):
    def test_split(self):
        obs, fc, missing = hf.split_weather(route_days(), dt.date(2026, 3, 10), dt.date(2026, 5, 5))
        self.assertEqual((len(obs), len(fc), missing), (57, 16, []))
        self.assertEqual(set(obs[0]), {"date", *hf.WEATHER_VARIABLES})

    def test_missing_value_and_missing_day(self):
        days = route_days()
        days[-17]["shortwave_radiation_sum"] = None        # 5 May without radiation
        del days[10]                                         # 20 March gone
        _, _, missing = hf.split_weather(days, dt.date(2026, 3, 10), dt.date(2026, 5, 5))
        self.assertEqual(missing, [dt.date(2026, 3, 20), dt.date(2026, 5, 5)])

    def test_forecast_day_is_not_measured(self):
        days = route_days()
        days[56]["kind"] = "forecast"                        # 5 May only as a forecast
        _, _, missing = hf.split_weather(days, dt.date(2026, 3, 10), dt.date(2026, 5, 5))
        self.assertEqual(missing, [dt.date(2026, 5, 5)])


class Step(unittest.TestCase):
    def test_done_with_the_example_result(self):
        api = FakeApi()
        counts = hf.run_step(api, [calendar()], now_utc=AFTERNOON, log=quiet)
        self.assertEqual(counts["done"], 2)
        statuses = [(r["scenario"], r["status"]) for _, r in api.posts]
        self.assertEqual(statuses, [("original", "PENDING"), ("original", "DONE"),
                                    ("verdonk", "PENDING"), ("verdonk", "DONE")])
        original = api.runs[(101, "lindemann-zutz", "original", "2026-05-05")]
        self.assertEqual(original["result"]["harvest"], EXPECTED["harvest"])
        self.assertEqual(original["model_version"], EXPECTED["model_version"])
        self.assertEqual(original["result"]["inputs"]["variety"], "Ironman")

    def test_second_run_of_the_day_skips_done(self):
        api = FakeApi()
        hf.run_step(api, [calendar()], now_utc=AFTERNOON, log=quiet)
        n_posts, n_weather = len(api.posts), len(api.weather_calls)
        counts = hf.run_step(api, [calendar()], now_utc=AFTERNOON + dt.timedelta(hours=1), log=quiet)
        self.assertEqual(counts["skipped_done"], 2)
        self.assertEqual((len(api.posts), len(api.weather_calls)), (n_posts, n_weather))

    def test_only_the_missing_scenario_runs_again(self):
        api = FakeApi()
        api.runs[(101, "lindemann-zutz", "original", "2026-05-05")] = {"status": "DONE"}
        hf.run_step(api, [calendar()], now_utc=AFTERNOON, log=quiet)
        self.assertEqual({r["scenario"] for _, r in api.posts}, {"verdonk"})

    def test_incomplete_weather_waits_in_the_morning(self):
        days = [d for d in route_days() if d["date"] != "2026-05-05"]
        api = FakeApi(days=days)
        counts = hf.run_step(api, [calendar()], now_utc=MORNING, log=quiet)
        self.assertEqual(counts["waiting"], 1)
        self.assertEqual(api.posts, [])

    def test_incomplete_weather_fails_in_the_afternoon(self):
        days = [d for d in route_days() if d["date"] != "2026-05-05"]
        api = FakeApi(days=days)
        counts = hf.run_step(api, [calendar()], now_utc=AFTERNOON, log=quiet)
        self.assertEqual(counts["failed"], 2)
        for _, run in api.posts:
            self.assertEqual((run["status"], run["failure_reason_code"]), ("FAILED", "WEATHER_INCOMPLETE"))
            self.assertNotIn("result", run)
        # and the next hour, once the weather is there, it becomes DONE
        api.days = route_days()
        counts = hf.run_step(api, [calendar()], now_utc=AFTERNOON + dt.timedelta(hours=1), log=quiet)
        self.assertEqual(counts["done"], 2)

    def test_model_error_is_failed_and_the_others_go_on(self):
        bad = {**SCENARIOS[0], "settings": {"clock": "nope"}}
        api = FakeApi(scenarios=[bad, SCENARIOS[1]])
        counts = hf.run_step(api, [calendar()], now_utc=AFTERNOON, log=quiet)
        self.assertEqual((counts["failed"], counts["done"]), (1, 1))
        failed = api.runs[(101, "lindemann-zutz", "original", "2026-05-05")]
        self.assertEqual(failed["failure_reason_code"], "MODEL_ERROR")
        self.assertIn("ValueError", failed["error"])

    def test_a_failing_post_does_not_stop_the_other_calendars(self):
        api = FakeApi(fail_save_for={101})
        counts = hf.run_step(api, [calendar(101), calendar(102)], now_utc=AFTERNOON, log=quiet)
        self.assertEqual((counts["errors"], counts["done"]), (2, 2))

    def test_unknown_model_is_skipped(self):
        api = FakeApi(scenarios=[{**SCENARIOS[0], "model": "other-model"}])
        counts = hf.run_step(api, [calendar()], now_utc=AFTERNOON, log=quiet)
        self.assertEqual(api.posts, [])
        self.assertEqual(counts["done"], 0)

    def test_no_broccoli_no_calls(self):
        api = FakeApi()
        hf.run_step(api, [calendar(crop_code=1)], now_utc=AFTERNOON, log=quiet)
        self.assertEqual((api.posts, api.weather_calls), ([], []))


class Routes(unittest.TestCase):
    """ForecastApi against a fake requests: the paths, the query and the body."""

    def setUp(self):
        self.calls = []
        test = self

        class Resp:
            def __init__(self, body, status=200):
                self.body, self.status_code, self.ok, self.text = body, status, status < 400, json.dumps(body)

            def json(self):
                return self.body

            def raise_for_status(self):
                if not self.ok:
                    raise RuntimeError(self.status_code)

        def get(url, headers=None, params=None, timeout=None):
            test.calls.append(("GET", url, params))
            if url.endswith("model-runs"):
                page = params["page"]
                return Resp({"data": [{"cultivation_id": page, "model": "lindemann-zutz", "scenario": "verdonk"}],
                             "pagination": {"total": 2, "page": page, "limit": 1, "total_pages": 2}})
            if url.endswith("/weather"):
                return Resp({"data": {"days": route_days()}})
            return Resp({"data": SCENARIOS})

        def post(url, headers=None, data=None, timeout=None):
            test.calls.append(("POST", url, json.loads(data)))
            return Resp({"data": {"id": 1}})

        class Sm:
            host = "https://dev-api.example/v3/"

            def _get_headers(self):
                return {"Authorization": "Bearer x"}

        self._orig = (hf.requests.get, hf.requests.post)
        hf.requests.get, hf.requests.post = get, post
        self.api = hf.ForecastApi(Sm())

    def tearDown(self):
        hf.requests.get, hf.requests.post = self._orig

    def test_done_follows_pages(self):
        self.assertEqual(self.api.done(dt.date(2026, 5, 5)),
                         {(1, "lindemann-zutz", "verdonk"), (2, "lindemann-zutz", "verdonk")})
        self.assertEqual(self.calls[0][2]["status"], "DONE")
        self.assertEqual(self.calls[0][2]["run_date"], "2026-05-05")

    def test_weather_query(self):
        self.api.weather(101, dt.date(2026, 3, 10), dt.date(2026, 5, 5))
        _, url, params = self.calls[0]
        self.assertTrue(url.endswith("calendars/101/weather"))
        self.assertEqual(params, {"from": "2026-03-10", "to": "2026-05-25",
                                  "variables": "temperature_min,temperature_max,shortwave_radiation_sum"})

    def test_save_writes_dates_as_text(self):
        self.api.save(101, {"status": "DONE", "result": {"day": dt.date(2026, 5, 5)}})
        method, url, body = self.calls[0]
        self.assertEqual((method, url.split("/v3/")[1]), ("POST", "calendars/101/harvest-forecast"))
        self.assertEqual(body["result"]["day"], "2026-05-05")


if __name__ == "__main__":
    unittest.main()
