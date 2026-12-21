"""
Tests of the harvest model (scripts/harvest_model.py, scripts/lindemann_zutz.py).

Run from the repository root:  python -m unittest discover tests

The example is a 2026 Ironman planting on 10 March, run date 5 May: measured weather up to 5 May, and the measured
weather of 6-21 May standing in for the forecast (from soildata-analyse, lz_model/aws_baseline). Its expected result
is the one the original script lz_baseline.py gives, in the shape of model_run.result.
"""

import copy
import datetime as dt
import json
import unittest
from pathlib import Path

from scripts import harvest_model, lindemann_zutz

DATA = Path(__file__).parent / "data"
EXAMPLE = json.loads((DATA / "lz_example_input.json").read_text(encoding="utf-8"))
EXPECTED = json.loads((DATA / "lz_example_result_original.json").read_text(encoding="utf-8"))
PLANTING, RUN_DATE = dt.date(2026, 3, 10), dt.date(2026, 5, 5)
ORIGINAL = {"clock": "thesis", "target_weight_g": 500, "groups": 10, "spread_pct": 11.69,
            "first_harvest_pct": 20, "last_harvest_pct": 90}
VERDONK = {**ORIGINAL, "clock": "fitted"}


def run(settings=ORIGINAL, run_date=RUN_DATE, observed=None, forecast=None, variety="Ironman", code=None):
    return harvest_model.run("lindemann-zutz", settings, PLANTING, run_date,
                             EXAMPLE["weather_observed"] if observed is None else observed,
                             EXAMPLE["weather_forecast"] if forecast is None else forecast,
                             variety_code=code, variety_name=variety)


class ExampleRun(unittest.TestCase):
    def test_same_result_as_the_original_script(self):
        self.assertEqual(run(), EXPECTED)

    def test_harvest_days_of_the_example(self):
        r = run()
        self.assertEqual(r["harvest"], {"first_date": "2026-05-17", "last_date": "2026-05-20"})
        self.assertEqual(r["forecast_until"], "2026-05-21")
        self.assertEqual(len(r["days"]), 17)              # 5 to 21 May
        self.assertEqual(len(r["groups"]), 10)
        self.assertEqual(r["days"][0]["date"], "2026-05-05")
        self.assertEqual(r["groups"][0]["head_start"], "2026-03-31")
        self.assertEqual(r["groups"][9]["head_start"], "2026-04-09")

    def test_harvest_days_follow_the_groups(self):
        """With 10 groups, 20% ready is the day group 2 reaches the target, 90% the day group 9 does."""
        r = run()
        self.assertEqual(r["harvest"]["first_date"], r["groups"][1]["harvest_date"])
        self.assertEqual(r["harvest"]["last_date"], r["groups"][8]["harvest_date"])

    def test_share_ready_is_a_percentage(self):
        days = {d["date"]: d["share_harvestable"] for d in run()["days"]}
        self.assertEqual(days["2026-05-05"], 0)
        self.assertGreaterEqual(days["2026-05-17"], 20)
        self.assertLess(days["2026-05-16"], 20)
        self.assertGreaterEqual(days["2026-05-20"], 90)


class Settings(unittest.TestCase):
    def test_other_percentages_move_the_days(self):
        r = run({**ORIGINAL, "first_harvest_pct": 30, "last_harvest_pct": 80})
        self.assertEqual(r["harvest"]["first_date"], r["groups"][2]["harvest_date"])
        self.assertEqual(r["harvest"]["last_date"], r["groups"][7]["harvest_date"])

    def test_a_lower_target_weight_is_earlier(self):
        early = run({**ORIGINAL, "target_weight_g": 400})["harvest"]["first_date"]
        self.assertLess(early, "2026-05-17")

    def test_the_fitted_clock_uses_the_variety(self):
        r = run(VERDONK)
        self.assertAlmostEqual(r["inputs"]["clock_speed"], 0.42360679774997895)
        self.assertEqual(r["inputs"]["variety"], "Ironman")
        self.assertIsNone(r["harvest"]["first_date"])   # later than the last weather day in this example
        self.assertTrue(any("first harvest day lies after" in w for w in r["warnings"]))

    def test_the_thesis_clock_ignores_the_variety_speed(self):
        self.assertEqual(run(ORIGINAL, variety="Koros")["inputs"]["clock_speed"], 1.0)

    def test_other_group_counts_run(self):
        r = run({**ORIGINAL, "groups": 20})
        self.assertEqual(len(r["groups"]), 20)
        self.assertIsNotNone(r["harvest"]["first_date"])

    def test_settings_the_model_cannot_use(self):
        for bad in ({k: v for k, v in ORIGINAL.items() if k != "clock"}, {**ORIGINAL, "clock": "other"},
                    {**ORIGINAL, "first_harvest_pct": 95}, {**ORIGINAL, "groups": 1}, {**ORIGINAL, "last_harvest_pct": 0}):
            with self.assertRaises(ValueError):
                run(bad)


class Varieties(unittest.TestCase):
    def test_found_by_name_whatever_the_case(self):
        self.assertEqual(run(variety=" ironman ")["inputs"]["plants_per_m2"], 2.963)

    def test_unknown_variety_gets_the_default_with_a_warning(self):
        r = run(variety="Something else")
        self.assertEqual(r["inputs"]["variety"], "default")
        self.assertEqual(r["inputs"]["plants_per_m2"], 2.9)
        self.assertTrue(any("default values used" in w for w in r["warnings"]))

    def test_no_variety_gets_the_default(self):
        self.assertEqual(run(variety=None)["inputs"]["variety"], "default")

    def test_found_by_code_first(self):
        varieties = harvest_model.load_varieties("lindemann-zutz")
        saved = copy.deepcopy(varieties["Koros"])
        try:
            varieties["Koros"]["codes"] = [123456]
            self.assertEqual(run(variety="Ironman", code=123456)["inputs"]["variety"], "Koros")
        finally:
            varieties["Koros"] = saved


class Weather(unittest.TestCase):
    def test_a_missing_measured_day_is_refused(self):
        observed = [d for d in EXAMPLE["weather_observed"] if d["date"][:10] != "2026-04-01"]
        with self.assertRaises(ValueError):
            run(observed=observed)

    def test_without_forecast_only_the_run_date(self):
        r = run(forecast=[])
        self.assertEqual(len(r["days"]), 1)
        self.assertIsNone(r["harvest"]["first_date"])
        self.assertTrue(any("no forecast weather" in w for w in r["warnings"]))

    def test_measured_weather_wins_on_and_before_the_run_date(self):
        forecast = [{**d, "temperature_max": 40.0} for d in EXAMPLE["weather_observed"] if d["date"][:10] <= "2026-05-05"]
        self.assertEqual(run(forecast=forecast + EXAMPLE["weather_forecast"])["days"], EXPECTED["days"])

    def test_run_date_before_planting_is_refused(self):
        with self.assertRaises(ValueError):
            run(run_date=dt.date(2026, 3, 1))


class Contract(unittest.TestCase):
    def test_every_model_returns_the_same_keys(self):
        self.assertEqual(set(run()), set(harvest_model.RESULT_KEYS))

    def test_unknown_model(self):
        with self.assertRaises(ValueError):
            harvest_model.run("other", ORIGINAL, PLANTING, RUN_DATE, [], [])

    def test_model_version(self):
        self.assertEqual(run()["model_version"], lindemann_zutz.MODEL_VERSION)


if __name__ == "__main__":
    unittest.main()
