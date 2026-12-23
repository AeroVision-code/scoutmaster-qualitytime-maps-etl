import os
import json
import numpy as np
import pandas as pd
from scipy.optimize import curve_fit
import rasterio
import geopandas as gpd
from urllib.parse import urlparse
from pathlib import Path
from datetime import datetime, timezone, timedelta

CEST = timezone(timedelta(hours=2))
from dotenv import load_dotenv
import requests

# ============================================================
# ENV + API INIT
# ============================================================
load_dotenv()

from libs.scoutmaster_api.scoutmaster.api import ScoutMasterAPI
from scripts.aws_secrets import get_api_credentials
from scripts.head_diameter_map import update_head_diameter_map
from scripts.variation_references import VariationReferences, current_year_calendars
from scripts.harvest_forecast import ForecastApi, run_step as run_harvest_forecast
from scripts.forecast_maps import run_step as run_forecast_maps

# The API login comes from Secrets Manager (scripts/aws_secrets.py), not from SM_CLIENT_ID / SM_CLIENT_SECRET.
client_id, client_secret = get_api_credentials()

SM_API = ScoutMasterAPI(version="v3")
SM_API.authenticate(client_id=client_id, client_secret=client_secret)


# ============================================================
# CONFIG
# ============================================================
LAYER_TYPE_ID = "0685e79a-d5ca-43f8-a634-6068bdbacfab"
# The copied harvest variation map. No longer made: only read as "already done" for crops that have a copy and no
# reference yet, until backfill_variation_reference.py has run. Remove with that fallback.
HARVEST_VARIATION_LAYER_TYPE_ID = "a4c30c51-0623-415e-b569-38d43d99d89a"
# Variation maps are found for this year's calendars of every project with this service (Eyebro).
EYEBRO_SERVICE_ID = 8
# A calendar needs WDVI images of more than this many dates since planting before the curve is fitted.
MIN_DATES = 7


LOG_DIR = Path("./logs")
LOG_DIR.mkdir(exist_ok=True)

MIN_CONFIDENCE    = 25   # below this → don't publish at all
CONFIRM_CONFIDENCE = 70  # at or above this → mark as confirmed

EVENT_TYPE_IDS = {
    "plant":            1,
    "harvest":          2,
    "inflection_point": 4,
}


# ============================================================
# MODEL
# ============================================================
def logistic4(x, A, K, r, T0):
    return A + (K - A) / (1 + np.exp(-r * (x - T0)))


# ============================================================
# CONFIDENCE SCORE
# ============================================================
def compute_confidence(df, popt):
    x = df["tsum"].to_numpy(float)
    y = df["wdvi"].to_numpy(float)
    A, K, r, T0 = popt

    # N images
    n_score = min(100, len(df) * 5)

    # R²
    y_pred = logistic4(x, *popt)
    ss_res = np.sum((y - y_pred) ** 2)
    ss_tot = np.sum((y - np.mean(y)) ** 2)
    r2 = max(0.0, 1 - ss_res / ss_tot) if ss_tot > 0 else 0.0
    r2_score = r2 * 100

    # Signal height
    signal = float(np.max(y) - np.min(y))
    signal_score = min(100, signal / 0.4 * 100)

    confidence = int(0.25 * n_score + 0.50 * r2_score + 0.25 * signal_score)
    return confidence


# ============================================================
# ALREADY PROCESSED CHECK
# ============================================================
def get_harvest_map(SM_API, field_id):
    try:
        layers = SM_API.layers(field_id=field_id, layer_type_id=HARVEST_VARIATION_LAYER_TYPE_ID)
        if layers is not None and not layers.empty:
            return layers.iloc[0]
        return None
    except:
        return None


def parse_events(raw):
    """Return events as a list of {"event_type": ..., "date": ...} dicts.

    Handles three formats the API/normaliser may return:
      - dict  {"plant": "2022-04-03", ...}   (normalised v3)
      - list  [{"event_type": "plant", ...}]  (raw v3)
      - str   JSON-encoded version of either  (legacy)
    """
    if not raw:
        return []
    if isinstance(raw, str):
        if not raw.strip():
            return []
        raw = json.loads(raw)
    if isinstance(raw, dict):
        result = []
        for k, v in raw.items():
            if isinstance(v, dict):
                result.append(v)
            else:
                result.append({"event_type": k, "date": v})
        return result
    result = []
    for e in raw:
        if isinstance(e, str):
            if e.strip():
                result.append(json.loads(e))
        else:
            result.append(e)
    return result


def get_inflection_status(c):
    try:
        events = parse_events(c.get("events"))
        event = next((e for e in events if e.get("event_type") == "inflection_point"), None)
        if event is None:
            return None, None
        return event.get("status"), event.get("date")
    except Exception:
        return None, None


def plant_date_changed(c, done_at):
    """True when the plant date is later than the moment the variation map was set (planted again since)."""
    try:
        events = parse_events(c.get("events"))

        plant_event = next((e for e in events if e.get("event_type") == "plant"), None)
        if plant_event is None or done_at is None:
            return False

        plant_date = pd.to_datetime(plant_event["date"], utc=True)
        return plant_date > pd.to_datetime(done_at, utc=True)

    except Exception as e:
        print(f"   ⚠️ plant date check failed: {e}")
        return False


def season_bounds(c):
    """(plant date, harvest date) of a calendar as naive UTC timestamps; None where unknown. A harvest date of
    31 December this year or later is a placeholder ("not harvested yet") and counts as unknown."""
    events = {e.get("event_type"): e.get("date") for e in parse_events(c.get("events"))}
    plant = pd.to_datetime(events.get("plant"), utc=True).tz_convert(None) if events.get("plant") else None
    harvest = pd.to_datetime(events.get("harvest"), utc=True).tz_convert(None) if events.get("harvest") else None
    if harvest is not None and harvest.month == 12 and harvest.day == 31 and harvest.year >= datetime.now(CEST).year:
        harvest = None
    return plant, harvest


def in_season(df, plant, harvest):
    """Only the images taken from planting until harvest (as far as those dates are known)."""
    if plant is not None:
        df = df[df["acquired_at"] >= plant]
    if harvest is not None:
        df = df[df["acquired_at"] <= harvest]
    return df


def calendar_state(SM_API, c):
    """
    What earlier runs did for this calendar:
      "new"        no variation map yet
      "replanted"  planted again after the map was set
      "confirmed"  inflection point confirmed: done
      "predicted"  calculate again with the new images
      "done"       a map without a predicted status: done
    The map is the reference (REFERENCES, read once per run). Crops that only have a copy count as done until the
    backfill has set their reference.
    """
    reference = REFERENCES.get(c["id"], c["project_id"])
    if reference is not None:
        done_at = reference.get("updated_at")
    else:
        copy = get_harvest_map(SM_API, c["field_id"])
        done_at = copy.get("created_at") if copy is not None else None
    if done_at is None:
        return "new"
    if plant_date_changed(c, done_at):
        return "replanted"
    status, _ = get_inflection_status(c)
    if status in ("confirmed", "predicted"):
        return status
    return "done"



# ============================================================
# WDVI
# ============================================================
def mean_wdvi_from_path(file_path):
    try:
        parsed = urlparse(file_path)
        ext = Path(parsed.path).suffix.lower().replace(".", "")

        if ext in ["tif", "tiff"]:
            with rasterio.open(file_path) as src:
                data = src.read(1, masked=True)
                if np.ma.count(data) == 0:
                    return None
                return float(data.mean())

        if ext == "geojson":
            gdf = gpd.read_file(file_path)
            if "DN" not in gdf.columns:
                return None
            return float(pd.to_numeric(gdf["DN"], errors="coerce").mean())

    except Exception as e:
        print("❌ WDVI error:", e)
        return None

    return None


# ============================================================
# TSUM
# ============================================================
def get_tsum_series(SM_API, cultivation_id):
    print(f"   → TSUM {cultivation_id}")

    try:
        data = SM_API._get(f"calendars/{cultivation_id}/tsum")
    except Exception as e:
        print("❌ TSUM API failed:", e)
        return None

    if not data or not data.get("tsum"):
        return None

    df = pd.DataFrame(data["tsum"])

    if "value" in df.columns:
        df = df.rename(columns={"value": "tsum"})
    elif "tsum" not in df.columns:
        return None

    if "date" not in df.columns:
        return None

    df["date"] = pd.to_datetime(df["date"], errors="coerce", utc=True)
    df = df.dropna(subset=["date"])
    df["date"] = df["date"].dt.tz_convert(None)

    return df.sort_values("date")


def estimate_t0_date(df_tsum, T0):
    """Estimate the calendar date when cumulative tsum will reach T0."""
    df = df_tsum.sort_values("date")
    tsum_vals = df["tsum"].to_numpy(float)
    dates = pd.to_datetime(df["date"])

    if T0 <= tsum_vals[-1]:
        idx = np.searchsorted(tsum_vals, T0)
        return dates.iloc[min(idx, len(dates) - 1)]

    # Extrapolate: average daily tsum rate over last 30 days
    recent = df.tail(30)
    if len(recent) < 2:
        return dates.iloc[-1]
    day_span = (recent["date"].iloc[-1] - recent["date"].iloc[0]).days
    if day_span <= 0:
        return dates.iloc[-1]
    rate = (recent["tsum"].iloc[-1] - recent["tsum"].iloc[0]) / day_span
    if rate <= 0:
        return dates.iloc[-1]
    days_ahead = (T0 - tsum_vals[-1]) / rate
    return dates.iloc[-1] + pd.Timedelta(days=round(days_ahead))


def tsum_at_date(df_tsum, cultivation_id, acquired_at):
    df = df_tsum[df_tsum["cultivation_id"] == cultivation_id]
    if df.empty:
        return None

    acquired_at = pd.to_datetime(acquired_at)

    # timezone fix
    if getattr(acquired_at, "tzinfo", None):
        acquired_at = acquired_at.tz_convert(None)

    df = df[df["date"] <= acquired_at]
    if df.empty:
        return None

    return float(df.iloc[-1]["tsum"])


# ============================================================
# DELETE HARVEST MAP
# ============================================================
# ============================================================
# VARIATION MAP REFERENCE
# ============================================================
# The API keeps which WDVI layer is the harvest variation map of a calendar (cultivation_variation_layer). That WDVI
# layer is the map: no copy is uploaded. Setting it again with another layer replaces it.
def set_variation_reference(cultivation_id, row):
    layer_id = row.get("layer_id")
    if layer_id is None or pd.isna(layer_id):
        print("   ⚠️ no layer id for the image → reference not set")
        return
    try:
        REFERENCES.set(cultivation_id, int(layer_id))
        print(f"   🔗 reference set to WDVI layer {int(layer_id)}")
    except Exception as e:
        print("   ❌ setting the reference failed:", e)


# ============================================================
# PATCH INFLECTION EVENT
# ============================================================
def patch_inflection_event(SM_API, cultivation_id, existing_events, inflection_date, status="predicted", confidence=None):
    print(f"   📅 patching inflection event → {status} (confidence={confidence})")

    try:
        events = parse_events(existing_events)

        # Convert to API format: event_type_id (int) + date; drop inflection_point
        api_events = []
        for e in events:
            et = e.get("event_type")
            if et == "inflection_point":
                continue
            eid = e.get("event_type_id") or EVENT_TYPE_IDS.get(et)
            if eid is None:
                print(f"   ⚠️ unknown event_type '{et}' — skipped in PATCH")
                continue
            api_events.append({"event_type_id": eid, "date": e["date"]})

        # Append new inflection_point event
        api_events.append({
            "event_type_id": EVENT_TYPE_IDS["inflection_point"],
            "date":          pd.to_datetime(inflection_date).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "status":        status,
            "confidence":    confidence,
        })

        SM_API._patch(f"calendars/{cultivation_id}", {"events": api_events})
        print("   ✅ patch success")

    except Exception as e:
        print("   ❌ patch failed:", e)


# ============================================================
# CLEAN
# ============================================================
def clean_df(df):
    df = df.replace([np.inf, -np.inf], np.nan)
    df = df.dropna(subset=["tsum", "wdvi"])

    agg = {
        "wdvi": "mean",
        "acquired_at": "first",
        "source_url": "first"
    }
    if "layer_id" in df.columns:
        agg["layer_id"] = "first"
    df = df.groupby("tsum", as_index=False).agg(agg)

    return df.sort_values("tsum")


# ============================================================
# POST-HARVEST CLIP
# ============================================================
def clip_postharvest(df, drop_threshold=0.50, min_peak=0.15, min_consecutive=3):
    """Drop observations that follow a sustained WDVI decline after the seasonal peak.

    Scans the WDVI series (sorted by TSUM) and cuts everything from the first
    point of a run of `min_consecutive` observations that all fall more than
    `drop_threshold` below the running maximum.  Requiring multiple consecutive
    drops avoids false triggers on single noisy / cloud-affected images.

    Only activates once the running maximum has reached `min_peak` (prevents
    false triggers on flat early-season noise).
    """
    if len(df) < 4:
        return df

    df = df.sort_values("tsum").reset_index(drop=True)
    wdvi = df["wdvi"].to_numpy(float)
    running_max = np.maximum.accumulate(wdvi)

    drop_mask = (running_max >= min_peak) & (wdvi < (1.0 - drop_threshold) * running_max)

    # Find first run of min_consecutive consecutive True values
    cut = None
    run = 0
    for i, flag in enumerate(drop_mask):
        if flag:
            run += 1
            if run >= min_consecutive:
                cut = i - min_consecutive + 1
                break
        else:
            run = 0

    if cut is None or cut < 4:
        return df

    return df.iloc[:cut].reset_index(drop=True)


# ============================================================
# FIT
# ============================================================
def fit_model(df, p0=None):
    x = df["tsum"].to_numpy(float)
    y = df["wdvi"].to_numpy(float)

    if p0 is None:
        A0 = np.percentile(y, 10)
        K0 = np.percentile(y, 90)
        p0 = [A0, K0, 0.01, np.median(x)]

    try:
        popt, _ = curve_fit(
            logistic4,
            x, y,
            p0=p0,
            bounds=([-np.inf, 0.05, 1e-6, 10], [np.inf, 1.5, np.inf, np.inf]),
            maxfev=100000
        )
        return popt
    except:
        return None


# ============================================================
# START
# ============================================================
print(f"🚀 PIPELINE STARTED — {datetime.now(CEST).strftime('%Y-%m-%d %H:%M:%S') + ' CEST'}")

def get_all(SM_API, endpoint, params=None):
    """Every item of a paged list route (follows pagination.total_pages)."""
    items, page = [], 1
    while True:
        r = requests.get(f"{SM_API.host}{endpoint}", headers=SM_API._get_headers(),
                         params={**(params or {}), "page": page})
        r.raise_for_status()
        body = r.json()
        items.extend(body.get("data") or [])
        if page >= ((body.get("pagination") or {}).get("total_pages") or 1):
            return items
        page += 1


def eyebro_project_ids(SM_API):
    """The projects that have the Eyebro service."""
    ids = []
    for p in get_all(SM_API, "projects"):
        try:
            services = SM_API._get(f"projects/{p['id']}/services") or []
        except Exception as e:
            print(f"   ⚠️ services of project {p['id']} unreadable: {e}")
            continue
        if any(sv.get("id") == EYEBRO_SERVICE_ID for sv in services):
            ids.append(p["id"])
    return ids


project_ids = eyebro_project_ids(SM_API)
print(f"🏷️ projects with service {EYEBRO_SERVICE_ID}: {len(project_ids)}")

calendars = []
for pid in project_ids:
    for cal in get_all(SM_API, f"projects/{pid}/calendars"):
        calendars.append({**cal, "project_id": pid})
df_cult = pd.DataFrame(calendars)
if df_cult.empty:
    print(f"\n✅ DONE — no calendars in projects with service {EYEBRO_SERVICE_ID}")
    raise SystemExit(0)
df_cult = df_cult.drop_duplicates(subset="id")
df_cult["field_id"]   = df_cult["field"].apply(lambda f: f.get("id")   if isinstance(f, dict) else f)
df_cult["field_name"] = df_cult["field"].apply(lambda f: f.get("name") if isinstance(f, dict) else f)
print(f"📦 cultivations: {len(df_cult)}")

# Steps 1, 3 and 4 only do the calendars of this year. Step 2 learns from the finished seasons, so it takes them all;
# steps 5 and 6 pick the growing crops themselves.
df_current = current_year_calendars(df_cult, datetime.now(CEST).year)
print(f"📅 of this year: {len(df_current)}")

REFERENCES = VariationReferences(SM_API, project_ids)

all_rows = []

# ============================================================
# STEP 1 — build dataset
# ============================================================
print("\n🔵 STEP 1")

for _, c in df_current.iterrows():

    field_id = c["field_id"]
    field_name = c["field_name"]

    print("\nFIELD:", field_name)

    state = calendar_state(SM_API, c)
    if state == "confirmed":
        print("   ⏩ confirmed → SKIP")
        continue
    if state == "done":
        print("   ⏩ already has a variation map → SKIP")
        continue
    # new, replanted or predicted → collect this season's images

    plant, harvest = season_bounds(c)

    try:
        df_layers = SM_API.layers(
            field_id=field_id,
            layer_type_id=LAYER_TYPE_ID
        )

        if df_layers is None or df_layers.empty:
            print("   ⚠️ no layers")
            continue

        df_layers["acquired_at"] = pd.to_datetime(df_layers["acquired_at"], utc=True).dt.tz_convert(None)
        df_layers = in_season(df_layers, plant, harvest)
        if df_layers.empty:
            print("   ⚠️ no images since planting")
            continue

        df_tsum = get_tsum_series(SM_API, c["id"])
        if df_tsum is None:
            continue

        df_tsum["cultivation_id"] = c["id"]

        crop = c["crop"]
        crop = crop["name"] if isinstance(crop, dict) else str(crop)

        for _, r in df_layers.iterrows():

            wdvi = mean_wdvi_from_path(r["source_url"])
            tsum = tsum_at_date(df_tsum, c["id"], r["acquired_at"])

            if wdvi is None or tsum is None:
                continue

            all_rows.append({
                "cultivation_id": c["id"],
                "field_id": field_id,
                "crop": crop,
                "tsum": tsum,
                "wdvi": wdvi,
                "acquired_at": r["acquired_at"],
                "source_url": r["source_url"],
                "layer_id": r.get("id"),
            })

        print("   ✅ samples collected")

    except Exception as e:
        print("❌ FIELD ERROR:", e)


# ============================================================
# STEP 2 — crop-level priors from complete-season fields
# ============================================================
print("\n🟡 STEP 2")

crop_priors = {}  # crop name → (A, K, r, T0)
prior_rows  = []

# Use fields that have both a real plant AND harvest date (complete seasons)
for _, c in df_cult.iterrows():
    events = c.get("events") or {}
    def _event_date(e):
        return e.get("date") if isinstance(e, dict) else e
    if isinstance(events, list):
        event_map = {e["event_type"]: e for e in events if "event_type" in e}
        plant_date   = _event_date(event_map.get("plant"))
        harvest_date = _event_date(event_map.get("harvest"))
    elif isinstance(events, dict):
        plant_date   = _event_date(events.get("plant"))
        harvest_date = _event_date(events.get("harvest"))
    else:
        plant_date = harvest_date = None
    if not plant_date or not harvest_date:
        continue
    # Skip placeholder harvest dates (e.g. 2026-12-31 meaning "not yet harvested")
    if pd.to_datetime(harvest_date).year >= datetime.now(CEST).year and \
       pd.to_datetime(harvest_date).month == 12 and pd.to_datetime(harvest_date).day == 31:
        continue

    # Already in all_rows? Use that. Otherwise fetch.
    field_id = c["field_id"]
    existing = [r for r in all_rows if r["cultivation_id"] == c["id"]]
    if existing:
        prior_rows.extend(existing)
        continue

    try:
        df_layers = SM_API.layers(field_id=field_id, layer_type_id=LAYER_TYPE_ID)
        if df_layers is None or df_layers.empty:
            continue
        df_layers["acquired_at"] = pd.to_datetime(df_layers["acquired_at"], utc=True).dt.tz_convert(None)
        df_layers = in_season(df_layers, pd.to_datetime(plant_date, utc=True).tz_convert(None),
                              pd.to_datetime(harvest_date, utc=True).tz_convert(None))
        if df_layers.empty:
            continue
        df_tsum = get_tsum_series(SM_API, c["id"])
        if df_tsum is None:
            continue
        df_tsum["cultivation_id"] = c["id"]
        crop = c["crop"]
        crop = crop["name"] if isinstance(crop, dict) else str(crop)
        n_wdvi_none = 0
        for _, r in df_layers.iterrows():
            wdvi = mean_wdvi_from_path(r["source_url"])
            tsum = tsum_at_date(df_tsum, c["id"], r["acquired_at"])
            if wdvi is None:
                n_wdvi_none += 1
                continue
            if tsum is None:
                continue
            prior_rows.append({"cultivation_id": c["id"], "field_id": field_id, "crop": crop, "tsum": tsum,
                                "wdvi": wdvi, "acquired_at": r["acquired_at"], "source_url": r["source_url"]})
        if n_wdvi_none > 0:
            print(f"   ⚠️ {n_wdvi_none}/{len(df_layers)} layers had no WDVI (url: {df_layers.iloc[0]['source_url'][:80]})")
    except Exception as e:
        print(f"   ❌ prior error: {e}")

MIN_PRIOR_R2   = 0.75   # minimum R² for a field to contribute to the prior
MIN_PRIOR_N    = 10     # minimum images (avoids spurious high-R² fits on 2-4 points)
MAX_PRIOR_R    = 0.10   # exclude unrealistic growth rates

df_prior_all = pd.DataFrame(prior_rows)
good_rows = []

if not df_prior_all.empty:
    for cid, g in df_prior_all.groupby("cultivation_id"):
        g_clean = clean_df(g)
        g_clean = clip_postharvest(g_clean)
        if len(g_clean) < MIN_PRIOR_N:
            continue
        fit = fit_model(g_clean)
        if fit is None:
            continue
        A, K, r, T0 = fit
        if r > MAX_PRIOR_R:
            continue
        x = g_clean["tsum"].to_numpy(float)
        y = g_clean["wdvi"].to_numpy(float)
        y_pred = logistic4(x, *fit)
        ss_res = np.sum((y - y_pred) ** 2)
        ss_tot = np.sum((y - np.mean(y)) ** 2)
        r2 = 1 - ss_res / ss_tot if ss_tot > 0 else 0.0
        if r2 >= MIN_PRIOR_R2:
            good_rows.extend(g.to_dict("records"))

df_prior = pd.DataFrame(good_rows)
n_good = df_prior["cultivation_id"].nunique() if not df_prior.empty else 0
print(f"   {n_good}/{df_prior_all['cultivation_id'].nunique() if not df_prior_all.empty else 0} seasons passed R²≥{MIN_PRIOR_R2}")

if not df_prior.empty:
    for crop, g in df_prior.groupby("crop"):
        g_clean = clean_df(g)
        g_clean = clip_postharvest(g_clean)
        if len(g_clean) < 6:
            continue
        fit = fit_model(g_clean)
        if fit is None:
            continue
        A, K, r, T0 = fit
        crop_priors[crop] = (A, K, r, T0)
        print(f"   [{crop}]  K={K:.3f}  r={r:.4f}  T0={T0:.1f}  (from {n_good} seasons)")

print(f"✅ priors: {len(crop_priors)} crop(s)")


# ============================================================
# STEP 3 — per-field fit + upload + patch
# ============================================================
print("\n🟢 STEP 3")

for _, c in df_current.iterrows():

    field_id = c["field_id"]
    field_name = c["field_name"]

    print("\nFIELD:", field_name)

    state = calendar_state(SM_API, c)
    if state == "confirmed":
        print("   ⏩ confirmed → SKIP")
        continue
    if state == "done":
        print("   ⏩ already processed")
        continue
    if state == "predicted":
        print("   🔄 re-evaluating predicted crop with the new images...")
    elif state == "replanted":
        print("   🔄 planted again since the last map...")

    crop = c["crop"]
    crop = crop["name"] if isinstance(crop, dict) else str(crop)

    df_field = pd.DataFrame([r for r in all_rows if r["cultivation_id"] == c["id"]])

    if df_field.empty:
        print("   ⚠️ not enough data: no images")
        continue

    df_field = clean_df(df_field)  # one row per date

    if len(df_field) < MIN_DATES:
        print(f"   ⚠️ not enough data: {len(df_field)} dates, more than {MIN_DATES - 1} needed")
        continue

    n_before = len(df_field)
    df_field = clip_postharvest(df_field)
    if len(df_field) < n_before:
        print(f"   ✂️  post-harvest clip: {n_before} → {len(df_field)} points")

    if len(df_field) < MIN_DATES:
        print(f"   ⚠️ not enough data after post-harvest clip: {len(df_field)} dates")
        continue

    # Use crop prior as warm-start if available
    p0 = None
    prior = crop_priors.get(crop)
    if prior is not None:
        A_p, K_p, r_p, T0_p = prior
        x = df_field["tsum"].to_numpy(float)
        y = df_field["wdvi"].to_numpy(float)
        p0 = [np.percentile(y, 10), K_p, r_p, np.median(x)]

    fit = fit_model(df_field, p0=p0)
    if fit is None:
        print("   ⚠️ fit failed")
        continue

    A, K, r, T0 = fit

    if K <= A:
        print(f"   ⚠️ K ({K:.3f}) <= A ({A:.3f}) — descending fit → rejected")
        continue

    if not (10 < T0 < 2000):
        print(f"   ⚠️ invalid T0 ({T0:.2f}) → fit rejected")
        continue

    confidence = compute_confidence(df_field, fit)
    print(f"   📈 T0 = {T0:.2f}  |  TSUM max = {df_field['tsum'].max():.2f}  |  confidence = {confidence}")

    if confidence < MIN_CONFIDENCE:
        print(f"   ⚠️ confidence too low ({confidence} < {MIN_CONFIDENCE}) → skip")
        continue

    if df_field["tsum"].max() >= T0:
        print("   🔥 INFLECTION DETECTED")

        df_field["_dist"] = (df_field["tsum"] - T0).abs()
        closest = df_field.loc[df_field["_dist"].idxmin()]
        df_field.drop(columns=["_dist"], inplace=True)
        inflection_date = closest["acquired_at"]

        status = "confirmed" if confidence >= CONFIRM_CONFIDENCE else "predicted"
        # The WDVI image closest to the inflection point becomes the variation map: a reference, no copy.
        set_variation_reference(c["id"], closest)
        patch_inflection_event(SM_API, c["id"], c["events"], inflection_date, status=status, confidence=confidence)

    else:
        print("   📡 predicting future inflection...")
        df_tsum = get_tsum_series(SM_API, c["id"])
        if df_tsum is None:
            print("   ⚠️ no tsum data — cannot predict date")
            continue
        inflection_date = estimate_t0_date(df_tsum, T0)
        patch_inflection_event(SM_API, c["id"], c["events"], inflection_date, status="predicted", confidence=confidence)


# ============================================================
# STEP 4 — head-diameter map
# ============================================================
# The variation map calibrated against the measured head diameters (scripts/head_diameter_map.py), moved here from
# the sentinel task. Runs for every calendar of this year, also confirmed ones: measurements keep coming in after the
# inflection.
print("\n🟣 STEP 4")

for _, c in df_current.iterrows():
    print("\nFIELD:", c["field_name"])
    plant = next((e.get("date") for e in parse_events(c.get("events")) if e.get("event_type") == "plant"), None)
    update_head_diameter_map(SM_API, REFERENCES.get(c["id"], c["project_id"]), c["field_id"], plant)


# ============================================================
# STEP 5 — harvest forecast
# ============================================================
# The harvest model per broccoli calendar and scenario (scripts/harvest_forecast.py), stored through the API as a
# model run. Once a day per calendar: a calendar that already has a DONE run for yesterday is skipped.
print("\n🟤 STEP 5")

forecast_calendars = [{"id": c["id"], "project_id": c["project_id"], "field_id": c["field_id"], "crop": c["crop"],
                       "events": parse_events(c.get("events"))} for _, c in df_cult.iterrows()]
try:
    forecast_counts = run_harvest_forecast(ForecastApi(SM_API), forecast_calendars)
    print(f"\n   forecast: {forecast_counts}")
except Exception as e:
    # The routes may not exist yet (API without the forecast), or the scenarios are unreadable: the maps are done.
    print(f"   ❌ harvest forecast step failed: {type(e).__name__}: {e}")


# ============================================================
# STEP 6 — forecast maps
# ============================================================
# Head weight, head diameter, harvest day and days to harvest per pixel (scripts/forecast_maps.py), from the forecast
# of the default scenario and the variation map. Once a day per calendar: a map that exists for the run date is kept.
print("\n⚫ STEP 6")

try:
    map_counts = run_forecast_maps(SM_API, ForecastApi(SM_API), forecast_calendars, REFERENCES)
    print(f"\n   maps: {map_counts}")
except Exception as e:
    print(f"   ❌ forecast maps step failed: {type(e).__name__}: {e}")

print(f"\n✅ DONE — {datetime.now(CEST).strftime('%Y-%m-%d %H:%M:%S') + ' CEST'}")
