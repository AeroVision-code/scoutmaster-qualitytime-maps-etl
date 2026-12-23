"""
Step 6 of the task: the four maps of the harvest forecast (Eyebro, design page "Eyebro harvest forecast", Maps).

The model calculates a field as groups of plants from fast to slow (scripts/lindemann_zutz.py). The harvest variation
map of the calendar (its WDVI reference) puts the pixels in order: the greenest pixel gets the place of group 1, the
least green that of the last group, the others lie evenly in between by rank. Only the order counts, not how big the
differences in greenness are. A pixel between two groups gets the value in between, closest to the nearest group.

    head weight      g, from the head weights of the groups on the run date
    head diameter    cm, from the pixel's weight with the model's curve (500 g = 16 cm, 300 g = 12.3 cm)
    harvest day      day of the year on which the pixel reaches the target weight; empty when one of its two groups
                     reaches it after the last forecast day
    days to harvest  harvest day minus the run date

Per calendar, once a day: the forecast of the default scenario for the run date must be DONE (step 5), and the field
needs a variation map. Weight and diameter start once a head has started; harvest day and days to harvest once the
first harvest date is known. A map without any value is not uploaded (the statistics job fails on it). Each map is its
own layer with the run date as its date; the maps of earlier days stay. A map that exists for the run date is not
made again.
"""

import datetime as dt
import os
import tempfile

import numpy as np
import rasterio
from rasterio.features import geometry_mask
from scipy.stats import rankdata

from scripts import lindemann_zutz
from scripts.harvest_forecast import growing_broccoli, run_date_for
from scripts.head_diameter_map import field_boundary

# The four layer types (ScoutMaster-API migration 20261221130000_harvest_forecast_layer_types), testers only.
LAYER_TYPES = {
    "head_fw_g": "42fbdf50-b6e1-4bcc-b753-47c7e490f164",         # Head weight, g
    "head_diameter_cm": "297f3982-fd0e-4c74-849c-368e2afb4b65",  # Head diameter, cm
    "harvest_doy": "2755bad9-81cd-43b1-a4cd-3f49d1a4c204",       # Harvest day, day of the year
    "days_to_harvest": "3f352f59-b021-486b-b445-d753775a2f01",   # Days to harvest, days
}
HEAD_MAPS = ("head_fw_g", "head_diameter_cm")
HARVEST_MAPS = ("harvest_doy", "days_to_harvest")
NODATA = -9999.0


def places(variation, n_groups):
    """
    The place of every pixel, from 1 (greenest) to n_groups (least green), evenly by rank; NaN where the variation
    map has no value. Equal values share their average rank.
    """
    out = np.full(variation.shape, np.nan)
    valid = ~np.isnan(variation)
    count = int(valid.sum())
    if count == 0:
        return out
    if count == 1:
        out[valid] = 1.0
        return out
    rank = rankdata(-variation[valid], method="average") - 1          # 0 = greenest
    out[valid] = 1 + (n_groups - 1) * rank / (count - 1)
    return out


def between_groups(place, values):
    """The value of a place between two groups (values[0] is group 1). NaN when a neighbour has no value."""
    values = np.asarray(values, dtype=float)
    n = len(values)
    p = np.clip(np.nan_to_num(place, nan=1.0), 1, n)
    lower = np.clip(np.floor(p).astype(int), 1, n)
    upper = np.minimum(lower + 1, n)
    t = np.where(np.isnan(place), 0.0, p - lower)
    lo, hi = values[lower - 1], values[upper - 1]
    # Exactly on a group: only that group counts, so a missing next group does not empty it.
    v = np.where(t == 0, lo, lo * (1 - t) + hi * t)
    return np.where(np.isnan(place), np.nan, v)


def _ordinal(day):
    return float(dt.date.fromisoformat(day).toordinal()) if day else np.nan


def pixel_values(variation, groups, run_date):
    """
    The four maps as arrays, from the variation map (NaN outside the field) and the groups of the result.

    Returns:
        dict: head_fw_g, head_diameter_cm, harvest_doy, days_to_harvest (NaN where there is no value).
    """
    groups = sorted(groups, key=lambda g: g["group"])
    place = places(variation, len(groups))
    weight = between_groups(place, [g["head_fw_g"] for g in groups])
    weight = np.where(weight < 0, 0.0, weight)
    diameter = np.where(np.isnan(weight), np.nan,
                        16.0 * (np.nan_to_num(weight) / 500.0) ** (1 / lindemann_zutz.DIAM_POWER))
    ordinal = np.round(between_groups(place, [_ordinal(g.get("harvest_date")) for g in groups]))
    doy = np.full(variation.shape, np.nan)
    has = ~np.isnan(ordinal)
    if has.any():
        days = np.array([dt.date.fromordinal(int(o)).timetuple().tm_yday for o in ordinal[has]], dtype=float)
        doy[has] = days
    return {
        "head_fw_g": weight,
        "head_diameter_cm": diameter,
        "harvest_doy": doy,
        "days_to_harvest": ordinal - run_date.toordinal(),
    }


def maps_to_make(result, run_date):
    """Which maps the result can give on the run date: the head maps once a head started, the harvest maps once
    the first harvest date is known."""
    groups = result.get("groups") or []
    started = any(g.get("head_start") and dt.date.fromisoformat(g["head_start"]) <= run_date for g in groups)
    known = bool((result.get("harvest") or {}).get("first_date"))
    return (HEAD_MAPS if started else ()) + (HARVEST_MAPS if known else ())


def read_variation(path, boundary=None):
    """The first band of the variation map as floats with NaN for no data and outside the field polygon (in the
    map's CRS). Returns (array, transform, crs)."""
    with rasterio.open(path) as src:
        band = src.read(1).astype(float)
        transform, crs, nodata = src.transform, src.crs, src.nodata
    band[band == NODATA] = np.nan
    if nodata is not None:
        band[band == nodata] = np.nan
    band[~np.isfinite(band)] = np.nan
    if boundary is not None:
        outside = geometry_mask([boundary], out_shape=band.shape, transform=transform, invert=False)
        band[outside] = np.nan
    return band, transform, crs


def write_geotiff(path, values, transform, crs, name):
    data = np.where(np.isnan(values), NODATA, values).astype("float32")[np.newaxis, :, :]
    with rasterio.open(path, "w", driver="GTiff", height=data.shape[1], width=data.shape[2], count=1,
                       dtype="float32", crs=crs, transform=transform, nodata=NODATA, compress="deflate") as dst:
        dst.write(data)
        dst.descriptions = (name,)


def existing_dates(SM_API, field_id, layer_type_id):
    """The dates (YYYY-MM-DD) of the field's layers of one type."""
    layers = SM_API.layers(field_id=field_id, layer_type_id=layer_type_id)
    if layers is None or len(layers) == 0:
        return set()
    rows = layers.to_dict("records") if hasattr(layers, "to_dict") else list(layers)
    out = set()
    for r in rows:
        lt = r.get("layer_type")
        if isinstance(lt, dict) and lt.get("id") not in (None, layer_type_id):
            continue
        if r.get("acquired_at"):
            out.add(str(r["acquired_at"])[:10])
    return out


def update_calendar_maps(SM_API, fapi, c, scenario, run_date, references, log=print):
    """
    The maps of one calendar for the run date. Never raises.

    Returns:
        list[str]: The maps uploaded.
    """
    cid, field_id = int(c["id"]), c["field_id"]
    try:
        forecast = fapi.forecast(cid, run_date, scenario["model"], scenario["code"])
        result = (forecast or {}).get("result") if forecast else None
        if not result:
            log(f"   ⏩ maps {cid}: no DONE forecast of {scenario['code']} for {run_date}")
            return []
        wanted = maps_to_make(result, run_date)
        if not wanted:
            log(f"   ⏩ maps {cid}: no head started yet")
            return []
        todo = [k for k in wanted if run_date.isoformat() not in existing_dates(SM_API, field_id, LAYER_TYPES[k])]
        if not todo:
            log(f"   ⏩ maps {cid}: already made for {run_date}")
            return []
        reference = references.get(cid, c.get("project_id"))
        if reference is None:
            log(f"   ⏩ maps {cid}: no variation map")
            return []
        layer = SM_API._get(f"layers/{int(reference['layer_id'])}")
        if not layer or not layer.get("source_url"):
            log(f"   ❌ maps {cid}: variation map layer {reference['layer_id']} has no file")
            return []
        with rasterio.open(layer["source_url"]) as src:
            crs = src.crs
        boundary = field_boundary(SM_API, field_id, crs) if crs is not None else None
        variation, transform, crs = read_variation(layer["source_url"], boundary)
        values = pixel_values(variation, result["groups"], run_date)

        uploaded = []
        with tempfile.TemporaryDirectory() as tmp:
            for key in todo:
                if np.isnan(values[key]).all():
                    log(f"   ⏩ maps {cid}: {key} has no value → not uploaded")
                    continue
                path = os.path.join(tmp, f"{field_id}_{run_date.isoformat()}_{key}.tiff")
                write_geotiff(path, values[key], transform, crs, key)
                SM_API.layer_create(field_id=field_id, type_id=LAYER_TYPES[key], acquired_at=run_date.isoformat(),
                                    file_path=path)
                uploaded.append(key)
                log(f"   ✅ maps {cid}: {key} {np.nanmin(values[key]):.1f}–{np.nanmax(values[key]):.1f} uploaded")
        return uploaded
    except Exception as e:
        log(f"   ❌ maps {cid} failed: {type(e).__name__}: {e}")
        return []


def run_step(SM_API, fapi, calendars, references, now_utc=None, log=print):
    """
    The maps of every growing broccoli calendar, from the default scenario.

    Args:
        calendars (list[dict]): {"id", "project_id", "field_id", "crop", "events"} with the events parsed.
        references (VariationReferences): The variation map of each calendar.

    Returns:
        dict: calendars with maps, and maps uploaded.
    """
    now_utc = now_utc or dt.datetime.now(dt.timezone.utc)
    run_date = run_date_for(now_utc)
    scenario = next((s for s in fapi.scenarios() if s.get("is_default")), None)
    if scenario is None:
        log("   ⚠️ no default scenario → no maps")
        return {"calendars": 0, "maps": 0}
    counts = {"calendars": 0, "maps": 0}
    for c, _ in growing_broccoli(calendars, run_date):
        made = update_calendar_maps(SM_API, fapi, c, scenario, run_date, references, log=log)
        if made:
            counts["calendars"] += 1
            counts["maps"] += len(made)
    return counts
