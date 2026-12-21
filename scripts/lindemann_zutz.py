"""
Lindemann-Zutz broccoli head model: weather in, the harvest days and the head per day out.

Ported from soildata-analyse (notebooks/EYEBRO/lz_model/aws_baseline/lz_baseline.py, model version 2026-12-14).
Keep the parameters P in step with that copy and with ../lz_model.py there: a change goes into all of them,
with a new MODEL_VERSION.

*** A FIRST VERSION ***
The thesis parameters predict the first harvest on the fields of the grower it was checked on about 10 days
too early; the fitted clock is closer, but was fitted on that same grower. Testers only.

The model splits the plants of a field into groups that develop at different speeds (group 1 is the fastest).
Every day from planting it moves a development clock per group; when a group's clock is full, its head starts,
and from then on a growing share of the new dry matter goes to the head. A group is ready for harvest when its
head reaches the target weight.

Use predict(); scripts/harvest_model.py calls it with the settings of a scenario and the values of the variety.
"""

import datetime as dt
import math
from statistics import NormalDist

MODEL = "lindemann-zutz"
MODEL_VERSION = "2026-12-21"

# =================================================================================================
# Model parameters (Lindemann-Zutz thesis, chapter 4, table IV-1, unless marked)
# =================================================================================================
P = {
    "T1": -4.5,            # degC, clock rate starts rising here
    "VMAX": 0.055,         # 1/day, full clock speed
    "VMIN": 0.016,         # 1/day, lowest clock speed
    "LUE0": 5.4,           # g dry matter per MJ PAR at zero PAR
    "ALUE": 0.31,          # drop of LUE per MJ PAR
    "LUE_MIN": 0.3,        # lower limit of LUE (our choice)
    "K_EXT": 0.7,          # light extinction coefficient
    "LAI_MAX": 3.0,        # cap on leaf area index (our reading)
    "SLA0": 189.86,        # cm2/g specific leaf area at day 0
    "SLA_A": 6.0,          # SLA drop per MJ of 14-day mean PAR
    "SLA_B": 1.03,         # SLA drop per day after planting
    "SLA_MIN": 20.0,       # lower limit of SLA (our choice)
    "INIT_DM": 0.75,       # g dry matter per plant at planting
    "ALLO_A": math.exp(-2.409),  # stem = ALLO_A * leaf ** ALLO_B
    "ALLO_B": 1.213,
    "FA": 0.003,           # share to head = FA * exp(FB * degree-days) up to PI
    "FB": 0.014,
    "PI": 322.0,           # degree-days after initiation where the linear part starts
    "FC": 0.0027,          # then share = FC * degree-days + FD
    "FMAX": 0.84,          # maximum share to head
    "FW_PER_DM": 12.96,    # head fresh weight per g head dry matter (head with 10 cm stem)
}
P["FD"] = P["FA"] * math.exp(P["FB"] * P["PI"]) - P["FC"] * P["PI"]

# The clock of a scenario's setting "clock": the temperatures (degC) where the clock rate is full (t2 to t3)
# and where it has dropped to the lowest rate again (t4).
CLOCKS = {
    "thesis": {"t2": 11.5, "t3": 13.5, "t4": 25.5, "uses_variety": False},
    "fitted": {"t2": 10.75, "t3": 70.75, "t4": 99.0, "uses_variety": True},   # fitted on one grower, 2021-2026
}

PAR14_DAYS = 14
# head weight (g) -> diameter (cm): power law through 500 g = 16 cm (Lindemann-Zutz) and 300 g = 12.3 cm
DIAM_POWER = math.log(500 / 300) / math.log(16 / 12.3)

# What a scenario must say, with what the model accepts.
REQUIRED_SETTINGS = ("clock", "target_weight_g", "groups", "spread_pct", "first_harvest_pct", "last_harvest_pct")


def diameter_cm(fw_g):
    """Head diameter (cm) from fresh head weight (g)."""
    return 16.0 * (max(fw_g, 0.0) / 500.0) ** (1 / DIAM_POWER)


def group_z(groups):
    """
    The place of each group in a normal spread, fastest first: the middle of its equal share of plants.
    For 10 groups: 1.645, 1.036, ..., -1.645.
    """
    return [NormalDist().inv_cdf(1 - (k + 0.5) / groups) for k in range(groups)]


# =================================================================================================
# Model
# =================================================================================================
def _leaf(leaf, veg, steps):
    """Solve leaf + ALLO_A * leaf**ALLO_B = veg (leaf plus stem) with Newton steps."""
    a, b = P["ALLO_A"], P["ALLO_B"]
    for _ in range(steps):
        leaf = max(1e-4, leaf - (leaf + a * leaf ** b - veg) / (1 + a * b * leaf ** (b - 1)))
    return leaf


def _clock_rate(t, clock, speed):
    """Daily clock rate at mean temperature t for a clock from CLOCKS and a clock speed."""
    vmax, vmin = P["VMAX"] * speed, P["VMIN"] * speed
    if t <= P["T1"]:
        return vmin
    if t < clock["t2"]:
        return max(vmax * (t - P["T1"]) / (clock["t2"] - P["T1"]), vmin)
    if t <= clock["t3"]:
        return vmax
    if t < clock["t4"]:
        return max(vmax * (clock["t4"] - t) / (clock["t4"] - clock["t3"]), vmin)
    return vmin


def par14_series(par):
    """
    14-day mean PAR, using only days from planting: day 1 = PAR of day 1, day 2 = mean of
    days 1-2, ..., from day 14 on the mean of the last 14 days.
    """
    return [sum(par[max(0, i - PAR14_DAYS + 1): i + 1]) / (i + 1 - max(0, i - PAR14_DAYS + 1))
            for i in range(len(par))]


def run_model(tmin, tmax, par, par14, plants_per_m2, speed, clock, mult):
    """
    Run the model from the planting day.

    Args:
        tmin, tmax (list[float]): Daily min and max temperature, degC; index 0 = planting day.
        par, par14 (list[float]): Daily PAR and 14-day mean PAR, MJ/m2.
        plants_per_m2 (float): Plant density.
        speed (float): Clock speed (1 = the thesis).
        clock (dict): A clock from CLOCKS.
        mult (list[float]): Clock speed of each group relative to the field, fastest first.

    Returns:
        tuple[list[list[dict]], list]: Per day, per group: head_fw_g, lai, clock (0-1), degree_days,
        share_to_head (0-1) and plant_dm_g; and the day index at which each group's head started.
    """
    n = len(mult)
    leaf = [_leaf(P["INIT_DM"] * 0.7, P["INIT_DM"], 20)] * n
    veg, head = [P["INIT_DM"]] * n, [0.0] * n
    progress, tt = [0.0] * n, [0.0] * n
    done, init_day = [False] * n, [None] * n
    days = []
    for i in range(len(tmin)):
        t = (tmin[i] + tmax[i]) / 2
        rate = _clock_rate(t, clock, speed)
        sla = max(P["SLA_MIN"], P["SLA0"] - P["SLA_A"] * par14[i] - P["SLA_B"] * i)
        f_temp = max(0.0, min(1.0, t / 10, (35 - t) / 10))
        lue = max(P["LUE_MIN"], P["LUE0"] - P["ALUE"] * par[i])
        today = []
        for k in range(n):
            was = done[k]
            if not done[k]:
                progress[k] += rate * mult[k]
                if progress[k] >= 1:
                    done[k], init_day[k] = True, i
            if was:
                tt[k] += max(t, 0.0)
            lai = min(P["LAI_MAX"], leaf[k] * sla * plants_per_m2 / 1e4)
            growth = par[i] * (1 - math.exp(-P["K_EXT"] * lai)) * lue * f_temp / plants_per_m2
            share = 0.0
            if was:
                share = P["FA"] * math.exp(P["FB"] * tt[k]) if tt[k] < P["PI"] else min(P["FC"] * tt[k] + P["FD"], P["FMAX"])
            share = max(0.0, min(0.95, share))
            head[k] += share * growth
            veg[k] += (1 - share) * growth
            leaf[k] = _leaf(leaf[k], veg[k], 2)
            today.append({"head_fw_g": head[k] * P["FW_PER_DM"], "lai": lai, "clock": min(progress[k], 1.0),
                          "degree_days": tt[k], "share_to_head": share, "plant_dm_g": veg[k] + head[k]})
        days.append(today)
    return days, init_day


# =================================================================================================
# Input
# =================================================================================================
def _weather_days(weather):
    """{date: [tmin, tmax, radiation]} from a list of {date, temperature_min, temperature_max, shortwave_radiation_sum}."""
    if weather is None:
        return {}
    if not isinstance(weather, list):
        raise ValueError("weather must be a list of days")
    out = {}
    for d in weather:
        vals = [d.get(k) for k in ("temperature_min", "temperature_max", "shortwave_radiation_sum")]
        if any(v is None for v in vals):
            continue
        out[dt.date.fromisoformat(str(d["date"])[:10])] = [float(v) for v in vals]
    return out


def build_weather(weather_observed, weather_forecast, planting, run_date, warnings):
    """
    Join measured and forecast weather into one gap-free daily series from the planting date.
    Measured days are needed from planting up to and including run_date; forecast days count only after it.

    Returns:
        tuple: dates, values [tmin, tmax, radiation] per day, index of run_date.
    """
    obs = {d: v for d, v in _weather_days(weather_observed).items() if d >= planting}
    fc = _weather_days(weather_forecast)
    if run_date < planting:
        raise ValueError("run_date lies before the planting date")
    dates, vals = [], []
    day = planting
    while day <= run_date:
        if day not in obs:
            raise ValueError(f"weather_observed is missing {day.isoformat()} (every day from planting to run_date is needed)")
        dates.append(day)
        vals.append(obs[day])
        day += dt.timedelta(days=1)
    while day in fc:
        dates.append(day)
        vals.append(fc[day])
        day += dt.timedelta(days=1)
    if not fc:
        warnings.append("no forecast weather: dates after the run date cannot be predicted")
    elif any(d > dates[-1] for d in fc):
        warnings.append(f"the forecast weather has a gap after {dates[-1].isoformat()}; later days ignored")
    return dates, vals, (run_date - planting).days


def check_settings(settings):
    """The settings of a scenario, checked. Raises ValueError for anything the model cannot run with."""
    missing = [k for k in REQUIRED_SETTINGS if k not in (settings or {})]
    if missing:
        raise ValueError(f"scenario settings miss {', '.join(missing)}")
    if settings["clock"] not in CLOCKS:
        raise ValueError(f"settings.clock must be one of {sorted(CLOCKS)}")
    if int(settings["groups"]) < 2:
        raise ValueError("settings.groups must be 2 or more")
    for k in ("first_harvest_pct", "last_harvest_pct"):
        if not 0 < float(settings[k]) <= 100:
            raise ValueError(f"settings.{k} must be above 0 and at most 100")
    if float(settings["first_harvest_pct"]) > float(settings["last_harvest_pct"]):
        raise ValueError("settings.first_harvest_pct must not be above last_harvest_pct")
    if float(settings["target_weight_g"]) <= 0 or float(settings["spread_pct"]) < 0:
        raise ValueError("settings.target_weight_g must be positive and spread_pct not negative")
    return settings


# =================================================================================================
# Input -> result
# =================================================================================================
def predict(planting_date, run_date, weather_observed, weather_forecast, plants_per_m2, clock_speed, settings):
    """
    Run the model for one field.

    Args:
        planting_date (date): Day 1 of the model: the first sow or plant date of the calendar.
        run_date (date): The day the forecast is for, the last day with measured weather.
        weather_observed (list[dict]): Measured days, planting date up to and including run_date, no gaps:
            {"date", "temperature_min", "temperature_max" (degC), "shortwave_radiation_sum" (MJ/m2/day)}.
        weather_forecast (list[dict]): Forecast days after run_date, the same fields. May be empty.
        plants_per_m2 (float): Plant density.
        clock_speed (float): Clock speed of the variety; only used by a clock with uses_variety.
        settings (dict): The settings of the scenario (see REQUIRED_SETTINGS).

    Returns:
        dict: The result, as stored in model_run.result:
            model_version, forecast_until,
            inputs    planting_date, plants_per_m2, clock_speed (as used),
            harvest   first_date (first_harvest_pct of the plants at the target weight), last_date
                      (last_harvest_pct); null when it lies after the last weather day,
            days      run date to forecast_until: head_fw_g, head_diameter_cm, share_harvestable (%), lai
                      (means over the groups),
            groups    on the run date, fastest first: group, clock_speed, head_start, harvest_date,
                      clock_progress (%), lai, degree_days, share_to_head (%), plant_dm_g, head_fw_g,
                      head_diameter_cm,
            warnings.

    Raises:
        ValueError: Input the model cannot run with.
    """
    s = check_settings(settings)
    if plants_per_m2 is None or float(plants_per_m2) <= 0:
        raise ValueError("plants_per_m2 must be positive")
    clock = CLOCKS[s["clock"]]
    speed = float(clock_speed) if clock["uses_variety"] else 1.0
    if speed <= 0:
        raise ValueError("clock_speed must be positive")
    n = int(s["groups"])
    target = float(s["target_weight_g"])
    mult = [1 + float(s["spread_pct"]) / 100 * z for z in group_z(n)]

    warnings = []
    dates, vals, ti = build_weather(weather_observed, weather_forecast, planting_date, run_date, warnings)
    par = [0.5 * v[2] for v in vals]                      # PAR = half of global radiation
    days, init_day = run_model([v[0] for v in vals], [v[1] for v in vals], par, par14_series(par),
                               float(plants_per_m2), speed, clock, mult)

    def iso(i):
        return dates[i].isoformat() if i is not None else None

    def ready(day):
        return sum(g["head_fw_g"] >= target for g in day)

    def first_day(pct):
        """The first day on which at least pct % of the plants are at the target weight."""
        return next((i for i, day in enumerate(days) if ready(day) * 100 >= pct * n), None)

    harvest_idx = [next((i for i, day in enumerate(days) if day[k]["head_fw_g"] >= target), None) for k in range(n)]
    first, last = first_day(float(s["first_harvest_pct"])), first_day(float(s["last_harvest_pct"]))
    for name, idx in (("first", first), ("last", last)):
        if idx is None:
            warnings.append(f"the {name} harvest day lies after {dates[-1].isoformat()}, the last weather day")

    out_days = [{"date": dates[i].isoformat(),
                 "head_fw_g": round(sum(g["head_fw_g"] for g in days[i]) / n, 1),
                 "head_diameter_cm": round(sum(diameter_cm(g["head_fw_g"]) for g in days[i]) / n, 2),
                 "share_harvestable": round(100 * ready(days[i]) / n),
                 "lai": round(sum(g["lai"] for g in days[i]) / n, 2)}
                for i in range(ti, len(days))]
    groups = [{"group": k + 1, "clock_speed": round(mult[k] * speed, 2),
               "head_start": iso(init_day[k]), "harvest_date": iso(harvest_idx[k]),
               "clock_progress": round(g["clock"] * 100), "lai": round(g["lai"], 2),
               "degree_days": round(g["degree_days"]), "share_to_head": round(g["share_to_head"] * 100, 1),
               "plant_dm_g": round(g["plant_dm_g"], 1), "head_fw_g": round(g["head_fw_g"], 1),
               "head_diameter_cm": round(diameter_cm(g["head_fw_g"]), 2)}
              for k, g in enumerate(days[ti])]
    return {
        "model_version": MODEL_VERSION,
        "forecast_until": dates[-1].isoformat(),
        "inputs": {"planting_date": planting_date.isoformat(), "plants_per_m2": round(float(plants_per_m2), 3),
                   "clock_speed": speed},
        "harvest": {"first_date": iso(first), "last_date": iso(last)},
        "days": out_days,
        "groups": groups,
        "warnings": warnings,
    }
