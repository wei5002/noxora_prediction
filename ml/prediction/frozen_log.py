import argparse
import re
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import joblib
import numpy as np
import pandas as pd
import requests

ML_DIR = Path(__file__).resolve().parents[1]
MODELS_DIR = ML_DIR / "models"
OUT_DIR = ML_DIR / "results" / "frozen"
LOG_FILE = OUT_DIR / "prediction_log.csv"

TIMEZONE = "Asia/Jakarta"
TZ = ZoneInfo(TIMEZONE)

# Tanggal terakhir data training (data processed berakhir 2026-08-04 23:00).
# Backfill default mulai sehari setelahnya.
TRAIN_END = "2026-08-04 23:00:00"
DEFAULT_BACKFILL_START = "2026-08-05"

# Koordinat sama dengan script realtime (location_id 1..10)
LATITUDES = [-6.199997, -5.7986665, -6.002, -6.5999985, -6.656,
             -6.0606, -5.745, -6.319, -6.402, -6.2999954]
LONGITUDES = [106.899994, 106.4990656, 107.002, 106.5, 106.844,
              106.4242, 106.613, 107.163, 106.97, 107.399994]
N_LOC = len(LATITUDES)

AIR_URL = "https://air-quality-api.open-meteo.com/v1/air-quality"
ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"

WEATHER_COLS = ["temperature_2m", "relative_humidity_2m", "rain", "wind_speed_10m"]

# Model beku yang dicatat secara default (sama dengan yang dipakai dashboard)
DEFAULT_MODELS = [
    "svr/svr_lag123_no2_meteorologi_80_20.joblib",
    "xgboost/xgboost_lag12_no2_80_20.joblib",
]

# Cuaca dipakai dari berapa jam SEBELUM jam target.
# 1 = sama seperti dashboard/realtime saat ini (cuaca jam sekarang untuk target jam depan).
# 0 = cuaca pada jam target (definisi baris pada dataset training).
DEFAULT_WEATHER_LAG = 1

LOG_COLUMNS = [
    "model", "location_id", "target_time", "predicted_at", "mode",
    "predicted", "actual",
    "LAG1", "LAG2", "LAG3", *WEATHER_COLS,
]
KEY = ["model", "location_id", "target_time"]


# ---------------------------------------------------------------- MODEL
def model_name(path: Path) -> str:
    return path.stem  # contoh: svr_lag123_no2_meteorologi_80_20


def features_from_name(name: str):
    """Tebak daftar fitur dari nama file model."""
    m = re.match(r"^(svr|xgboost)_(lag1|lag12|lag123)_(no2_meteorologi|no2)_", name)
    if not m:
        raise ValueError(
            f"Nama model '{name}' tidak dikenali (butuh pola algoritma_lagN_dataset_split)."
        )
    n_lag = {"lag1": 1, "lag12": 2, "lag123": 3}[m.group(2)]
    feats = [f"LAG{i}" for i in range(1, n_lag + 1)]
    if m.group(3) == "no2_meteorologi":
        feats += WEATHER_COLS
    return feats


def load_models(rel_paths):
    specs = []
    for rel in rel_paths:
        p = MODELS_DIR / rel
        if not p.exists():
            raise FileNotFoundError(f"Model tidak ditemukan: {p}")
        specs.append({
            "name": model_name(p),
            "features": features_from_name(p.stem),
            "model": joblib.load(p),
        })
    return specs


# ---------------------------------------------------------------- API
def _get(url, params, attempts=3):
    for i in range(attempts):
        try:
            r = requests.get(url, params=params, timeout=60)
            if r.status_code == 429:
                time.sleep(min(30, 10 * (i + 1)))
                continue
            r.raise_for_status()
            data = r.json()
            return data if isinstance(data, list) else [data]
        except requests.RequestException:
            if i == attempts - 1:
                raise
            time.sleep(3 * (i + 1))
    raise RuntimeError("Gagal mengambil data dari Open-Meteo (kena rate limit?).")


def _to_frame(data, var_names):
    rows = []
    if len(data) != N_LOC:
        raise ValueError(f"API mengembalikan {len(data)} lokasi, seharusnya {N_LOC}.")
    for loc_id, item in enumerate(data, start=1):
        h = item["hourly"]
        df = pd.DataFrame({"time": pd.to_datetime(h["time"])})
        for v in var_names:
            df[v] = h[v]
        df["location_id"] = loc_id
        rows.append(df)
    return pd.concat(rows, ignore_index=True)


def _loc_params():
    return {
        "latitude": ",".join(map(str, LATITUDES)),
        "longitude": ",".join(map(str, LONGITUDES)),
        "timezone": TIMEZONE,
    }


def fetch_no2_range(start, end):
    """NO2 per jam untuk rentang tanggal (date, inklusif). Dipecah per 30 hari."""
    frames = []
    for s, e in _chunks(start, end, 30):
        p = _loc_params() | {"hourly": "nitrogen_dioxide",
                             "start_date": str(s), "end_date": str(e)}
        frames.append(_to_frame(_get(AIR_URL, p), ["nitrogen_dioxide"]))
        time.sleep(1)
    return pd.concat(frames, ignore_index=True).drop_duplicates(["location_id", "time"])


def fetch_weather_range(start, end):
    """Cuaca per jam. Tanggal lama -> archive API, tanggal terbaru -> forecast API."""
    frames = []
    cutoff = (datetime.now(TZ) - timedelta(days=7)).date()
    for s, e in _chunks(start, end, 30):
        url = ARCHIVE_URL if e <= cutoff else FORECAST_URL
        p = _loc_params() | {
            "hourly": ",".join(WEATHER_COLS),
            "start_date": str(s), "end_date": str(e),
            "wind_speed_unit": "kmh",
        }
        frames.append(_to_frame(_get(url, p), WEATHER_COLS))
        time.sleep(1)
    return pd.concat(frames, ignore_index=True).drop_duplicates(["location_id", "time"])


def _chunks(start, end, days):
    s = pd.Timestamp(start).date()
    e = pd.Timestamp(end).date()
    while s <= e:
        ce = min(s + timedelta(days=days - 1), e)
        yield s, ce
        s = ce + timedelta(days=1)


# ---------------------------------------------------------------- FITUR
def build_features(no2, weather, weather_lag):
    """
    no2     : kolom location_id, time, nitrogen_dioxide
    weather : kolom location_id, time, + WEATHER_COLS
    Baris hasil = satu per (lokasi, target_time) dengan LAG1..3 dan cuaca
    pada (target_time - weather_lag jam). `actual` = NO2 pada target_time.
    """
    out = []
    for loc_id, g in no2.groupby("location_id"):
        g = g.sort_values("time").set_index("time")["nitrogen_dioxide"]
        g = g.reindex(pd.date_range(g.index.min(), g.index.max(), freq="h"))
        df = pd.DataFrame({
            "location_id": loc_id,
            "target_time": g.index,
            "actual": g.values,
            "LAG1": g.shift(1).values,
            "LAG2": g.shift(2).values,
            "LAG3": g.shift(3).values,
        })
        out.append(df)
    df = pd.concat(out, ignore_index=True)

    w = weather.copy()
    w["target_time"] = w["time"] + pd.Timedelta(hours=weather_lag)
    df = df.merge(w.drop(columns="time"), on=["location_id", "target_time"], how="left")
    return df


# ---------------------------------------------------------------- PREDIKSI
def predict_frame(df, specs, mode, predicted_at):
    """Jalankan semua model beku pada df fitur, kembalikan baris format log."""
    parts = []
    for s in specs:
        d = df.dropna(subset=s["features"]).copy()
        if d.empty:
            continue
        d["predicted"] = s["model"].predict(d[s["features"]])
        d["model"] = s["name"]
        d["mode"] = mode
        d["predicted_at"] = predicted_at
        parts.append(d)
    if not parts:
        return pd.DataFrame(columns=LOG_COLUMNS)
    out = pd.concat(parts, ignore_index=True)
    for c in LOG_COLUMNS:
        if c not in out.columns:
            out[c] = np.nan
    return out[LOG_COLUMNS]


# ---------------------------------------------------------------- LOG FILE
def read_log():
    if not LOG_FILE.exists():
        return pd.DataFrame(columns=LOG_COLUMNS)
    df = pd.read_csv(LOG_FILE, parse_dates=["target_time"])
    return df


def write_log(df):
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    df = df.sort_values(["model", "target_time", "location_id"]).reset_index(drop=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile("w", newline="", suffix=".tmp", dir=OUT_DIR,
                                         delete=False, encoding="utf-8") as f:
            tmp = Path(f.name)
            df[LOG_COLUMNS].to_csv(f, index=False, lineterminator="\n")
        tmp.replace(LOG_FILE)
        tmp = None
    finally:
        if tmp is not None and tmp.exists():
            tmp.unlink()


def append_log(new_rows):
    """
    Log bersifat append-only: prediksi yang sudah tercatat TIDAK ditimpa
    (supaya prediksi live asli tidak berubah). Hanya baris baru yang ditambah.
    """
    log = read_log()
    new_rows = new_rows.copy()
    new_rows["target_time"] = pd.to_datetime(new_rows["target_time"])
    before = len(log)
    merged = pd.concat([log, new_rows], ignore_index=True)
    merged = merged.drop_duplicates(KEY, keep="first")
    write_log(merged)
    return len(merged) - before


def fill_actuals(no2):
    """Isi kolom `actual` yang masih kosong memakai data NO2 terbaru."""
    log = read_log()
    if log.empty:
        return 0
    ref = no2.rename(columns={"time": "target_time", "nitrogen_dioxide": "_a"})
    ref = ref.dropna(subset=["_a"])
    log = log.merge(ref[["location_id", "target_time", "_a"]],
                    on=["location_id", "target_time"], how="left")
    mask = log["actual"].isna() & log["_a"].notna()
    n = int(mask.sum())
    log.loc[mask, "actual"] = log.loc[mask, "_a"]
    write_log(log.drop(columns="_a"))
    return n


# ---------------------------------------------------------------- MODE: BACKFILL
def run_backfill(start, end, specs, weather_lag):
    start = pd.Timestamp(start)
    end = pd.Timestamp(end) if end else pd.Timestamp(datetime.now(TZ).date())
    # ambil 1 hari lebih awal supaya LAG & cuaca jam pertama tersedia
    fetch_start = (start - pd.Timedelta(days=1)).date()
    print(f"Mengambil NO2 & cuaca {fetch_start} s/d {end.date()} ...")
    no2 = fetch_no2_range(fetch_start, end.date())
    wx = fetch_weather_range(fetch_start, end.date())
    return backfill_from_frames(no2, wx, start, specs, weather_lag)


def backfill_from_frames(no2, wx, start, specs, weather_lag):
    df = build_features(no2, wx, weather_lag)
    df = df[df["target_time"] >= pd.Timestamp(start)]
    df = df.dropna(subset=["actual"])  # jam yang NO2 aktualnya belum ada dilewati
    now = datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")
    rows = predict_frame(df, specs, "backfill", now)
    added = append_log(rows)
    print(f"Baris baru di log: {added:,} (total {len(read_log()):,})")
    return added


# ---------------------------------------------------------------- MODE: LIVE
def run_live(specs, weather_lag):
    now = datetime.now(TZ)
    now_h = pd.Timestamp(now.replace(minute=0, second=0, microsecond=0, tzinfo=None))
    target = now_h + pd.Timedelta(hours=1)

    today = now.date()
    start = today - timedelta(days=2)
    no2 = fetch_no2_range(start, today + timedelta(days=1))
    wx = fetch_weather_range(start, today + timedelta(days=1))

    # 1) catat prediksi jam berikutnya (aktualnya belum ada -> NaN)
    tmp = []
    for loc_id in range(1, N_LOC + 1):
        g = no2[no2["location_id"] == loc_id].set_index("time")["nitrogen_dioxide"]
        wl = wx[wx["location_id"] == loc_id].set_index("time")
        wt = target - pd.Timedelta(hours=weather_lag)
        row = {
            "location_id": loc_id, "target_time": target, "actual": np.nan,
            "LAG1": g.get(target - pd.Timedelta(hours=1)),
            "LAG2": g.get(target - pd.Timedelta(hours=2)),
            "LAG3": g.get(target - pd.Timedelta(hours=3)),
        }
        for c in WEATHER_COLS:
            row[c] = wl[c].get(wt) if wt in wl.index else np.nan
        tmp.append(row)
    live_df = pd.DataFrame(tmp)
    rows = predict_frame(live_df, specs, "live", now.strftime("%Y-%m-%d %H:%M:%S"))
    added = append_log(rows)

    # 2) isi aktual untuk prediksi lama
    filled = fill_actuals(no2)
    print(f"[{now:%Y-%m-%d %H:%M}] target {target:%Y-%m-%d %H:%M} | "
          f"prediksi baru: {added} | aktual terisi: {filled}")


# ---------------------------------------------------------------- MAIN
def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("backfill", "live"):
        p = sub.add_parser(name)
        p.add_argument("--models", nargs="+", default=DEFAULT_MODELS,
                       help="path model relatif terhadap ml/models/")
        p.add_argument("--weather-lag", type=int, default=DEFAULT_WEATHER_LAG,
                       help="cuaca diambil N jam sebelum jam target (default 1)")
    b = sub.choices["backfill"]
    b.add_argument("--start", default=DEFAULT_BACKFILL_START)
    b.add_argument("--end", default=None, help="default: hari ini")
    args = ap.parse_args()

    specs = load_models(args.models)
    if args.cmd == "backfill":
        run_backfill(args.start, args.end, specs, args.weather_lag)
    else:
        run_live(specs, args.weather_lag)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"GAGAL: {e}", file=sys.stderr)
        sys.exit(1)
