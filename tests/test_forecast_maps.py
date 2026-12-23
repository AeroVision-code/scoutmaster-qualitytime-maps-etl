"""
Tests of step 6, the forecast maps (scripts/forecast_maps.py).

Run from the repository root:  python -m unittest discover tests

The pixel values are checked against the worked example on the design page (tab Maps): the example field, scenario
original, run date 5 May 2026, with the pixels at places 1, 3.7, 5.5, 8.2 and 10.
"""

import datetime as dt
import json
import shutil
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd
import rasterio
from rasterio.transform import from_origin

from scripts import forecast_maps as fm
from scripts import harvest_forecast as hf
from scripts.variation_references import VariationReferences

DATA = Path(__file__).parent / "data"
RESULT = json.loads((DATA / "lz_example_result_original.json").read_text(encoding="utf-8"))
RUN_DATE = dt.date(2026, 5, 5)
AFTERNOON = dt.datetime(2026, 5, 6, 15, 30, tzinfo=dt.timezone.utc)


class Places(unittest.TestCase):
    def test_evenly_by_rank(self):
        v = np.array([[0.9, 0.1, np.nan], [0.5, 0.3, 0.7]])
        p = fm.places(v, 10)
        self.assertEqual(p[0, 0], 1.0)            # greenest
        self.assertEqual(p[0, 1], 10.0)           # least green
        self.assertTrue(np.isnan(p[0, 2]))
        np.testing.assert_allclose(sorted(p[~np.isnan(p)]), [1, 3.25, 5.5, 7.75, 10])

    def test_only_the_order_counts(self):
        a = fm.places(np.array([[0.1, 0.2, 0.3]]), 10)
        b = fm.places(np.array([[0.1, 0.11, 0.9]]), 10)
        np.testing.assert_array_equal(a, b)

    def test_equal_values_share_a_place(self):
        p = fm.places(np.array([[0.5, 0.5, 0.1]]), 10)
        self.assertEqual(p[0, 0], p[0, 1])

    def test_one_pixel(self):
        self.assertEqual(fm.places(np.array([[0.4]]), 10)[0, 0], 1.0)


class DesignExample(unittest.TestCase):
    """Places 1, 3.7, 5.5, 8.2 and 10 come from 11 pixels in order (place = 1 + 9 × rank / 10)."""

    @classmethod
    def setUpClass(cls):
        variation = np.linspace(1.0, 0.0, 11)[np.newaxis, :]
        cls.v = fm.pixel_values(variation, RESULT["groups"], RUN_DATE)

    def pixel(self, key, rank):
        return self.v[key][0, rank]

    def test_between_groups(self):
        # 30% is greener: place 3.7, between group 3 (123.4 g) and group 4 (114.3 g): 0.3 × 123.4 + 0.7 × 114.3
        self.assertAlmostEqual(self.pixel("head_fw_g", 3), 0.3 * 123.4 + 0.7 * 114.3, places=6)

    def test_table(self):
        doy = lambda d: dt.date.fromisoformat(d).timetuple().tm_yday
        table = {  # rank: weight g, diameter cm, harvest day, days to harvest (design page)
            0: (146, 8.5, doy("2026-05-16"), 11),
            3: (117, 7.6, doy("2026-05-18"), 13),
            5: (100, 7.0, doy("2026-05-18"), 13),
            8: (78, 6.1, doy("2026-05-20"), 15),
            10: (50, 4.9, None, None),
        }
        for rank, (w, d, h, left) in table.items():
            with self.subTest(rank=rank):
                self.assertEqual(round(self.pixel("head_fw_g", rank)), w)
                self.assertAlmostEqual(self.pixel("head_diameter_cm", rank), d, delta=0.05)
                if h is None:
                    self.assertTrue(np.isnan(self.pixel("harvest_doy", rank)))
                    self.assertTrue(np.isnan(self.pixel("days_to_harvest", rank)))
                else:
                    self.assertEqual(self.pixel("harvest_doy", rank), h)
                    self.assertEqual(self.pixel("days_to_harvest", rank), left)

    def test_diameter_matches_the_model(self):
        from scripts import lindemann_zutz
        for g in RESULT["groups"]:
            place = np.array([float(g["group"])])
            w = fm.between_groups(place, [x["head_fw_g"] for x in RESULT["groups"]])[0]
            self.assertAlmostEqual(lindemann_zutz.diameter_cm(w), g["head_diameter_cm"], delta=0.01)


class WhichMaps(unittest.TestCase):
    def test_all_four(self):
        self.assertEqual(fm.maps_to_make(RESULT, RUN_DATE), fm.HEAD_MAPS + fm.HARVEST_MAPS)

    def test_no_head_yet(self):
        early = {**RESULT, "harvest": {"first_date": None, "last_date": None}}
        self.assertEqual(fm.maps_to_make(early, dt.date(2026, 3, 30)), ())

    def test_heads_but_no_harvest_date_yet(self):
        early = {**RESULT, "harvest": {"first_date": None, "last_date": None}}
        self.assertEqual(fm.maps_to_make(early, RUN_DATE), fm.HEAD_MAPS)


class FakeSm:
    """The routes of the variation map, the field and the layers, around one small GeoTIFF."""

    host = "https://dev-api.example/v3/"

    def __init__(self, tif, field_wkt, reference=True):
        self.tif, self.field_wkt, self.reference = tif, field_wkt, reference
        self.uploads = []        # (type_id, acquired_at, copy of the file)
        self.keep = tempfile.mkdtemp()

    def cultivations_variation_layer(self, cultivation_id):
        return {"cultivation_id": cultivation_id, "layer_id": 55, "updated_at": "2026-04-20T00:00:00Z"} \
            if self.reference else None

    def _get(self, endpoint, params=None):
        if endpoint == "layers/55":
            return {"id": 55, "source_url": self.tif, "acquired_at": "2026-04-20"}
        if endpoint.startswith("fields/"):
            return {"id": "f1", "geometry": self.field_wkt}
        raise AssertionError(endpoint)

    def layers(self, field_id, layer_type_id=None):
        rows = [{"id": i, "acquired_at": f"{a}T00:00:00Z", "layer_type": {"id": t}}
                for i, (t, a, _) in enumerate(self.uploads) if t == layer_type_id]
        return pd.DataFrame(rows)

    def layer_create(self, field_id, type_id, acquired_at, file_path):
        copy = str(Path(self.keep) / Path(file_path).name)
        shutil.copy(file_path, copy)
        self.uploads.append((type_id, acquired_at, copy))


class FakeForecastApi:
    def __init__(self, result=RESULT):
        self.result = result

    def scenarios(self):
        return [{"model": "lindemann-zutz", "code": "original", "is_default": False},
                {"model": "lindemann-zutz", "code": "verdonk", "is_default": True}]

    def forecast(self, calendar_id, run_date, model, scenario):
        self.asked = (calendar_id, run_date, model, scenario)
        return {"run_date": run_date.isoformat(), "result": self.result} if self.result else None


CALENDAR = {"id": 101, "field_id": "f1",
            "crop": {"code": hf.BROCCOLI_CROP_CODE, "variety_code": 9, "variety_name": "Ironman"},
            "events": [{"event_type": "plant", "date": "2026-03-10"}]}


class Step(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.tif = str(Path(self.tmp) / "wdvi.tif")
        # 4 × 5 pixels of 0.0001°, the WDVI rising from right to left; one pixel without data
        data = (np.tile(np.linspace(0.6, 0.2, 5), (4, 1)) + np.arange(4)[:, np.newaxis] * 0.01).astype("float32")
        data[0, 0] = -9999
        with rasterio.open(self.tif, "w", driver="GTiff", height=4, width=5, count=1, dtype="float32",
                           crs="EPSG:4326", transform=from_origin(5.0, 52.0, 0.0001, 0.0001), nodata=-9999) as dst:
            dst.write(data[np.newaxis])
        # the field covers the 4 left columns
        self.field = "POLYGON ((5 52, 5.0004 52, 5.0004 51.9996, 5 51.9996, 5 52))"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_four_maps_once_a_day(self):
        sm, api = FakeSm(self.tif, self.field), FakeForecastApi()
        counts = fm.run_step(sm, api, [CALENDAR], VariationReferences(sm, []), now_utc=AFTERNOON, log=lambda *_: None)
        self.assertEqual(counts, {"calendars": 1, "maps": 4})
        self.assertEqual(api.asked, (101, RUN_DATE, "lindemann-zutz", "verdonk"))    # the default scenario
        self.assertEqual({t for t, _, _ in sm.uploads}, set(fm.LAYER_TYPES.values()))
        self.assertTrue(all(a == "2026-05-05" for _, a, _ in sm.uploads))

        weight = next(p for t, _, p in sm.uploads if t == fm.LAYER_TYPES["head_fw_g"])
        with rasterio.open(weight) as src:
            w = src.read(1)
            self.assertEqual(src.nodata, fm.NODATA)
        self.assertEqual(w[0, 0], fm.NODATA)                 # no data on the variation map
        self.assertTrue((w[:, 4] == fm.NODATA).all())        # outside the field
        inside = w[w != fm.NODATA]
        self.assertEqual(len(inside), 15)
        self.assertAlmostEqual(float(inside.max()), 145.5, places=3)  # the greenest pixel is group 1
        self.assertAlmostEqual(float(inside.min()), 49.5, places=3)   # the least green the last group

        # the next hour: nothing again
        counts = fm.run_step(sm, api, [CALENDAR], VariationReferences(sm, []), now_utc=AFTERNOON + dt.timedelta(hours=1), log=lambda *_: None)
        self.assertEqual(counts["maps"], 0)
        self.assertEqual(len(sm.uploads), 4)

    def test_no_variation_map_no_maps(self):
        sm = FakeSm(self.tif, self.field, reference=False)
        counts = fm.run_step(sm, FakeForecastApi(), [CALENDAR], VariationReferences(sm, []), now_utc=AFTERNOON, log=lambda *_: None)
        self.assertEqual((counts["maps"], sm.uploads), (0, []))

    def test_no_forecast_no_maps(self):
        sm = FakeSm(self.tif, self.field)
        counts = fm.run_step(sm, FakeForecastApi(result=None), [CALENDAR], VariationReferences(sm, []), now_utc=AFTERNOON, log=lambda *_: None)
        self.assertEqual((counts["maps"], sm.uploads), (0, []))

    def test_harvest_maps_wait_for_a_harvest_date(self):
        sm = FakeSm(self.tif, self.field)
        early = {**RESULT, "harvest": {"first_date": None, "last_date": None}}
        fm.run_step(sm, FakeForecastApi(result=early), [CALENDAR], VariationReferences(sm, []), now_utc=AFTERNOON, log=lambda *_: None)
        self.assertEqual({t for t, _, _ in sm.uploads}, {fm.LAYER_TYPES[k] for k in fm.HEAD_MAPS})

    def test_empty_map_is_not_uploaded(self):
        # no group reaches 500 g within the forecast: the harvest maps have no value at all
        late = {**RESULT, "groups": [{**g, "harvest_date": None} for g in RESULT["groups"]]}
        sm = FakeSm(self.tif, self.field)
        counts = fm.run_step(sm, FakeForecastApi(result=late), [CALENDAR], VariationReferences(sm, []), now_utc=AFTERNOON, log=lambda *_: None)
        self.assertEqual(counts["maps"], 2)
        self.assertEqual({t for t, _, _ in sm.uploads}, {fm.LAYER_TYPES[k] for k in fm.HEAD_MAPS})

    def test_a_failure_does_not_raise(self):
        sm = FakeSm(str(Path(self.tmp) / "missing.tif"), self.field)
        counts = fm.run_step(sm, FakeForecastApi(), [CALENDAR], VariationReferences(sm, []), now_utc=AFTERNOON, log=lambda *_: None)
        self.assertEqual(counts["maps"], 0)


if __name__ == "__main__":
    unittest.main()
