"""
Tests of the variation map references (scripts/variation_references.py).

Run from the repository root:  python -m unittest discover tests
"""

import unittest

import pandas as pd

from scripts.variation_references import VariationReferences, current_year_calendars


class FakeSM:
    def __init__(self, project_route=True):
        self.project_route = project_route
        self.rows = {1: {"cultivation_id": 1, "layer_id": 11}}
        self.calls = []

    def project_variation_layers(self, project_id):
        self.calls.append(("project", project_id))
        if not self.project_route:
            raise Exception("404")
        return list(self.rows.values())

    def cultivations_variation_layer(self, calendar_id):
        self.calls.append(("calendar", calendar_id))
        return self.rows.get(calendar_id)

    def cultivations_set_variation_layer(self, calendar_id, layer_id):
        self.rows[calendar_id] = {"cultivation_id": calendar_id, "layer_id": layer_id}
        return self.rows[calendar_id]


class References(unittest.TestCase):
    def references(self, sm):
        return VariationReferences(sm, ["p"], log=lambda *_: None)

    def test_one_request_per_project(self):
        sm = FakeSM()
        refs = self.references(sm)
        for _ in range(3):
            self.assertEqual(refs.get(1, "p")["layer_id"], 11)
            self.assertIsNone(refs.get(2, "p"))
        self.assertEqual(sm.calls, [("project", "p")])

    def test_without_the_route_each_calendar_is_asked_once(self):
        sm = FakeSM(project_route=False)
        refs = self.references(sm)
        for _ in range(3):
            self.assertEqual(refs.get(1, "p")["layer_id"], 11)
            self.assertIsNone(refs.get(2, "p"))
        self.assertEqual(sm.calls, [("project", "p"), ("calendar", 1), ("calendar", 2)])

    def test_a_reference_that_was_set_is_used(self):
        refs = self.references(FakeSM())
        self.assertIsNone(refs.get(2, "p"))
        refs.set(2, 22)
        self.assertEqual(refs.get(2, "p")["layer_id"], 22)


class CurrentYear(unittest.TestCase):
    def test_this_year_and_later(self):
        df = pd.DataFrame({"id": [1, 2, 3, 4], "season": [2025, 2026, 2027, None]})
        self.assertEqual(list(current_year_calendars(df, 2026)["id"]), [2, 3, 4])


if __name__ == "__main__":
    unittest.main()
