import os
import sys
import requests
from pathlib import Path
from dotenv import load_dotenv

libs_path = Path(__file__).resolve().parent / "libs" / "scoutmaster_api"
if str(libs_path) not in sys.path:
    sys.path.insert(0, str(libs_path))
from scoutmaster.api import ScoutMasterAPI

load_dotenv()
SM_API = ScoutMasterAPI(version="v3")
from scripts.aws_secrets import get_api_credentials
client_id, client_secret = get_api_credentials()
SM_API.authenticate(client_id=client_id, client_secret=client_secret)

HARVEST_VARIATION_LAYER_TYPE_ID = "a4c30c51-0623-415e-b569-38d43d99d89a"
PROJECT_ID = "2110f1eb-25fd-439c-aafb-de46e50824e5"
EVENT_TYPE_IDS = {"plant": 1, "harvest": 2, "inflection_point": 4}

df_cult = SM_API.cultivations(PROJECT_ID)
df_cult["field_id"]   = df_cult["field"].apply(lambda f: f.get("id")   if isinstance(f, dict) else f)
df_cult["field_name"] = df_cult["field"].apply(lambda f: f.get("name") if isinstance(f, dict) else f)

headers = SM_API._get_headers()

seen_fields    = set()
deleted_layers = 0
failed_layers  = 0
removed_events = 0
failed_events  = 0


def parse_events(raw):
    """Handles both list and dict event formats (same logic as main.py)."""
    if not raw:
        return []
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict):
        result = []
        for k, v in raw.items():
            if isinstance(v, str):
                result.append({"event_type": k, "date": v})
            elif isinstance(v, dict):
                result.append({"event_type": k, **v})
        return result
    return []


for _, c in df_cult.iterrows():
    fid   = c["field_id"]
    cid   = c["id"]
    fname = c["field_name"]

    # ---- 1. Delete harvest variation layers (once per field) ----
    if fid not in seen_fields:
        seen_fields.add(fid)
        layers = SM_API.layers(field_id=fid, layer_type_id=HARVEST_VARIATION_LAYER_TYPE_ID)
        if layers is not None and not layers.empty:
            for _, lyr in layers.iterrows():
                lid = lyr["id"]
                try:
                    resp = requests.delete(f"{SM_API.host}layers/{lid}", headers=headers)
                    if resp.status_code == 204:
                        print(f"[layer]  deleted  {lid}  ({fname})")
                        deleted_layers += 1
                    else:
                        print(f"[layer]  FAILED   {lid}: {resp.status_code} {resp.text[:200]}")
                        failed_layers += 1
                except Exception as e:
                    print(f"[layer]  FAILED   {lid}: {e}")
                    failed_layers += 1

    # ---- 2. Remove inflection_point event from cultivation calendar ----
    events = parse_events(c.get("events"))
    has_inflection = any(e.get("event_type") == "inflection_point" for e in events)
    if not has_inflection:
        continue

    # Rebuild events list without inflection_point
    api_events = []
    for e in events:
        et = e.get("event_type")
        if et == "inflection_point":
            continue
        eid = e.get("event_type_id") or EVENT_TYPE_IDS.get(et)
        if eid is None:
            print(f"[event]  WARNING  unknown event_type '{et}' in {fname} — skipped")
            continue
        api_events.append({"event_type_id": eid, "date": e["date"]})

    try:
        SM_API._patch(f"calendars/{cid}", {"events": api_events})
        print(f"[event]  removed  inflection_point  ({fname})")
        removed_events += 1
    except Exception as e:
        print(f"[event]  FAILED   inflection_point  ({fname}): {e}")
        failed_events += 1


print(f"\ndone")
print(f"  layers — deleted {deleted_layers}, failed {failed_layers}")
print(f"  events — removed {removed_events}, failed {failed_events}")
