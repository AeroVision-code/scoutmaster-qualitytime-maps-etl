"""
The fixed input and output of a harvest model, so the task does not depend on which model runs.

The task calls run() once per calendar, scenario and run date. A model gets:
    planting_date, run_date, weather_observed, weather_forecast   (see lindemann_zutz.predict)
    plants_per_m2, clock_speed                                     from harvest_model.json, per variety
    settings                                                       from the scenario (model_scenario.settings)
and returns the result that is stored in model_run.result, with the same top-level keys for every model:
    model_version, forecast_until, inputs, harvest {first_date, last_date}, days, groups, warnings.

A new model is a module with a predict() of that shape, added to MODELS, with its own JSON file of variety values.
"""

import json
from pathlib import Path

from scripts import lindemann_zutz

MODELS = {lindemann_zutz.MODEL: lindemann_zutz}
VARIETY_FILES = {lindemann_zutz.MODEL: Path(__file__).with_name("harvest_model.json")}
RESULT_KEYS = ("model_version", "forecast_until", "inputs", "harvest", "days", "groups", "warnings")

_varieties = {}


def load_varieties(model):
    """The variety values of a model, from its JSON file (read once)."""
    if model not in _varieties:
        data = json.loads(VARIETY_FILES[model].read_text(encoding="utf-8"))
        if data.get("model") != model:
            raise ValueError(f"{VARIETY_FILES[model].name} is for model {data.get('model')!r}, not {model!r}")
        if "default" not in data.get("varieties", {}):
            raise ValueError(f"{VARIETY_FILES[model].name} has no default variety")
        _varieties[model] = data["varieties"]
    return _varieties[model]


def variety_values(model, variety_code=None, variety_name=None):
    """
    The values of a variety: by its ScoutMaster variety code, else by its name, else the default.

    Returns:
        tuple[dict, str]: The values (plants_per_m2, clock_speed) and which entry they came from.
    """
    varieties = load_varieties(model)
    name = (variety_name or "").strip().lower()
    for key, v in varieties.items():
        if key == "default":
            continue
        if variety_code is not None and str(variety_code) in {str(c) for c in v.get("codes", [])}:
            return v, key
    for key, v in varieties.items():
        if key != "default" and name and name in {n.strip().lower() for n in v.get("names", [key])}:
            return v, key
    return varieties["default"], "default"


def run(model, settings, planting_date, run_date, weather_observed, weather_forecast,
        variety_code=None, variety_name=None):
    """
    Run one model for one calendar and scenario.

    Args:
        model (str): The model of the scenario, such as "lindemann-zutz".
        settings (dict): The settings of the scenario.
        planting_date, run_date (date): Day 1 of the model, and the day the forecast is for.
        weather_observed, weather_forecast (list[dict]): Measured days up to run_date; forecast days after it.
        variety_code, variety_name: The variety of the calendar, to find its values.

    Returns:
        dict: The result for model_run.result. inputs also says which variety entry was used.

    Raises:
        ValueError: An unknown model, or input the model cannot run with.
    """
    if model not in MODELS:
        raise ValueError(f"unknown model {model!r}")
    values, entry = variety_values(model, variety_code, variety_name)
    result = MODELS[model].predict(
        planting_date=planting_date, run_date=run_date,
        weather_observed=weather_observed, weather_forecast=weather_forecast,
        plants_per_m2=values["plants_per_m2"], clock_speed=values["clock_speed"], settings=settings,
    )
    missing = [k for k in RESULT_KEYS if k not in result]
    if missing:
        raise ValueError(f"model {model!r} returned no {', '.join(missing)}")
    result["inputs"]["variety"] = entry
    if entry == "default":
        shown = variety_name or variety_code or "none"
        result["warnings"].append(f"variety {shown} is not in {VARIETY_FILES[model].name}: default values used")
    return result
