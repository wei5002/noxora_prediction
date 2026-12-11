import argparse
import json
import re
import sys
from pathlib import Path

import joblib
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

ML_DIR = Path(__file__).resolve().parents[1]
OUT_DIR = ML_DIR / "results" / "frozen"
PLOT_DIR = OUT_DIR / "plots"
LOG_FILE = OUT_DIR / "prediction_log.csv"
BASELINE_FILE = OUT_DIR / "baseline_rmse.json"
PROCESSED = {
    "no2": ML_DIR / "data" / "processed" / "dataset-no2.csv",
    "no2_meteorologi": ML_DIR / "data" / "processed" / "dataset-no2-meteorologi.csv",
}
WEATHER_COLS = ["temperature_2m", "relative_humidity_2m", "rain", "wind_speed_10m"]

LOC_NAMES = {1: "Jakarta Timur", 2: "Kep. Seribu", 3: "Bekasi", 4: "Bogor", 5: "Sukabumi",
             6: "Tangerang", 7: "Banten Utara", 8: "Bekasi Timur", 9: "Karawang", 10: "Purwakarta"}


# ---------------------------------------------------------------- METRIK
def rmse(y, p):
    y, p = np.asarray(y, float), np.asarray(p, float)
    return float(np.sqrt(np.mean((y - p) ** 2)))


def metrics(df):
    y, p = df["actual"].to_numpy(float), df["predicted"].to_numpy(float)
    ss_res = np.sum((y - p) ** 2)
    ss_tot = np.sum((y - y.mean()) ** 2)
    return {
        "n": int(len(df)),
        "mse": float(np.mean((y - p) ** 2)),
        "rmse": rmse(y, p),
        "mae": float(np.mean(np.abs(y - p))),
        "bias": float(np.mean(p - y)),  # + = model over-predict
        "r2": float(1 - ss_res / ss_tot) if ss_tot > 0 else float("nan"),
    }


# ---------------------------------------------------------------- BASELINE
def parse_model_name(name):
    m = re.match(r"^(svr|xgboost)_(lag1|lag12|lag123)_(no2_meteorologi|no2)_(70_30|80_20)$", name)
    if not m:
        raise ValueError(f"Nama model tidak dikenali: {name}")
    algo, lag, ds, split = m.groups()
    n_lag = {"lag1": 1, "lag12": 2, "lag123": 3}[lag]
    feats = [f"LAG{i}" for i in range(1, n_lag + 1)]
    if ds == "no2_meteorologi":
        feats += WEATHER_COLS
    test_size = 0.30 if split == "70_30" else 0.20
    return algo, ds, split, feats, test_size


def compute_baseline(name, max_rows=5000):
    """
    RMSE pada test split waktu aslinya (logika split sama dengan script training).
    SVR lambat untuk puluhan ribu baris, jadi default memakai sampel merata
    (tiap k baris, maks 5.000 baris; galat estimasi RMSE sekitar 1%).
    Pakai --exact-baseline untuk menghitung semua baris test.
    """
    algo, ds, split, feats, test_size = parse_model_name(name)
    df = pd.read_csv(PROCESSED[ds], parse_dates=["time"]).dropna(subset=["nitrogen_dioxide", *feats])
    stamps = sorted(df["time"].unique())
    idx = max(1, min(int(len(stamps) * (1 - test_size)), len(stamps) - 1))
    cutoff = stamps[idx]
    train_end = pd.Timestamp(stamps[idx - 1])
    test = df[df["time"] >= cutoff]
    n_test_all = len(test)
    step = 1
    if max_rows and n_test_all > max_rows:
        step = int(np.ceil(n_test_all / max_rows))
        test = test.iloc[::step]
    model = joblib.load(ML_DIR / "models" / algo / f"{name}.joblib")
    pred = model.predict(test[feats])
    return {
        "rmse": rmse(test["nitrogen_dioxide"], pred),
        "train_end": str(train_end),
        "test_start": str(pd.Timestamp(cutoff)),
        "test_end": str(test["time"].max()),
        "n_test": int(n_test_all),
        "sample_every": step,
    }


def get_baselines(names, exact=False):
    cache = json.loads(BASELINE_FILE.read_text()) if BASELINE_FILE.exists() else {}
    changed = False
    for n in names:
        if n not in cache or (exact and cache[n].get("sample_every", 1) != 1):
            print(f"Menghitung RMSE baseline untuk {n} (sekali saja, di-cache)...")
            cache[n] = compute_baseline(n, max_rows=None if exact else 5000)
            changed = True
    if changed:
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        BASELINE_FILE.write_text(json.dumps(cache, indent=2))
    return cache


# ---------------------------------------------------------------- PLOT
RMSE_FORMULA = r"$\mathrm{RMSE}=\sqrt{\frac{1}{n}\sum_{i=1}^{n}(y_i-\hat{y}_i)^2}$"
GAP_FORMULA = r"$\mathrm{Gap}_{t}=\mathrm{RMSE}_{t}-\mathrm{RMSE}_{baseline}$"


def plot_model(name, d, base, daily, per_loc, out_path):
    fig, ax = plt.subplots(2, 2, figsize=(15, 10))
    fig.suptitle(f"Evaluasi model beku (tanpa retraining): {name}", fontsize=14, fontweight="bold")

    # (1) rata-rata harian aktual vs prediksi
    a = ax[0, 0]
    dm = d.groupby(d["target_time"].dt.floor("D"))[["actual", "predicted"]].mean()
    a.plot(dm.index, dm["actual"], label="Aktual", color="#1f77b4", lw=1.6)
    a.plot(dm.index, dm["predicted"], label="Prediksi (model beku)", color="#d62728", lw=1.4, ls="--")
    a.set_title("Rata-rata harian NO$_2$ (semua lokasi)")
    a.tick_params(axis="x", rotation=30)
    a.set_ylabel("NO$_2$ (µg/m³)")
    a.legend()
    a.grid(alpha=.3)

    # (2) RMSE harian + baseline + rentang gap
    a = ax[0, 1]
    a.plot(daily.index, daily["rmse"], color="#9aa0a6", lw=1, label="RMSE harian")
    a.plot(daily.index, daily["rmse_7d"], color="#d62728", lw=2.2, label="RMSE rolling 7 hari")
    a.axhline(base["rmse"], color="#2ca02c", lw=2, ls="--",
              label=f"RMSE baseline = {base['rmse']:.2f}")
    a.fill_between(daily.index, base["rmse"], daily["rmse_7d"],
                   where=daily["rmse_7d"] >= base["rmse"], color="#d62728", alpha=.15,
                   label="Gap (menurun)")
    a.fill_between(daily.index, base["rmse"], daily["rmse_7d"],
                   where=daily["rmse_7d"] < base["rmse"], color="#2ca02c", alpha=.15,
                   label="Gap (membaik)")
    a.set_title("RMSE dari waktu ke waktu vs baseline")
    a.set_ylabel("RMSE (µg/m³)")
    a.text(0.02, 0.97, RMSE_FORMULA + "\n" + GAP_FORMULA, transform=a.transAxes,
           va="top", fontsize=11, bbox=dict(boxstyle="round", fc="white", ec="#ccc"))
    a.legend(loc="upper right", fontsize=8, ncol=2)
    a.tick_params(axis="x", rotation=30)
    a.grid(alpha=.3)

    # (3) scatter aktual vs prediksi
    a = ax[1, 0]
    s = d.sample(min(len(d), 8000), random_state=0)
    a.scatter(s["actual"], s["predicted"], s=6, alpha=.25, color="#1f77b4")
    lim = [0, max(d["actual"].max(), d["predicted"].max())]
    a.plot(lim, lim, color="k", lw=1, ls="--", label="y = x (sempurna)")
    m = metrics(d)
    a.set_title(f"Aktual vs prediksi  (R²={m['r2']:.3f}, bias={m['bias']:+.2f})")
    a.set_xlabel("Aktual (µg/m³)")
    a.set_ylabel("Prediksi (µg/m³)")
    a.legend()
    a.grid(alpha=.3)

    # (4) RMSE per lokasi
    a = ax[1, 1]
    names = [LOC_NAMES.get(int(i), str(i)) for i in per_loc.index]
    a.bar(names, per_loc["rmse"], color="#ff7f0e")
    a.axhline(base["rmse"], color="#2ca02c", lw=2, ls="--", label="RMSE baseline")
    a.set_title("RMSE per lokasi (data setelah training)")
    a.set_ylabel("RMSE (µg/m³)")
    a.tick_params(axis="x", rotation=45)
    a.legend()
    a.grid(alpha=.3, axis="y")

    fig.tight_layout(rect=[0, 0, 1, 0.96])
    fig.savefig(out_path, dpi=130)
    plt.close(fig)


def plot_compare(series, bases, out_path):
    fig, a = plt.subplots(figsize=(12, 5.5))
    for (name, daily), color in zip(series.items(), plt.cm.tab10.colors):
        a.plot(daily.index, daily["rmse_7d"], lw=2.2, color=color, label=f"{name} (7 hari)")
        a.axhline(bases[name]["rmse"], color=color, ls="--", lw=1.2, alpha=.7)
    a.set_title("Perbandingan RMSE rolling 7 hari  (garis putus = RMSE baseline tiap model)")
    a.set_ylabel("RMSE (µg/m³)")
    a.text(0.01, 0.97, RMSE_FORMULA, transform=a.transAxes, va="top", fontsize=11,
           bbox=dict(boxstyle="round", fc="white", ec="#ccc"))
    a.legend(fontsize=8)
    a.grid(alpha=.3)
    fig.tight_layout()
    fig.savefig(out_path, dpi=130)
    plt.close(fig)



# ---------------------------------------------------------------- PER LOKASI
MODEL_COLORS = {"svr": "#d62728", "xgboost": "#2ca02c"}


def _color(name, i):
    for k, c in MODEL_COLORS.items():
        if name.startswith(k):
            return c
    return plt.cm.tab10.colors[i % 10]


def _short(name):
    return name.replace("_no2_meteorologi", "+met").replace("_no2", "").replace("_80_20", " 80/20").replace("_70_30", " 70/30")


def plot_location(loc, log, bases, days, out_path):
    """Satu lokasi: aktual vs semua model (jam-an) + RMSE harian tiap model."""
    d = log[log["location_id"] == loc]
    names = sorted(d["model"].unique())
    wide = d.pivot_table(index="target_time", columns="model", values="predicted")
    actual = d.drop_duplicates("target_time").set_index("target_time")["actual"].sort_index()

    fig, ax = plt.subplots(3, 1, figsize=(14, 12), gridspec_kw={"height_ratios": [2.2, 2, 1.6]})
    fig.suptitle(f"{LOC_NAMES.get(loc, loc)} (lokasi {loc}) — aktual vs XGBoost vs SVR",
                 fontsize=14, fontweight="bold")

    # (1) jam-an, N hari terakhir
    a = ax[0]
    end = actual.index.max()
    win = actual.index >= end - pd.Timedelta(days=days)
    a.plot(actual.index[win], actual[win], color="#1f77b4", lw=2.2, label="Aktual")
    for i, n in enumerate(names):
        w = wide[n].reindex(actual.index)[win]
        a.plot(w.index, w, color=_color(n, i), lw=1.4, ls="--", label=_short(n))
    a.set_title(f"NO$_2$ per jam, {days} hari terakhir")
    a.set_ylabel("NO$_2$ (µg/m³)")
    a.legend(ncol=3, fontsize=9)
    a.grid(alpha=.3)

    # (2) rata-rata harian seluruh periode
    a = ax[1]
    day = actual.groupby(actual.index.floor("D")).mean()
    a.plot(day.index, day, color="#1f77b4", lw=2.2, label="Aktual")
    for i, n in enumerate(names):
        w = wide[n].reindex(actual.index)
        w = w.groupby(w.index.floor("D")).mean()
        a.plot(w.index, w, color=_color(n, i), lw=1.4, ls="--", label=_short(n))
    a.set_title("Rata-rata harian NO$_2$, seluruh periode")
    a.set_ylabel("NO$_2$ (µg/m³)")
    a.legend(ncol=3, fontsize=9)
    a.grid(alpha=.3)

    # (3) RMSE harian per model (rolling 3 hari biar tidak terlalu bergerigi)
    a = ax[2]
    for i, n in enumerate(names):
        m = d[d["model"] == n].copy()
        m["se"] = (m["actual"] - m["predicted"]) ** 2
        g = m.groupby(m["target_time"].dt.floor("D"))["se"].mean()
        a.plot(g.index, np.sqrt(g.rolling(3, min_periods=1).mean()), color=_color(n, i), lw=2,
               label=f"{_short(n)}  (RMSE total {rmse(m['actual'], m['predicted']):.2f})")
        a.axhline(bases[n]["rmse"], color=_color(n, i), ls=":", lw=1.2, alpha=.8)
    a.set_title("RMSE harian (rolling 3 hari); garis titik-titik = RMSE baseline tiap model")
    a.set_ylabel("RMSE (µg/m³)")
    a.text(0.01, 0.95, RMSE_FORMULA, transform=a.transAxes, va="top", fontsize=10,
           bbox=dict(boxstyle="round", fc="white", ec="#ccc"))
    a.legend(loc="upper right", fontsize=9)
    a.grid(alpha=.3)

    for a in ax:
        a.tick_params(axis="x", rotation=25)
    fig.tight_layout(rect=[0, 0, 1, 0.97])
    fig.savefig(out_path, dpi=120)
    plt.close(fig)


def plot_location_rmse_bars(table, bases, out_path):
    """RMSE tiap lokasi, tiap model berdampingan."""
    locs = list(table.index)
    names = list(table.columns)
    x = np.arange(len(locs))
    w = 0.8 / len(names)
    fig, a = plt.subplots(figsize=(13, 5.5))
    for i, n in enumerate(names):
        a.bar(x + i * w - 0.4 + w / 2, table[n], w, color=_color(n, i), label=_short(n))
    a.set_xticks(x)
    a.set_xticklabels([LOC_NAMES.get(int(l), str(l)) for l in locs], rotation=30)
    a.set_ylabel("RMSE (µg/m³)")
    a.set_title("RMSE per lokasi: XGBoost vs SVR (data setelah training)")
    a.legend()
    a.grid(alpha=.3, axis="y")
    fig.tight_layout()
    fig.savefig(out_path, dpi=130)
    plt.close(fig)


# ---------------------------------------------------------------- MAIN
def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--since", default="2026-11-02", help="filter target_time >= tanggal ini (default 2 Nov 2026)")
    ap.add_argument("--until", default="2026-11-08", help="filter target_time <= tanggal ini (default 8 Nov 2026)")
    ap.add_argument("--days", type=int, default=7,
                    help="lebar jendela plot per jam per lokasi (default 7 hari)")
    ap.add_argument("--exact-baseline", action="store_true",
                    help="hitung RMSE baseline pada SEMUA baris test (lebih lambat)")
    ap.add_argument("--mode", choices=["all", "live", "backfill"], default="backfill",
                    help="jenis log yang dievaluasi (default backfill agar tidak mencampur log live)")
    args = ap.parse_args()

    if not LOG_FILE.exists():
        sys.exit(f"Log belum ada: {LOG_FILE}\nJalankan dulu: python prediction/frozen_log.py backfill")

    log = pd.read_csv(LOG_FILE, parse_dates=["target_time"])
    log = log.dropna(subset=["actual", "predicted"])
    if args.mode != "all":
        log = log[log["mode"] == args.mode]
    if args.since:
        log = log[log["target_time"] >= pd.Timestamp(args.since)]
    if args.until:
        log = log[log["target_time"] < pd.Timestamp(args.until) + pd.Timedelta(days=1)]
    if log.empty:
        sys.exit("Tidak ada baris dengan nilai aktual & prediksi pada rentang tersebut.")

    # Validasi cakupan: 7 hari x 24 jam x 10 lokasi = 1.680 baris per model.
    expected_hours = 7 * 24
    expected_rows = expected_hours * 10
    expected_locations = set(range(1, 11))
    problems = []
    print("\nPemeriksaan jumlah data per model (harus tepat 1.680 baris):")
    for model_name, model_data in log.groupby("model"):
        duplicate_count = model_data.duplicated(subset=["location_id", "target_time"]).sum()
        counts = model_data.groupby("location_id")["target_time"].nunique()
        complete_locations = set(counts.index.astype(int)) == expected_locations
        complete_hours = len(counts) == 10 and (counts == expected_hours).all()
        print(f"  {model_name}: {len(model_data):,} baris; lokasi: {len(counts)}; duplikat: {duplicate_count}")
        if len(model_data) != expected_rows or duplicate_count or not complete_locations or not complete_hours:
            problems.append(model_name)
    if problems:
        sys.exit(
            "Data tidak memenuhi cakupan 2-8 November 2026. Setiap model harus memiliki "
            "168 baris per lokasi (10 lokasi), total 1.680 baris, tanpa duplikat. "
            f"Model bermasalah: {', '.join(problems)}. Periksa mode log atau kelengkapan prediction_log.csv."
        )

    PLOT_DIR.mkdir(parents=True, exist_ok=True)
    names = sorted(log["model"].unique())
    bases = get_baselines(names, args.exact_baseline)

    summary = {
        "period": {"from": str(log["target_time"].min()), "to": str(log["target_time"].max())},
        "models": {},
    }
    daily_by_model = {}

    for name in names:
        d = log[log["model"] == name].copy()
        base = bases[name]

        # RMSE per hari (pooled semua lokasi) + rolling 7 hari (dihitung dari MSE gabungan)
        d["day"] = d["target_time"].dt.floor("D")
        d["se"] = (d["actual"] - d["predicted"]) ** 2
        g = d.groupby("day")["se"].agg(["sum", "count"])
        daily = pd.DataFrame({"rmse": np.sqrt(g["sum"] / g["count"]), "n": g["count"]})
        roll = g["sum"].rolling(7, min_periods=3).sum() / g["count"].rolling(7, min_periods=3).sum()
        daily["rmse_7d"] = np.sqrt(roll)
        daily["baseline"] = base["rmse"]
        daily["gap"] = daily["rmse"] - base["rmse"]
        daily.index.name = "date"
        daily_by_model[name] = daily

        weekly = d.groupby(d["target_time"].dt.to_period("W").dt.start_time)["se"].agg(["mean", "count"])
        weekly = pd.DataFrame({"rmse": np.sqrt(weekly["mean"]), "n": weekly["count"]})
        weekly["gap"] = weekly["rmse"] - base["rmse"]
        weekly.index.name = "week_start"

        per_loc = d.groupby("location_id")["se"].mean().pipe(np.sqrt).to_frame("rmse")

        m = metrics(d)
        m.update({
            "baseline_rmse": base["rmse"],
            "gap": m["rmse"] - base["rmse"],
            "gap_pct": 100 * (m["rmse"] - base["rmse"]) / base["rmse"],
            "train_end": base["train_end"],
            "baseline_test_period": [base["test_start"], base["test_end"]],
        })
        summary["models"][name] = m

        daily.round(4).to_csv(OUT_DIR / f"{name}_rmse_daily.csv")
        weekly.round(4).to_csv(OUT_DIR / f"{name}_rmse_weekly.csv")
        plot_model(name, d, base, daily, per_loc, PLOT_DIR / f"{name}_evaluation.png")

        print(f"\n== {name}")
        print(f"   n={m['n']:,}  RMSE={m['rmse']:.3f}  MAE={m['mae']:.3f}  R²={m['r2']:.3f}  bias={m['bias']:+.3f}")
        print(f"   baseline RMSE={base['rmse']:.3f}  ->  gap={m['gap']:+.3f} ({m['gap_pct']:+.1f}%)")

    # ---- per lokasi: aktual vs semua model
    loc_dir = PLOT_DIR / "per_lokasi"
    loc_dir.mkdir(parents=True, exist_ok=True)
    log["se"] = (log["actual"] - log["predicted"]) ** 2
    table = log.groupby(["location_id", "model"])["se"].mean().pipe(np.sqrt).unstack("model")
    table.index.name = "location_id"
    table.insert(0, "location_name", [LOC_NAMES.get(int(i), str(i)) for i in table.index])
    table.round(4).to_csv(OUT_DIR / "rmse_per_location.csv")
    num = table.drop(columns="location_name")
    for loc in sorted(log["location_id"].unique()):
        plot_location(int(loc), log, bases, args.days,
                      loc_dir / f"lokasi_{int(loc):02d}_{LOC_NAMES.get(int(loc), 'x').replace(' ', '_').replace('.', '')}.png")
    plot_location_rmse_bars(num, bases, PLOT_DIR / "rmse_per_lokasi_perbandingan.png")
    print("\nRMSE per lokasi:")
    print(table.round(3).to_string())

    if len(names) > 1:
        plot_compare(daily_by_model, bases, PLOT_DIR / "compare_rmse_rolling.png")

    (OUT_DIR / "summary.json").write_text(json.dumps(summary, indent=2))
    print(f"\nRingkasan : {OUT_DIR / 'summary.json'}")
    print(f"Plot      : {PLOT_DIR}")


if __name__ == "__main__":
    main()