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

`main.py` runs four steps, in one go, over every calendar of the projects with service 8.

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

`scripts/head_diameter_map.py`, for every calendar, also the confirmed ones, because measurements keep coming in after the inflection point. It makes a map when all of these hold:
- the calendar has a variation map reference;
- there are at least 3 head-diameter measurements this season (parameters 115–124, the mean per observation);
- the reference or a measurement is newer than the head-diameter map of this season.

Then it calibrates the variation map to the measured diameters with a linear fit, using the same settings as the sentinel task (`scoutmaster_sentinel_tools`).
- It uploads the result as a head-size map (`POST /fields/{fieldId}/layers`, layer type `5d21b111-8abb-4e66-8d1e-cd46a3372553`), dated on the WDVI image.
- It then deletes the older head-size maps of this season (`DELETE /layers/{layerId}`).

## Ids

| What | Id | In |
|---|---|---|
| Eyebro service | `8` | `main.py`, `EYEBRO_SERVICE_ID` |
| WDVI layer type | `0685e79a-d5ca-43f8-a634-6068bdbacfab` | `main.py`, `LAYER_TYPE_ID` |
| Old copied variation map | `a4c30c51-0623-415e-b569-38d43d99d89a` | `main.py`, `HARVEST_VARIATION_LAYER_TYPE_ID`: only read, for calendars without a reference |
| Head-size map | `5d21b111-8abb-4e66-8d1e-cd46a3372553` | `scripts/head_diameter_map.py` |
| Head diameter parameters | `115`–`124` | `scripts/head_diameter_map.py` |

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
