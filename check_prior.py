import sys, os
import numpy as np
import pandas as pd
from pathlib import Path
from datetime import datetime, timezone, timedelta
from dotenv import load_dotenv
from scipy.optimize import curve_fit
import rasterio
from urllib.parse import urlparse
load_dotenv()

CEST = timezone(timedelta(hours=2))
project_root = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(project_root / "libs" / "scoutmaster_api"))
from scoutmaster.api import ScoutMasterAPI

api = ScoutMasterAPI(version='v3')
from scripts.aws_secrets import get_api_credentials
client_id, client_secret = get_api_credentials()
api.authenticate(client_id=client_id, client_secret=client_secret)

PROJECT_ID    = "2110f1eb-25fd-439c-aafb-de46e50824e5"
LAYER_TYPE_ID = "0685e79a-d5ca-43f8-a634-6068bdbacfab"

def logistic4(x, A, K, r, T0):
    return A + (K - A) / (1 + np.exp(-r * (x - T0)))

def mean_wdvi(path):
    try:
        ext = Path(urlparse(path).path).suffix.lower()
        if ext in [".tif", ".tiff"]:
            with rasterio.open(path) as src:
                data = src.read(1, masked=True)
                return float(data.mean()) if np.ma.count(data) > 0 else None
    except:
        return None

df_cult = api.cultivations(PROJECT_ID)

results = []
for _, c in df_cult.iterrows():
    events = c.get("events") or {}
    plant   = events.get("plant")   if isinstance(events, dict) else None
    harvest = events.get("harvest") if isinstance(events, dict) else None
    if not plant or not harvest:
        continue
    h = pd.to_datetime(harvest)
    if h.year >= datetime.now(CEST).year and h.month == 12 and h.day == 31:
        continue

    try:
        layers = api.layers(field_id=c["field_id"], layer_type_id=LAYER_TYPE_ID)
        if layers is None or layers.empty:
            continue
        df_ts = api.cultivations_tsum(c["id"])
        if df_ts is None or df_ts.empty:
            continue
        df_ts = df_ts.rename(columns={"value": "tsum"}) if "value" in df_ts.columns else df_ts
        df_ts["date"] = pd.to_datetime(df_ts["date"], utc=True).dt.tz_convert(None)

        rows = []
        for _, r in layers.iterrows():
            acq = pd.to_datetime(r["acquired_at"], utc=True).tz_convert(None)
            ts_row = df_ts[df_ts["date"] <= acq]
            if ts_row.empty: continue
            tsum = float(ts_row.iloc[-1]["tsum"])
            wdvi = mean_wdvi(r["path"])
            if wdvi is not None:
                rows.append({"tsum": tsum, "wdvi": wdvi})

        if len(rows) < 6:
            continue
        df_f = pd.DataFrame(rows).groupby("tsum", as_index=False).agg({"wdvi": "mean"}).sort_values("tsum")
        x, y = df_f["tsum"].to_numpy(float), df_f["wdvi"].to_numpy(float)

        popt, _ = curve_fit(logistic4, x, y,
                            p0=[np.percentile(y,10), np.percentile(y,90), 0.01, np.median(x)],
                            bounds=([-np.inf, 0.05, 1e-6, 10], [np.inf, 1.5, np.inf, np.inf]),
                            maxfev=100000)
        y_pred = logistic4(x, *popt)
        ss_res = np.sum((y - y_pred)**2)
        ss_tot = np.sum((y - np.mean(y))**2)
        r2 = 1 - ss_res/ss_tot if ss_tot > 0 else 0.0
        A, K, r_val, T0 = popt
        results.append({"field": c["field_name"], "n": len(df_f),
                         "r2": round(r2, 3), "K": round(K, 3),
                         "r": round(r_val, 4), "T0": round(T0, 1)})
    except:
        pass

df_r = pd.DataFrame(results).sort_values("r2", ascending=False)
print(f"\nR² distribution across {len(df_r)} complete-season fields:\n")
for thresh in [0.95, 0.90, 0.85, 0.80, 0.75, 0.70, 0.60]:
    n = (df_r["r2"] >= thresh).sum()
    print(f"  R² >= {thresh:.2f}: {n:3d} fields")
print(f"\nAll fields (sorted by R²):")
print(df_r[["field","n","r2","K","r","T0"]].to_string(index=False))
