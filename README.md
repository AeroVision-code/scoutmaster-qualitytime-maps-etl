# Quality-time maps ETL

Finds the **harvest variation map** of every crop in the projects with the Eyebro service (service 8). It makes the **head-diameter map** from that map.

- For each calendar, it fits a growth curve to the WDVI satellite images since planting.
- It finds the inflection point of that curve and points the calendar to the WDVI image of that day: that image is the variation map.
- Where heads have been measured, it calibrates that map to the measured head diameter.

The task runs on AWS as the Fargate task `qualitytime-task-definition`. It only talks to the ScoutMaster API; it never uses the database itself.

## Data flow

[![Data flow of main.py](docs/data-flow.drawio.svg)](docs/data-flow.drawio.svg)

`docs/data-flow.drawio.svg` is a draw.io file: open it in draw.io (desktop or app.diagrams.net) to change it. See [Changing the diagrams](#changing-the-diagrams).

## AWS architecture

[![AWS architecture of the quality-time task](docs/aws-architecture.svg)](docs/aws-architecture.svg)

1. A person starts the task; no schedule could be confirmed. ECS pulls the image `qualitytime` from ECR, which CodeBuild builds from `main`.
2. The task reads the API client `ScoutMaster_API_admin_client` from Secrets Manager through its task role, `eyebro-task-role`.
3. It reads its input from the API and sends every result back to it.
4. It reads the WDVI GeoTIFFs through the links the API gives for each layer.
5. The API keeps the reference and the calendar events in the database.
6. The API saves the head-diameter map in `scoutmaster-layers`.
7. and 8. The app shows both maps through the normal routes.

This view is not drawn by hand. It is the `qualitytime` view of the AWS architecture map in [scoutmaster-doc](https://github.com/AeroVision-code/scoutmaster-doc): `2-architecture/system-overview/aws-architecture.yml`. Its export is `aws-architecture-svg/qualitytime-only.svg`, and `docs/aws-architecture.svg` is a copy of it.

## How it works

`main.py` runs four steps, in one go, over the calendars of the projects with service 8. Steps 1, 3 and 4 only do the calendars of **this year**: with a harvest this year or later, so a crop that grows past New Year stays in. Step 2 takes the finished seasons of every year, because it learns the normal curve from them.

Which variation map each calendar has is read once per run, with one request per project (`GET /projects/{projectId}/variation-layers`, `scripts/variation_references.py`). An API without that route is asked per calendar.

### Start

1. It logs in with the API client from Secrets Manager.
2. It finds the projects whose `GET /projects/{projectId}/services` includes service 8 (`EYEBRO_SERVICE_ID`).
3. It reads all their calendars, page by page.

### Step 1: dataset

For each calendar it first decides the **state**, from what earlier runs left behind:

| State | Meaning | What happens |
|---|---|---|
| `new` | no variation map reference yet | collect images |
| `replanted` | planted again after the reference was set | collect images |
| `predicted` | the inflection point was only predicted | collect images, calculate again |
| `confirmed` | the inflection point is confirmed | skip |
| `done` | a reference without a predicted status | skip |

For the calendars it collects, it does two things for every WDVI image between planting and harvest:
- it takes the mean WDVI of the field;
- it takes the temperature sum (TSUM) of that day, from `GET /calendars/{calendarId}/tsum`.

### Step 2: crop priors

1. It takes the calendars with a complete season, that is a plant date and a real harvest date. A harvest date of 31 December this year or later is a placeholder.
2. Per calendar it fits a 4-parameter logistic curve of WDVI against TSUM. It keeps the seasons with at least 10 dates, an R² of at least 0.75 and a realistic growth rate.
3. Per crop, the kept seasons give the start values for step 3.

### Step 3: the curve per calendar

1. A calendar needs WDVI images of **more than 6 dates** (`MIN_DATES = 7`), after cleaning to one value per date and after cutting off the drop after harvest.
2. It fits the logistic curve, with the crop prior as start values where there is one. The inflection point is **T0**, in TSUM.
3. It scores the fit from 0 to 100:
   - 25%: the number of images (5 points per image, at most 100);
   - 50%: the R²;
   - 25%: the height of the signal (0.4 WDVI or more = 100).

   Below 25 it writes nothing.
4. **Inflection point reached** (the highest TSUM is at least T0):
   - The WDVI image closest to T0 becomes the variation map: `PUT /calendars/{calendarId}/variation-layer`. It is a reference to that WDVI layer, not a copy.
   - The `inflection_point` event of the calendar gets that date: `PATCH /calendars/{calendarId}`. The status is `confirmed` from a score of 70 (`CONFIRM_CONFIDENCE`), otherwise `predicted`.
5. **Not reached yet:** it predicts the date the TSUM reaches T0 and stores it as a `predicted` inflection point event.

A `predicted` calendar is calculated again in the next run, with the new images. A `confirmed` one is left alone, unless it is planted again.

### Step 4: the head-diameter map

`scripts/head_diameter_map.py`, for every calendar of this year, also the confirmed ones, because measurements keep coming in after the inflection point. It makes a map when all of these hold:
- the calendar has a variation map reference;
- there are at least 3 head-diameter measurements this season (parameters 115–124, the mean per observation);
- the reference or a measurement is newer than the head-diameter map of this season.

Then it calibrates the variation map to the measured diameters with a linear fit, using the same settings as the sentinel task (`scoutmaster_sentinel_tools`).
- It uploads the result as a head-size map (`POST /fields/{fieldId}/layers`, layer type `5d21b111-8abb-4e66-8d1e-cd46a3372553`), dated on the WDVI image.
- It then deletes the older head-size maps of this season (`DELETE /layers/{layerId}`).

## Harvest model (Eyebro, in progress)

Step 5 of `main.py` runs the Lindemann-Zutz broccoli model and stores each run through the API; step 6 turns the forecast into four maps. It needs the API with `model_scenario`, `model_run` and their routes (branch `feature/harvest-forecast-api`); without them the step logs one error and the maps of steps 1 to 4 are not affected.

### Step 5: the forecast

`scripts/harvest_forecast.py`, once per run of the task:

1. **Which calendars:** the broccoli calendars (crop code `2040206`) of the projects with service 8 that are sown or planted on or before the run date and not harvested by then. A harvest on 31 December is a placeholder and doesn't count.
2. **Which scenarios:** the active ones from `GET model-scenarios`, now `original` and `verdonk`.
3. **The run date** is yesterday, Dutch time: the last day with measured weather.
4. **Once a day:** a calendar and scenario that already have a `DONE` run for the run date (`GET model-runs`) are skipped. The task runs every hour, so the first run after the weather is complete makes the forecast, and later runs that day do nothing for that calendar.
5. **Weather:** `GET calendars/{id}/weather` from the first sow or plant day to 20 days after the run date. Every day up to the run date needs a measured minimum and maximum temperature and radiation; the days after it are the forecast.
   - **Not complete before 14:00 UTC:** the calendar is skipped without a row, and tried again an hour later.
   - **Not complete from 14:00 UTC:** the runs are `FAILED` with `WEATHER_INCOMPLETE`. Later runs that day still try again.
6. **Per scenario:** `POST calendars/{id}/harvest-forecast` with `PENDING`, the model, then `DONE` with the result, or `FAILED` with `MODEL_ERROR` and the technical text.

A failing model, weather call or `POST` never stops the other calendars. A run that stays `PENDING` means the task stopped during it; the next hour runs it again. The log ends with the counts: `done`, `failed`, `skipped_done`, `waiting` and `errors`.

### Step 6: the forecast maps

`scripts/forecast_maps.py` makes four maps per calendar and run date, from the forecast of the **default** scenario (now `verdonk`) and the calendar's harvest variation map (its WDVI reference):

| Map | Unit | From |
|---|---|---|
| Head weight | g | The head weights of the groups on the run date |
| Head diameter | cm | The pixel's weight, with the model's curve (500 g = 16 cm, 300 g = 12.3 cm) |
| Harvest day | day of the year | The days on which the groups reach the target weight |
| Days to harvest | days | Harvest day minus the run date |

- **Pixels in order:** the variation map ranks the pixels of the field from greenest to least green. The greenest gets the place of group 1, the least green that of the last group, the others lie evenly in between. Only the order counts, not how big the differences are.
- **Between two groups:** a pixel at place 3.7 gets 0.3 × group 3 + 0.7 × group 4. The harvest day is rounded to a whole day, and is empty when one of the two groups reaches the target weight after the last forecast day.
- **When:** only after step 5 has a `DONE` forecast for the run date (`GET calendars/{id}/harvest-forecast`), and only for a calendar with a variation map. Head weight and diameter start once a head has started; harvest day and days to harvest once the first harvest date is known.
- **Once a day:** each map is its own layer with the run date as its date. A map that exists for the run date is not made again; the maps of earlier days stay.
- A map without any value is not uploaded: the statistics job fails on it.

### The model

- **`scripts/harvest_model.py`** is the fixed input and output of a harvest model.
  - **In:** the planting date, the run date, the measured and forecast weather, the variety, and the settings of a scenario.
  - **Out:** the result that goes into `model_run.result`: `model_version`, `forecast_until`, `inputs`, `harvest` (first and last harvest day), `days`, `groups` and `warnings`.
- **`scripts/lindemann_zutz.py`** is the model, ported from `lz_baseline.py` in soildata-analyse.
  - The first and last harvest day are the first days on which `first_harvest_pct` and `last_harvest_pct` of the plants reach `target_weight_g`.
  - It returns the field per day from the run date, and the groups on the run date.
- **`scripts/harvest_model.json`** holds the plants per m² and the clock speed per variety, found by variety code or name. A variety that isn't in it gets `default`, and the result says so in a warning.

The settings of a scenario come from `model_scenario.settings`:

```json
{ "clock": "thesis", "target_weight_g": 500, "groups": 10, "spread_pct": 11.69, "first_harvest_pct": 20, "last_harvest_pct": 90 }
```

`clock` is `thesis` (scenario `original`) or `fitted` (scenario `verdonk`, which uses the clock speed of the variety).

Tests, with the example run of a 2026 Ironman planting, and steps 5 and 6 with fake routes and a small GeoTIFF:

```powershell
python -m unittest discover tests
```

## Ids

| What | Id | In |
|---|---|---|
| Eyebro service | `8` | `main.py`, `EYEBRO_SERVICE_ID` |
| WDVI layer type | `0685e79a-d5ca-43f8-a634-6068bdbacfab` | `main.py`, `LAYER_TYPE_ID` |
| Old copied variation map | `a4c30c51-0623-415e-b569-38d43d99d89a` | `main.py`, `HARVEST_VARIATION_LAYER_TYPE_ID`: only read, for calendars without a reference |
| Head-size map | `5d21b111-8abb-4e66-8d1e-cd46a3372553` | `scripts/head_diameter_map.py` |
| Head diameter parameters | `115`–`124` | `scripts/head_diameter_map.py` |
| Forecast maps: head weight, head diameter, harvest day, days to harvest | `42fbdf50-b6e1-4bcc-b753-47c7e490f164`, `297f3982-fd0e-4c74-849c-368e2afb4b65`, `2755bad9-81cd-43b1-a4cd-3f49d1a4c204`, `3f352f59-b021-486b-b445-d753775a2f01` | `scripts/forecast_maps.py`, `LAYER_TYPES` |
| Broccoli crop code | `2040206` | `scripts/harvest_forecast.py`, `BROCCOLI_CROP_CODE` |

## Build and deploy

- **Build:** CodeBuild runs `buildspec.yml` and builds the `Dockerfile`: Python 3.11, `requirements.txt` and the `scoutmaster_sentinel_tools` wheel from `wheels/`.
- **Image:** it pushes the image to ECR as `qualitytime:<timestamp>` and registers a new revision of `qualitytime-task-definition` with that image.
- **The task definition** needs:
  - task role `eyebro-task-role`, which may read `ScoutMaster_API_admin_client`;
  - execution role `ecsTaskExecutionRole`;
  - no environment variables: the API login comes from Secrets Manager.
- **Logs:** CloudWatch, `/ecs/qualitytime-task-definition`.

## Running it locally

```powershell
pip install -r requirements.txt wheels/scoutmaster_sentinel_tools-0.6.11-py3-none-any.whl
```

```powershell
python main.py
```

It needs AWS access that may read `ScoutMaster_API_admin_client` in `eu-central-1`. `SM_API_CLIENT_SECRET_ID` picks another secret. It writes to the production API, so run it only when you mean to.

## Other scripts

- `backfill_variation_reference.py`: one-off. It points the calendars that only had a copied variation map to the WDVI layer of the same date. It does a dry run by default; `--apply` writes and `--project <id>` picks the project. It ran on 2026-12-21.
- `main_dev_temp.py`, `check_active.py` and `delete_harvest_maps.py` still read the old copied maps and the fixed quality-time project.

## Changing the diagrams

- **Data flow:** open `docs/data-flow.drawio.svg` in draw.io, change it and save; it stays one file.
  - Keep the appearance light when exporting. An automatic theme turns the boxes dark in dark mode, and some text then disappears.
  - draw.io adds a PNG copy of each label when it exports to SVG, which makes the file about 1 MB.
  - Browsers and GitHub don't need those copies. You can remove them by deleting the `<image …/>` that follows each `</foreignObject>`.
- **AWS architecture:**
  1. change the map in scoutmaster-doc;
  2. run `node scripts/render-aws-architecture.mjs` there;
  3. copy `2-architecture/system-overview/aws-architecture-svg/qualitytime-only.svg` to `docs/aws-architecture.svg`.
