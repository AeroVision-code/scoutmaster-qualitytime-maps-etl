"""
One-off: give the crops that only have a copied harvest variation map a reference to the WDVI layer of the same date.

The quality-time task used to upload a copy of the WDVI image (layer type a4c30c51-…). It now stores a reference
instead (PUT /calendars/{calendarId}/variation-layer). For calendars made before that, this script finds the copy of
the calendar's season and the WDVI layer of the field taken on the same day, and points the calendar to it. The
copies themselves stay.

Run by a person, with the task's own API login (Secrets Manager, see scripts/aws_secrets.py):

    python backfill_variation_reference.py            # dry run: only prints what it would do
    python backfill_variation_reference.py --apply    # sets the references

Options: --project <id> (default: the quality-time project). Output has ids and counts only.
"""
import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

libs_path = Path(__file__).resolve().parent / "libs" / "scoutmaster_api"
if str(libs_path) not in sys.path:
    sys.path.insert(0, str(libs_path))

WDVI_LAYER_TYPE_ID = "0685e79a-d5ca-43f8-a634-6068bdbacfab"
COPY_LAYER_TYPE_ID = "a4c30c51-0623-415e-b569-38d43d99d89a"
QUALITYTIME_PROJECT_ID = "2110f1eb-25fd-439c-aafb-de46e50824e5"


def parse_events(raw):
    if not raw:
        return []
    if isinstance(raw, str):
        raw = json.loads(raw) if raw.strip() else []
    if isinstance(raw, dict):
        return [v if isinstance(v, dict) else {"event_type": k, "date": v} for k, v in raw.items()]
    return [json.loads(e) if isinstance(e, str) else e for e in raw if e]


def ts(value):
    return None if value is None or pd.isna(value) else pd.to_datetime(value, utc=True).tz_convert(None)


def season(calendar):
    """(plant, harvest) as naive UTC timestamps; None where unknown. 31 December this year or later is a placeholder."""
    events = {e.get("event_type"): e.get("date") for e in parse_events(calendar.get("events"))}
    plant, harvest = ts(events.get("plant")), ts(events.get("harvest"))
    if harvest is not None and harvest.month == 12 and harvest.day == 31 \
            and harvest.year >= datetime.now(timezone.utc).year:
        harvest = None
    return plant, harvest


def layers_of(api, field_id, layer_type_id):
    df = api.layers(field_id=field_id, layer_type_id=layer_type_id)
    if df is None or df.empty:
        return pd.DataFrame(columns=["id", "acquired_at"])
    if "layer_type" in df.columns:  # also when the filter is ever ignored
        df = df[df["layer_type"].apply(lambda t: isinstance(t, dict) and t.get("id") == layer_type_id)]
    df = df.copy()
    df["acquired_at"] = df["acquired_at"].apply(ts)
    return df.dropna(subset=["acquired_at"])


def plan_for(api, calendar):
    """(status, copy layer id, WDVI layer id) for one calendar. Status: has_reference, no_copy, no_wdvi, set."""
    reference = api.cultivations_variation_layer(calendar["id"])
    if isinstance(reference, dict) and reference.get("layer_id"):
        return "has_reference", None, int(reference["layer_id"])

    plant, harvest = season(calendar)
    copies = layers_of(api, calendar["field_id"], COPY_LAYER_TYPE_ID)
    if plant is not None:
        copies = copies[copies["acquired_at"] >= plant]
    if harvest is not None:
        copies = copies[copies["acquired_at"] <= harvest]
    if copies.empty:
        return "no_copy", None, None
    copy = copies.sort_values("acquired_at").iloc[-1]

    wdvi = layers_of(api, calendar["field_id"], WDVI_LAYER_TYPE_ID)
    same_day = wdvi[wdvi["acquired_at"].dt.normalize() == copy["acquired_at"].normalize()]
    if same_day.empty:
        return "no_wdvi", int(copy["id"]), None
    # Several images on one day: the one closest in time to the copy.
    best = same_day.iloc[(same_day["acquired_at"] - copy["acquired_at"]).abs().argsort().iloc[0]]
    return "set", int(copy["id"]), int(best["id"])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--apply", action="store_true", help="set the references (default: dry run)")
    parser.add_argument("--project", default=QUALITYTIME_PROJECT_ID)
    args = parser.parse_args(argv)

    from dotenv import load_dotenv
    from scoutmaster.api import ScoutMasterAPI
    from scripts.aws_secrets import get_api_credentials

    load_dotenv()
    api = ScoutMasterAPI(version="v3")
    client_id, client_secret = get_api_credentials()
    api.authenticate(client_id=client_id, client_secret=client_secret)

    calendars = api.cultivations(args.project)
    calendars["field_id"] = calendars["field"].apply(lambda f: f.get("id") if isinstance(f, dict) else f)
    print(f"{'APPLY' if args.apply else 'DRY RUN'} — project {args.project}, {len(calendars)} calendars")

    counts = {}
    for _, c in calendars.iterrows():
        try:
            status, copy_id, layer_id = plan_for(api, c)
        except Exception as e:
            status, copy_id, layer_id = "error", None, None
            print(f"calendar {c['id']}: ❌ {e}")
        if status == "set":
            if args.apply:
                try:
                    api.cultivations_set_variation_layer(c["id"], layer_id)
                    print(f"calendar {c['id']}: 🔗 reference set to WDVI layer {layer_id} (copy {copy_id})")
                except Exception as e:
                    status = "error"
                    print(f"calendar {c['id']}: ❌ setting the reference failed: {e}")
            else:
                print(f"calendar {c['id']}: would set WDVI layer {layer_id} (copy {copy_id})")
        elif status == "no_wdvi":
            print(f"calendar {c['id']}: ⚠️ copy {copy_id} has no WDVI layer of the same day")
        counts[status] = counts.get(status, 0) + 1

    print("\nSummary:", ", ".join(f"{k}: {v}" for k, v in sorted(counts.items())))
    if not args.apply and counts.get("set"):
        print("Nothing was changed. Run again with --apply to set these references.")


if __name__ == "__main__":
    main()
