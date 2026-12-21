import sys, os, json
from pathlib import Path
from dotenv import load_dotenv
import pandas as pd
load_dotenv()

project_root = Path(__file__).resolve().parent.parent
libs_path = project_root / "libs" / "scoutmaster_api"
sys.path.insert(0, str(libs_path))
from scoutmaster.api import ScoutMasterAPI

api = ScoutMasterAPI(version='v3')
from scripts.aws_secrets import get_api_credentials
client_id, client_secret = get_api_credentials()
api.authenticate(client_id=client_id, client_secret=client_secret)

PROJECT_ID = "2110f1eb-25fd-439c-aafb-de46e50824e5"
HARVEST_VARIATION_LAYER_TYPE_ID = "a4c30c51-0623-415e-b569-38d43d99d89a"
LAYER_TYPE_ID = "0685e79a-d5ca-43f8-a634-6068bdbacfab"

df_cult = api.cultivations(PROJECT_ID)

rows = []
for _, c in df_cult.iterrows():
    events = c.get("events", {})
    if isinstance(events, dict):
        plant_date = events.get("plant")
        harvest_date = events.get("harvest")
    else:
        plant_date = None
        harvest_date = None

    # Check for existing harvest variation layer
    try:
        layers = api.layers(field_id=c["field_id"], layer_type_id=HARVEST_VARIATION_LAYER_TYPE_ID)
        has_harvest_map = layers is not None and not layers.empty
    except:
        has_harvest_map = False

    # Count WDVI images
    try:
        wdvi_layers = api.layers(field_id=c["field_id"], layer_type_id=LAYER_TYPE_ID)
        n_images = len(wdvi_layers) if wdvi_layers is not None and not wdvi_layers.empty else 0
    except:
        n_images = 0

    rows.append({
        "field": c["field_name"],
        "plant_date": plant_date,
        "harvest_date": harvest_date,
        "has_harvest_map": has_harvest_map,
        "n_images": n_images,
        "season": c.get("season"),
    })

df = pd.DataFrame(rows)
df["plant_date"] = pd.to_datetime(df["plant_date"], errors="coerce")
df = df.sort_values("plant_date", ascending=False)

# Show fields planted after June 2026 (current season active)
recent = df[df["plant_date"] >= "2026-06-01"]
print(f"\n=== Fields planted June 2026 or later ({len(recent)}) ===")
print(recent[["field", "plant_date", "harvest_date", "has_harvest_map", "n_images"]].to_string(index=False))

print(f"\n=== All fields without harvest map ({len(df[~df['has_harvest_map']])}) ===")
no_map = df[~df["has_harvest_map"]]
print(no_map[["field", "plant_date", "n_images"]].to_string(index=False))
