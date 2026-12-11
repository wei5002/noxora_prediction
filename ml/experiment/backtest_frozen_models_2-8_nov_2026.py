from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import joblib
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import requests
from sklearn.metrics import mean_absolute_error, mean_squared_error, r2_score

# Path mengikuti struktur folder ML Noxora.
ML_DIR = Path(__file__).resolve().parents[1]
OUTPUT_DIR = ML_DIR / "results" / "experiment"
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

LATITUDES = [-6.199997, -5.7986665, -6.002, -6.5999985, -6.656,
             -6.0606, -5.745, -6.319, -6.402, -6.2999954]
LONGITUDES = [106.899994, 106.4990656, 107.002, 106.5, 106.844,
              106.4242, 106.613, 107.163, 106.97, 107.399994]

AIR_URL = "https://air-quality-api.open-meteo.com/v1/air-quality"
WEATHER_URL = "https://api.open-meteo.com/v1/forecast"
TIMEZONE = "Asia/Jakarta"
SVR_PATH = ML_DIR / "models" / "svr" / "svr_lag123_no2_meteorologi_80_20.joblib"
XGB_PATH = ML_DIR / "models" / "xgboost" / "xgboost_lag12_no2_80_20.joblib"
SVR_FEATURES = ["LAG1", "LAG2", "LAG3", "temperature_2m",
                "relative_humidity_2m", "rain", "wind_speed_10m"]
XGB_FEATURES = ["LAG1", "LAG2"]


def request_json(url: str, params: dict) -> list[dict]:
    for attempt in range(3):
        try:
            response = requests.get(url, params=params, timeout=60)
            response.raise_for_status()
            payload = response.json()
            if isinstance(payload, dict) and payload.get("error"):
                raise RuntimeError(payload.get("reason", "API error"))
            payload = payload if isinstance(payload, list) else [payload]
            if len(payload) != len(LATITUDES):
                raise ValueError(f"API mengembalikan {len(payload)} lokasi; seharusnya {len(LATITUDES)}")
            return payload
        except Exception:
            if attempt == 2:
                raise
            time.sleep(2 * (attempt + 1))
    raise RuntimeError("Gagal mengambil data API")


def parse_hourly(payload: list[dict], variables: list[str]) -> pd.DataFrame:
    rows = []
    for loc_id, item in enumerate(payload, start=1):
        hourly = item.get("hourly") or {}
        times = hourly.get("time") or []
        for variable in variables:
            if len(hourly.get(variable) or []) != len(times):
                raise ValueError(f"Jumlah waktu dan {variable} tidak cocok di lokasi {loc_id}")
        for i, timestamp in enumerate(times):
            row = {"location_id": loc_id, "time": pd.Timestamp(timestamp)}
            for variable in variables:
                row[variable] = hourly[variable][i]
            rows.append(row)
    result = pd.DataFrame(rows)
    if result.empty:
        raise ValueError("API tidak mengembalikan data hourly")
    return result


def fetch_inputs(start_date: str, end_date: str) -> pd.DataFrame:
    # Ambil satu hari sebelum periode untuk memenuhi kebutuhan LAG1-LAG3.
    request_start = (pd.Timestamp(start_date) - pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    common = {
        "latitude": ",".join(map(str, LATITUDES)),
        "longitude": ",".join(map(str, LONGITUDES)),
        "start_date": request_start,
        "end_date": end_date,
        "timezone": TIMEZONE,
    }
    print("Mengambil NO2 historis dari Open-Meteo...")
    no2_payload = request_json(AIR_URL, {
        **common, "hourly": "nitrogen_dioxide", "domains": "auto"
    })
    no2 = parse_hourly(no2_payload, ["nitrogen_dioxide"])

    print("Mengambil data meteorologi hourly...")
    weather_payload = request_json(WEATHER_URL, {
        **common,
        "hourly": "temperature_2m,relative_humidity_2m,rain,wind_speed_10m",
        "wind_speed_unit": "kmh",
    })
    weather = parse_hourly(weather_payload, [
        "temperature_2m", "relative_humidity_2m", "rain", "wind_speed_10m"
    ])

    data = no2.merge(weather, on=["location_id", "time"], how="inner", validate="one_to_one")
    data = data.sort_values(["location_id", "time"]).reset_index(drop=True)
    if data.empty:
        raise ValueError("Data NO2 dan meteorologi tidak memiliki timestamp yang cocok")
    return data


def build_test_rows(data: pd.DataFrame, start_date: str, end_date: str) -> pd.DataFrame:
    start = pd.Timestamp(start_date)
    end_exclusive = pd.Timestamp(end_date) + pd.Timedelta(days=1)
    output = []

    for loc_id, group in data.groupby("location_id"):
        group = group.sort_values("time").set_index("time")
        for target_time in pd.date_range(start, end_exclusive, freq="h", inclusive="left"):
            # Simulasi one-step-ahead: input NO2 hanya sampai jam sebelum target.
            lag_times = [target_time - pd.Timedelta(hours=h) for h in (1, 2, 3)]
            weather_time = target_time - pd.Timedelta(hours=1)
            required_times = lag_times + [weather_time, target_time]
            if any(t not in group.index for t in required_times):
                continue
            lag1, lag2, lag3 = [group.at[t, "nitrogen_dioxide"] for t in lag_times]
            weather = group.loc[weather_time]
            actual = group.at[target_time, "nitrogen_dioxide"]
            feature_row = {
                "location_id": int(loc_id),
                "target_time": target_time,
                "actual_no2": actual,
                "LAG1": lag1,
                "LAG2": lag2,
                "LAG3": lag3,
                "temperature_2m": weather["temperature_2m"],
                "relative_humidity_2m": weather["relative_humidity_2m"],
                "rain": weather["rain"],
                "wind_speed_10m": weather["wind_speed_10m"],
            }
            output.append(feature_row)

    result = pd.DataFrame(output)
    if result.empty:
        raise ValueError("Tidak ada baris uji lengkap. Periksa ketersediaan data API untuk tanggal tersebut.")
    numeric = ["actual_no2"] + SVR_FEATURES
    result[numeric] = result[numeric].apply(pd.to_numeric, errors="coerce")
    result = result.replace([np.inf, -np.inf], np.nan).dropna(subset=numeric).copy()
    return result


def safe_metrics(group: pd.DataFrame, prediction_col: str) -> dict:
    valid = group[["actual_no2", prediction_col]].dropna()
    if valid.empty:
        return {"MAE": np.nan, "MSE": np.nan, "RMSE": np.nan, "R2": np.nan, "n": 0}
    actual = valid["actual_no2"].to_numpy(dtype=float)
    predicted = valid[prediction_col].to_numpy(dtype=float)
    return {
        "MAE": mean_absolute_error(actual, predicted),
        "MSE": mean_squared_error(actual, predicted),
        "RMSE": np.sqrt(mean_squared_error(actual, predicted)),
        "R2": r2_score(actual, predicted) if len(valid) >= 2 else np.nan,
        "n": len(valid),
    }


def main():
    parser = argparse.ArgumentParser(description="Eksperimen frozen-model SVR vs XGBoost")
    parser.add_argument("--start", default="2026-11-02", help="Tanggal awal YYYY-MM-DD")
    parser.add_argument("--end", default="2026-11-08", help="Tanggal akhir YYYY-MM-DD")
    parser.add_argument("--location-id", type=int, default=0, help="Lokasi grafik (1-10); 0 untuk semua lokasi")
    args = parser.parse_args()

    if pd.Timestamp(args.end) < pd.Timestamp(args.start):
        raise ValueError("Tanggal akhir tidak boleh sebelum tanggal awal")
    if args.location_id not in range(0, 11):
        raise ValueError("location-id harus 0 sampai 10")
    if not SVR_PATH.exists() or not XGB_PATH.exists():
        raise FileNotFoundError(f"File model tidak ditemukan: {SVR_PATH} atau {XGB_PATH}")

    # Load model terlatih saja. Tidak ada fit() atau training ulang.
    print("Memuat model SVR dan XGBoost yang sudah dilatih...")
    svr_model = joblib.load(SVR_PATH)
    xgb_model = joblib.load(XGB_PATH)

    data = fetch_inputs(args.start, args.end)
    test = build_test_rows(data, args.start, args.end)

    # Pastikan periode 2-8 Nov mencakup 168 jam x 10 lokasi = 1.680 baris.
    expected_hours = len(pd.date_range(args.start, pd.Timestamp(args.end) + pd.Timedelta(days=1),
                                       freq="h", inclusive="left"))
    expected_locations = 10
    expected_rows = expected_hours * expected_locations
    counts = test.groupby("location_id")["target_time"].nunique()
    print("\nPemeriksaan cakupan data:")
    print(f"  Periode: {args.start} 00:00 sampai {args.end} 23:00")
    print(f"  Jam per lokasi yang diharapkan: {expected_hours}")
    print(f"  Jumlah lokasi yang ditemukan: {test['location_id'].nunique()}")
    print(f"  Jumlah baris yang diharapkan: {expected_rows:,}")
    print(f"  Jumlah baris yang tersedia: {len(test):,}")
    print("  Jam per lokasi:", counts.to_dict())
    if (len(test) != expected_rows or test["location_id"].nunique() != expected_locations
            or test.duplicated(subset=["location_id", "target_time"]).any()):
        raise ValueError(
            f"Data tidak lengkap/duplikat. Diharapkan {expected_rows} baris "
            f"({expected_hours} jam x {expected_locations} lokasi), tetapi ditemukan {len(test)}. "
            "Periksa kelengkapan data Open-Meteo sebelum menghitung metrik."
        )

    print("Menjalankan prediksi dengan model tetap (tanpa training ulang)...")
    test["predicted_svr"] = svr_model.predict(test[SVR_FEATURES])
    test["predicted_xgboost"] = xgb_model.predict(test[XGB_FEATURES])
    test["date"] = test["target_time"].dt.strftime("%Y-%m-%d")
    test["hour"] = test["target_time"].dt.strftime("%H:%M")
    test["error_svr"] = test["predicted_svr"] - test["actual_no2"]
    test["error_xgboost"] = test["predicted_xgboost"] - test["actual_no2"]

    prediction_file = OUTPUT_DIR / "frozen_model_predictions.csv"
    test.to_csv(prediction_file, index=False)

    metrics_rows = []
    for (date, loc_id), group in test.groupby(["date", "location_id"]):
        for model_name, col in [("SVR", "predicted_svr"), ("XGBoost", "predicted_xgboost")]:
            metrics_rows.append({"date": date, "location_id": loc_id,
                                 "model": model_name, **safe_metrics(group, col)})
    daily_metrics = pd.DataFrame(metrics_rows)
    daily_file = OUTPUT_DIR / "daily_metrics.csv"
    daily_metrics.to_csv(daily_file, index=False)

    overall_rows = []
    for model_name, col in [("SVR", "predicted_svr"), ("XGBoost", "predicted_xgboost")]:
        overall_rows.append({"model": model_name, **safe_metrics(test, col)})
    overall_file = OUTPUT_DIR / "overall_metrics.csv"
    pd.DataFrame(overall_rows).to_csv(overall_file, index=False)

    # Grafik 24 jam per hari untuk lokasi yang dipilih.
    locations = sorted(test["location_id"].unique()) if args.location_id == 0 else [args.location_id]
    for loc_id in locations:
        loc_data = test[test["location_id"] == loc_id]
        for date, day in loc_data.groupby("date"):
            day = day.sort_values("target_time")
            fig, ax = plt.subplots(figsize=(13, 5))
            ax.plot(day["target_time"], day["actual_no2"], marker="o", label="Aktual NO2")
            ax.plot(day["target_time"], day["predicted_svr"], marker=".", label="Prediksi SVR")
            ax.plot(day["target_time"], day["predicted_xgboost"], marker=".", label="Prediksi XGBoost")
            ax.set_title(f"Perbandingan NO2 - Lokasi {loc_id} - {date}")
            ax.set_xlabel("Waktu")
            ax.set_ylabel("Konsentrasi NO2")
            ax.grid(True, alpha=0.3)
            ax.legend()
            fig.autofmt_xdate()
            fig.tight_layout()
            fig.savefig(OUTPUT_DIR / f"comparison_location_{loc_id}_{date}.png", dpi=160)
            plt.close(fig)

    # Grafik tren RMSE harian, dirata-ratakan dari seluruh lokasi pada tiap hari.
    rmse_trend = daily_metrics.groupby(["date", "model"], as_index=False)["RMSE"].mean()
    fig, ax = plt.subplots(figsize=(10, 5))
    for model_name, group in rmse_trend.groupby("model"):
        ax.plot(group["date"], group["RMSE"], marker="o", label=model_name)
    ax.set_title("Perubahan RMSE Harian - Frozen Model")
    ax.set_xlabel("Tanggal")
    ax.set_ylabel("Rata-rata RMSE per lokasi")
    ax.grid(True, alpha=0.3)
    ax.legend()
    fig.autofmt_xdate()
    fig.tight_layout()
    fig.savefig(OUTPUT_DIR / "rmse_trend.png", dpi=160)
    plt.close(fig)

    print("\nSELESAI")
    print(f"Jumlah pasangan prediksi-aktual: {len(test)}")
    print(f"CSV prediksi : {prediction_file}")
    print(f"Metrik harian: {daily_file}")
    print(f"Metrik total : {overall_file}")
    print(f"Grafik       : {OUTPUT_DIR}")
    print("\nMetrik keseluruhan:")
    print(pd.DataFrame(overall_rows).to_string(index=False))
    print("\nCatatan: nilai aktual adalah arsip referensi Open-Meteo, bukan otomatis pengukuran sensor DLH.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"\nEksperimen gagal: {exc}", file=sys.stderr)
        sys.exit(1)
