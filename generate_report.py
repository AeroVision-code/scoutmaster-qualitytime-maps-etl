import sys, os
import numpy as np
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from scipy.optimize import curve_fit
from pathlib import Path
from urllib.parse import urlparse
import rasterio
import geopandas as gpd
from dotenv import load_dotenv
from fpdf import FPDF
from fpdf.enums import XPos, YPos
import shutil

load_dotenv()

try:
    project_root = Path(__file__).resolve().parent.parent
except NameError:
    project_root = Path().resolve().parent.parent

sys.path.insert(0, str(project_root / "libs" / "scoutmaster_api"))
from scoutmaster.api import ScoutMasterAPI

SM_API = ScoutMasterAPI(version="v3")
from scripts.aws_secrets import get_api_credentials
client_id, client_secret = get_api_credentials()
SM_API.authenticate(client_id=client_id, client_secret=client_secret)

PROJECT_ID    = "2110f1eb-25fd-439c-aafb-de46e50824e5"
BIOMASSA_TYPE = "0685e79a-d5ca-43f8-a634-6068bdbacfab"

EXAMPLE_FIELDS = [
    "02 A - 1e Tuinstraat Normaal",
    "03 A - 1e Knipping Normaal",
    "11 - Wagenpad back right Viersen noord",
]

TMP = Path("./tmp_report")
TMP.mkdir(exist_ok=True)

BLUE  = (26, 110, 181)
GRAY  = (100, 100, 100)
BLACK = (30, 30, 30)
WHITE = (255, 255, 255)
THDR  = (26, 110, 181)
TROW1 = (240, 246, 255)
TROW2 = (255, 255, 255)

def logistic4(x, A, K, r, T0):
    return A + (K - A) / (1 + np.exp(-r * (x - T0)))

def mean_wdvi(path):
    try:
        ext = Path(urlparse(path).path).suffix.lower().replace(".", "")
        if ext in ["tif", "tiff"]:
            with rasterio.open(path) as src:
                data = src.read(1, masked=True)
                return float(data.mean()) if np.ma.count(data) > 0 else None
        if ext == "geojson":
            gdf = gpd.read_file(path)
            return float(pd.to_numeric(gdf["DN"], errors="coerce").mean()) if "DN" in gdf.columns else None
    except:
        return None

def get_field_data(cult):
    df_layers = SM_API.layers(field_id=cult["field_id"], layer_type_id=BIOMASSA_TYPE)
    if df_layers is None or df_layers.empty: return None
    df_layers["acquired_at"] = pd.to_datetime(df_layers["acquired_at"], utc=True).dt.tz_convert(None)
    df_tsum = SM_API.cultivations_tsum(cult["id"])
    if df_tsum is None or df_tsum.empty: return None
    if "value" in df_tsum.columns: df_tsum = df_tsum.rename(columns={"value": "tsum"})
    if "date" not in df_tsum.columns: return None
    df_tsum["date"] = pd.to_datetime(df_tsum["date"], utc=True).dt.tz_convert(None)
    df_tsum = df_tsum.sort_values("date")
    rows = []
    for _, r in df_layers.iterrows():
        wdvi = mean_wdvi(r["path"])
        ts = df_tsum[df_tsum["date"] <= r["acquired_at"]]
        tsum = float(ts.iloc[-1]["tsum"]) if not ts.empty else None
        if wdvi and tsum:
            rows.append({"tsum": tsum, "wdvi": wdvi})
    return pd.DataFrame(rows).sort_values("tsum") if len(rows) >= 6 else None

def fit_and_plot(name, df, path):
    x = df["tsum"].to_numpy(float)
    y = df["wdvi"].to_numpy(float)
    popt = None
    try:
        p0 = [np.percentile(y, 10), np.percentile(y, 90), 0.01, np.median(x)]
        popt, _ = curve_fit(logistic4, x, y, p0=p0,
                            bounds=([-np.inf,-np.inf,1e-6,10],[np.inf,np.inf,np.inf,np.inf]),
                            maxfev=100000)
        A, K, r, T0 = popt
        sse = np.sum((y - logistic4(x, *popt))**2)
    except:
        pass

    fig, ax = plt.subplots(figsize=(6.5, 2.6))
    ax.scatter(x, y, color="#1a6eb5", s=18, zorder=5, alpha=0.8, label="WDVI observations")
    if popt is not None:
        xp = np.linspace(0, max(x.max(), T0) * 1.25, 400)
        ax.fill_between(xp, logistic4(xp, *popt), alpha=0.07, color="#1a6eb5")
        ax.plot(xp, logistic4(xp, *popt), color="#1a6eb5", linewidth=2, label="Fitted curve")
        ax.axvline(T0, color="#d9534f", linestyle="--", linewidth=1.3, label=f"T0 = {T0:.0f}")
        ax.axvline(x.max(), color="#888", linestyle=":", linewidth=1.1, label=f"Max TSUM = {x.max():.0f}")
        ax.scatter([T0], [logistic4(T0, *popt)], color="#d9534f", s=40, zorder=6)
        status = "Inflection reached" if x.max() >= T0 else "Not yet reached"
        ax.set_title(f"{status}  |  T0 = {T0:.0f}  |  SSE = {sse:.4f}", fontsize=8.5, color="#555", pad=5)
    ax.set_xlabel("TSUM (deg.C days from planting)", fontsize=8)
    ax.set_ylabel("WDVI", fontsize=8)
    ax.tick_params(labelsize=7.5)
    ax.spines[["top", "right"]].set_visible(False)
    ax.legend(fontsize=7, loc="lower right", framealpha=0.6)
    plt.tight_layout()
    plt.savefig(path, dpi=160, bbox_inches="tight", facecolor="white")
    plt.close(fig)

# fetch data
print("Fetching field data...")
df_cult = SM_API.cultivations(PROJECT_ID)
field_data = {}
for name in EXAMPLE_FIELDS:
    match = df_cult[df_cult["field_name"] == name]
    if match.empty:
        print(f"  Not found: {name}")
        continue
    df = get_field_data(match.iloc[0])
    if df is not None:
        field_data[name] = df
        print(f"  OK {name}")

plot_paths = {}
for name, df in field_data.items():
    p = TMP / f"{name.replace(' ','_').replace('/','_')}.png"
    fit_and_plot(name, df, str(p))
    plot_paths[name] = str(p)

# PDF helpers
class PDF(FPDF):
    def header(self): pass
    def footer(self): pass

pdf = PDF(orientation="P", unit="mm", format="A4")
pdf.set_auto_page_break(False)
pdf.set_margins(0, 0, 0)

W, H = 210, 297
L, R = 20, 20
CW = W - L - R

def title_block(pdf, title, subtitle):
    pdf.set_xy(L, 18)
    pdf.set_font("Helvetica", "B", 20)
    pdf.set_text_color(*BLUE)
    pdf.cell(CW, 10, title, align="C")
    pdf.set_xy(L, 29)
    pdf.set_font("Helvetica", "", 9)
    pdf.set_text_color(*BLUE)
    pdf.cell(CW, 5, subtitle, align="C")
    pdf.set_draw_color(200, 200, 200)
    pdf.set_line_width(0.3)
    pdf.line(L, 36, W - R, 36)

def section(pdf, number, title, y):
    pdf.set_xy(L, y)
    pdf.set_font("Helvetica", "B", 12)
    pdf.set_text_color(*BLUE)
    pdf.cell(CW, 7, f"{number}.  {title}")
    return y + 8

def sub(pdf, title, y):
    pdf.set_xy(L, y)
    pdf.set_font("Helvetica", "B", 9)
    pdf.set_text_color(*BLUE)
    pdf.cell(CW, 5, title)
    return y + 6

def body(pdf, text, y, w=None):
    pdf.set_xy(L, y)
    pdf.set_font("Helvetica", "", 9)
    pdf.set_text_color(*BLACK)
    pdf.multi_cell(w or CW, 5.0, text, align="J")
    return pdf.get_y() + 2

def rule(pdf, y):
    pdf.set_draw_color(210, 210, 210)
    pdf.set_line_width(0.25)
    pdf.line(L, y, W - R, y)
    return y + 4

def footer(pdf, page):
    pdf.set_draw_color(200, 200, 200)
    pdf.set_line_width(0.25)
    pdf.line(L, H - 12, W - R, H - 12)
    pdf.set_xy(L, H - 10)
    pdf.set_font("Helvetica", "", 7.5)
    pdf.set_text_color(*GRAY)
    pdf.cell(CW / 2, 5, "QualityTime  |  Harvest Variation Methodology  |  Soil Data B.V.")
    pdf.set_xy(L + CW / 2, H - 10)
    pdf.cell(CW / 2, 5, f"Page {page} of 2", align="R")

# ======================================================
# PAGE 1
# ======================================================
pdf.add_page()

title_block(pdf, "QualityTime -- Harvest Variation Map",
            "Methodology Overview  |  Automated Inflection Point Detection from Satellite Imagery")

y = 42

# 1. Project Overview
y = section(pdf, 1, "Project Overview", y)
y = body(pdf,
    "The QualityTime project aims to assess the technical and economic viability of a service that enables "
    "vegetable growers to obtain timely and accurate predictions of the optimal harvest date. Based on "
    "satellite Earth Observation data and a yield prognosis model, QualityTime delivers relevant information "
    "up to a month before harvest, enabling growers to better plan labour, logistics, storage and sales. "
    "This represents a step change from current methods, which often provide data too late for effective "
    "operational decisions.", y)
y = body(pdf,
    "Broccoli is a labour-intensive crop with significant variability in maturity even within uniform fields. "
    "The project focuses on Dutch broccoli growers (~3,500 ha nationwide), with an initial target group of "
    "10 growers covering ~1,500 ha. The project also assesses viability for scaling to other crops "
    "(cauliflower) and regions (Belgium, Mexico, Canada).", y)

y = rule(pdf, y)

# 2. Key Concepts
y = section(pdf, 2, "Key Concepts", y)

y = sub(pdf, "Temperature Sum (TSUM)", y)
y = body(pdf,
    "TSUM is the cumulative daily temperature sum accumulated from the planting date onward. It serves as "
    "a crop development clock that is more biologically meaningful than calendar days, as crop growth is "
    "driven by heat rather than time. Daily temperature data is sourced from Open-Meteo, an open-source "
    "weather API providing high-resolution historical and forecast data. Each cultivation in the ScoutMaster "
    "platform has a daily TSUM series computed from its planting date using Open-Meteo data.", y)

y = sub(pdf, "WDVI -- Weighted Difference Vegetation Index", y)
y = body(pdf,
    "WDVI is derived from Planet satellite imagery and serves as a proxy for above-ground biomass. "
    "Planet provides daily high-resolution multispectral imagery, enabling frequent monitoring of crop "
    "development throughout the growing season. WDVI is calculated per field per acquisition date and "
    "stored in the ScoutMaster platform as a Biomassa layer. Higher WDVI values indicate more vegetative "
    "cover and denser crop growth.", y)

y = sub(pdf, "The Logistic Growth Model", y)
left_w = 110
right_w = CW - left_w - 5
y_model = y

y_left = body(pdf,
    "When Planet-derived WDVI is plotted against Open-Meteo TSUM, broccoli biomass growth follows a "
    "characteristic S-shaped (logistic) curve. The four-parameter logistic model is fitted to this "
    "series for each field:", y, w=left_w)

pdf.set_xy(L, y_left)
pdf.set_fill_color(235, 243, 255)
pdf.set_draw_color(*BLUE)
pdf.set_line_width(0.4)
pdf.rect(L, y_left, left_w, 9, style="FD")
pdf.set_xy(L + 2, y_left + 2.5)
pdf.set_font("Courier", "B", 8.5)
pdf.set_text_color(*BLUE)
pdf.cell(left_w - 4, 5, "WDVI(t) = A + (K-A) / (1 + e^(-r*(t-T0)))")
y_left += 11

params = [("A", "Baseline WDVI (bare soil at planting)"),
          ("K", "Maximum WDVI (peak biomass)"),
          ("r", "Growth rate per unit TSUM"),
          ("T0", "Inflection point -- TSUM at peak growth rate")]
for sym, desc in params:
    pdf.set_xy(L + 2, y_left)
    pdf.set_font("Helvetica", "B", 8.8)
    pdf.set_text_color(*BLUE)
    pdf.cell(8, 5, sym)
    pdf.set_font("Helvetica", "", 8.8)
    pdf.set_text_color(*BLACK)
    pdf.cell(left_w - 10, 5, "= " + desc, new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    y_left += 5

# logistic illustration
t_arr = np.linspace(0, 800, 400)
wdvi_arr = logistic4(t_arr, 0.02, 0.38, 0.012, 350)
fig, ax = plt.subplots(figsize=(3.6, 2.2))
ax.fill_between(t_arr, wdvi_arr, alpha=0.09, color="#1a6eb5")
ax.plot(t_arr, wdvi_arr, color="#1a6eb5", linewidth=2)
ax.axvline(350, color="#d9534f", linestyle="--", linewidth=1.4)
ax.axvline(570, color="#888", linestyle=":", linewidth=1.1)
ax.scatter([350], [logistic4(350, 0.02, 0.38, 0.012, 350)], color="#d9534f", s=35, zorder=5)
ax.annotate("T0", xy=(350, 0.21), xytext=(400, 0.27), fontsize=8, color="#d9534f", fontweight="bold",
            arrowprops=dict(arrowstyle="->", color="#d9534f", lw=0.8))
ax.annotate("Current\nTSUM", xy=(570, 0.01), xytext=(590, 0.09), fontsize=6.5, color="#888",
            arrowprops=dict(arrowstyle="->", color="#888", lw=0.7))
ax.set_xlabel("TSUM", fontsize=8); ax.set_ylabel("WDVI", fontsize=8)
ax.tick_params(labelsize=7.5); ax.spines[["top", "right"]].set_visible(False)
plt.tight_layout()
ill_path = str(TMP / "logistic.png")
plt.savefig(ill_path, dpi=160, bbox_inches="tight", facecolor="white")
plt.close(fig)

pdf.image(ill_path, x=L + left_w + 5, y=y_model, w=right_w)
y = max(y_left, y_model + 46) + 2

footer(pdf, 1)

# ======================================================
# PAGE 2
# ======================================================
pdf.add_page()

title_block(pdf, "QualityTime -- Detection Pipeline & Field Examples",
            "Automated inflection point detection  |  Selected broccoli fields")

y = 42

# 3. Detection Pipeline
y = section(pdf, 3, "Detection Pipeline", y)

y = sub(pdf, "Step 1 -- Data Collection", y)
y = body(pdf,
    "For each field in the project, all available Biomassa (WDVI) layers derived from Planet satellite "
    "imagery are retrieved from the ScoutMaster API. Each image is matched to its corresponding "
    "Open-Meteo TSUM value at the acquisition date, building a WDVI-vs-TSUM time series. Fields with "
    "fewer than six data points are excluded from fitting as they do not provide sufficient coverage "
    "of the growth curve.", y)

y = sub(pdf, "Step 2 -- Model Fitting", y)
y = body(pdf,
    "The logistic model is fitted to each field's WDVI-TSUM series using non-linear least squares "
    "optimisation. Constraints are applied to ensure biologically meaningful results: the growth rate r "
    "must be positive and the inflection point T0 must exceed a minimum TSUM threshold. Fits that "
    "converge at the parameter boundary (indicating insufficient or noisy data) are rejected.", y)

y = sub(pdf, "Step 3 -- Inflection Detection and Upload", y)
y = body(pdf,
    "Detection is based on imagery dates: if the TSUM at the most recent Biomassa flight date equals "
    "or exceeds T0, the field has passed its inflection point. The first Biomassa image acquired on or "
    "after T0 is then selected -- this is the earliest available image that captures the field post-inflection. "
    "That image is uploaded to ScoutMaster as the Harvest Variation Map for the field, and an "
    "inflection_point event is written to the cultivation calendar recording the date of that image. "
    "Fields where the latest flight date has not yet reached T0 are skipped and re-evaluated on the "
    "next pipeline run when new imagery becomes available.", y)

y = rule(pdf, y)

# Field Examples
y = section(pdf, 4, "Field Examples", y)

for name, path in list(plot_paths.items())[:2]:
    pdf.set_xy(L, y)
    pdf.set_font("Helvetica", "B", 9.5)
    pdf.set_text_color(*BLUE)
    pdf.cell(CW, 5, name)
    y += 6
    pdf.image(path, x=L, y=y, w=CW, h=58)
    y += 58 + 7

footer(pdf, 2)

OUTPUT = "QualityTime_Harvest_Methodology.pdf"
pdf.output(OUTPUT)
print(f"\nPDF saved: {OUTPUT}")

shutil.rmtree(TMP)
