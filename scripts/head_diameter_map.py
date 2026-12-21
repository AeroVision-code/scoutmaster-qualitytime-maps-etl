"""
Head-diameter map: the harvest variation map of a calendar (a WDVI layer) calibrated against the head diameters
measured in the field.

Moved here from the sentinel task (create_broccoli_map in scoutmaster-sentinel-maps-etl), where the API started it as
a layer job. It uses the same calibration and post-processing from scoutmaster_sentinel_tools, with the same
settings, so the maps come out the same. Two differences:

  - Only measurements inside the field and taken this season (from the plant date on) are used. The sentinel task
    took every measurement on the field, from any season, also points just outside the field.
  - A sample without a value on the variation map is left out instead of turning the whole fit into NaN.

The map is made again when the reference or a measurement is newer than this season's map, and the old map of this
season is then replaced.
"""

import os
import tempfile

import numpy as np
import requests
import pandas as pd
import geopandas as gpd
import rasterio
from shapely import wkt

from scoutmaster_sentinel_tools import (buffer_sample_points, samples_raster_match, apply_field_mapping,
                                        post_process_raster_image)


# The head-size map (layer type "broccoli head size", made by the sentinel task until now).
HEAD_SIZE_LAYER_TYPE_ID = "5d21b111-8abb-4e66-8d1e-cd46a3372553"
# Head diameters QT1_DM … QT10_DM, as the measurement form writes them.
HEAD_DIAMETER_PARAMETER_IDS = set(range(115, 125))
# The API started the sentinel job from more than two measurements.
MIN_SAMPLES = 3

# The sentinel task's settings (config/processing_configs/broccoli_processing.yaml and maps_post_processing.yaml).
SAMPLE_BUFFER_M = 1.5
NR_OUTLIER_ITERATIONS = 0
DILATION_ITERATIONS = 0
RESAMPLING_FACTOR = 1

VARIATION_BAND = "harvest_variation_index"
HEAD_SIZE_BAND = "broccoli_head_size"
NODATA = -9999.0


def _ts(value):
    """An API time as a UTC timestamp without time zone, or None."""
    if value is None or (isinstance(value, float) and np.isnan(value)):
        return None
    return pd.to_datetime(value, utc=True).tz_convert(None)


def get_variation_reference(SM_API, cultivation_id):
    """The calendar's reference {cultivation_id, layer_id, created_at, updated_at}, or None."""
    try:
        reference = SM_API.cultivations_variation_layer(cultivation_id)
    except Exception as e:
        print(f"   ⚠️ could not read the variation map reference: {e}")
        return None
    return reference if isinstance(reference, dict) and reference.get("layer_id") else None


def head_diameter_samples(SM_API, field_id, since=None):
    """
    The field's head-diameter measurements as points in EPSG:4326: one row per observation with the mean of its
    QT*_DM values ("broccoli_head_size") and when it was last changed. Observations from before `since` are left out.
    """
    observations = SM_API._get(f"fields/{field_id}/observations", params={"crs": 4326}) or []
    rows = []
    for o in observations:
        values = [m.get("value") for m in (o.get("measurements") or [])
                  if m.get("parameter_id") in HEAD_DIAMETER_PARAMETER_IDS and m.get("value") is not None]
        if not values or not o.get("geometry"):
            continue
        observed_at = _ts(o.get("observed_at"))
        if since is not None and observed_at is not None and observed_at < since:
            continue
        rows.append({
            "observation_id": o.get("id"),
            HEAD_SIZE_BAND: float(np.mean(values)),
            "changed_at": _ts(o.get("updated_at") or o.get("created_at")),
            "geometry": wkt.loads(o["geometry"]),
        })
    return gpd.GeoDataFrame(rows, geometry="geometry", crs=4326) if rows else gpd.GeoDataFrame()


def head_size_maps(SM_API, field_id):
    """The field's head-size maps (id, acquired_at, created_at)."""
    layers = SM_API.layers(field_id=field_id, layer_type_id=HEAD_SIZE_LAYER_TYPE_ID)
    if layers is None or layers.empty:
        return pd.DataFrame(columns=["id", "acquired_at", "created_at"])
    # Only this type, also if the filter is ever ignored.
    if "layer_type" in layers.columns:
        layers = layers[layers["layer_type"].apply(lambda t: isinstance(t, dict) and t.get("id") == HEAD_SIZE_LAYER_TYPE_ID)]
    layers = layers.copy()
    layers["acquired_at"] = layers["acquired_at"].apply(_ts)
    layers["created_at"] = layers["created_at"].apply(_ts)
    return layers


def delete_layer(SM_API, layer_id):
    r = requests.delete(f"{SM_API.host}layers/{int(layer_id)}", headers=SM_API._get_headers())
    r.raise_for_status()
    print(f"   🗑️ head diameter: replaced map (layer {int(layer_id)}) deleted")


def field_boundary(SM_API, field_id, crs):
    """The field polygon in the given CRS."""
    field = SM_API._get(f"fields/{field_id}")
    if isinstance(field, list):
        field = field[0]
    boundary = gpd.GeoSeries([wkt.loads(field["geometry"])], crs=4326)
    return boundary.to_crs(crs).iloc[0]


def make_head_size_map(variation_path, samples, boundary_4326):
    """
    Calibrate the variation map against the samples, as the sentinel task did.

    variation_path: path or URL of the variation map GeoTIFF; samples: GeoDataFrame from head_diameter_samples;
    boundary_4326: the field polygon in EPSG:4326 (shapely). Returns (map array, transform, crs, model output, number
    of samples used), or raises ValueError when too few samples remain.
    """
    with rasterio.open(variation_path) as src:
        image = src.read().astype(float)
        image_crs = src.crs
        transform = src.transform
        nodata = src.nodata
        height, width = src.height, src.width
    if image_crs is None:
        raise ValueError("the variation map has no CRS")
    image[image == NODATA] = np.nan
    if nodata is not None:
        image[image == nodata] = np.nan

    field = gpd.GeoDataFrame({"geometry": [boundary_4326]}, geometry="geometry", crs=4326).to_crs(image_crs)
    samples = samples.to_crs(image_crs)

    # Samples inside the field only.
    inside = gpd.sjoin(samples, field, how="inner", predicate="intersects").drop(columns="index_right")
    inside = inside[["geometry", HEAD_SIZE_BAND]]
    buffered = buffer_sample_points(inside, SAMPLE_BUFFER_M)
    matched = samples_raster_match(buffered, image, transform, VARIATION_BAND)
    matched = matched[matched[VARIATION_BAND].notna() & matched[HEAD_SIZE_BAND].notna()]
    if len(matched) < MIN_SAMPLES:
        raise ValueError(f"{len(matched)} measurement(s) inside the field with a value on the map, "
                         f"{MIN_SAMPLES} needed")

    head_map, model_output = apply_field_mapping(matched, image, VARIATION_BAND, HEAD_SIZE_BAND)
    head_map[head_map < 0] = 0  # a negative head size makes no sense

    original_height, original_width = head_map.shape[-2:]
    head_map, _, _, _ = post_process_raster_image(
        head_map, original_width, original_height, transform, image_crs,
        field.geometry.iloc[0],
        nr_outlier_iterations=NR_OUTLIER_ITERATIONS,
        time_resampling=RESAMPLING_FACTOR,
        smooth_edges=DILATION_ITERATIONS)

    # Written on the variation map's extent, as the sentinel task did.
    bounds = rasterio.transform.array_bounds(height, width, transform)
    if head_map.ndim == 2:
        head_map = head_map[np.newaxis, :, :]
    out_transform = rasterio.transform.from_bounds(*bounds, width=head_map.shape[2], height=head_map.shape[1])
    return head_map, out_transform, image_crs, model_output, len(matched)


def write_geotiff(path, head_map, transform, crs):
    data = np.where(np.isnan(head_map), NODATA, head_map)
    with rasterio.open(path, "w", driver="GTiff", height=data.shape[1], width=data.shape[2], count=data.shape[0],
                       dtype=data.dtype, crs=crs, transform=transform, nodata=NODATA) as dst:
        dst.write(data)
        dst.descriptions = (HEAD_SIZE_BAND,) * data.shape[0]


def update_head_diameter_map(SM_API, cultivation_id, field_id, plant_date):
    """
    Make or refresh the head-diameter map of one calendar. Never raises: a failure is logged and the run goes on.

    plant_date: start of the season (str/date) or None.
    """
    try:
        reference = get_variation_reference(SM_API, cultivation_id)
        if reference is None:
            print("   ⏩ head diameter: no variation map reference")
            return

        since = _ts(plant_date) if plant_date else None
        samples = head_diameter_samples(SM_API, field_id, since=since)
        if len(samples) < MIN_SAMPLES:
            print(f"   ⏩ head diameter: {len(samples)} measurement(s) this season, {MIN_SAMPLES} needed")
            return

        layer = SM_API._get(f"layers/{int(reference['layer_id'])}")
        if not layer or not layer.get("source_url"):
            print(f"   ❌ head diameter: variation map layer {reference['layer_id']} has no file")
            return
        map_date = str(layer.get("acquired_at"))[:10]

        # This season's maps; up to date when one is newer than the reference and every measurement.
        existing = head_size_maps(SM_API, field_id)
        if since is not None:
            existing = existing[existing["acquired_at"].isna() | (existing["acquired_at"] >= since)]
        newest_input = max([t for t in [_ts(reference.get("updated_at")), samples["changed_at"].max()]
                            if t is not None and not pd.isna(t)], default=None)
        if not existing.empty and newest_input is not None and existing["created_at"].max() >= newest_input:
            print("   ⏩ head diameter: map is up to date")
            return

        boundary = field_boundary(SM_API, field_id, 4326)
        head_map, transform, crs, (slope, intercept, r, p, std_err), n = make_head_size_map(
            layer["source_url"], samples, boundary)
        print(f"   📏 head diameter: {n} samples, slope {slope:.3f}, intercept {intercept:.3f}, r {r:.2f}, "
              f"map {np.nanmin(head_map):.1f}–{np.nanmax(head_map):.1f}")

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, f"{field_id}_{map_date}_{HEAD_SIZE_BAND}.tiff")
            write_geotiff(path, head_map, transform, crs)
            SM_API.layer_create(field_id=field_id, type_id=HEAD_SIZE_LAYER_TYPE_ID, acquired_at=map_date,
                                file_path=path)
        print(f"   ✅ head diameter: map for {map_date} uploaded")

        # Replace this season's earlier maps only once the new one is in.
        for layer_id in existing["id"]:
            try:
                delete_layer(SM_API, layer_id)
            except Exception as e:
                print(f"   ⚠️ head diameter: could not delete replaced map {layer_id}: {e}")

    except Exception as e:
        print(f"   ❌ head diameter map failed: {e}")
