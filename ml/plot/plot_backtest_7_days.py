from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import pandas as pd

ML_DIR = Path(__file__).resolve().parents[1]

CSV_PATH = ML_DIR / "results" / "experiment" / "frozen_model_predictions.csv"
OUTPUT_DIR = ML_DIR / "results" / "experiment" / "plots_7_hari_per_lokasi"

START_TIME = pd.Timestamp("2026-11-02 00:00:00")
END_TIME_EXCLUSIVE = pd.Timestamp("2026-11-09 00:00:00")

TIME_COL = "target_time"
LOCATION_COL = "location_id"
ACTUAL_COL = "actual_no2"
SVR_COL = "predicted_svr"
XGB_COL = "predicted_xgboost"

LOCATION_NAMES = {
    1: "Jakarta Timur",
    2: "Kepulauan Seribu",
    3: "Bekasi",
    4: "Bogor",
    5: "Sukabumi",
    6: "Tangerang",
    7: "Banten Utara",
    8: "Bekasi Timur",
    9: "Karawang",
    10: "Purwakarta",
}

EXPECTED_HOURS = 7 * 24
EXPECTED_LOCATIONS = set(LOCATION_NAMES.keys())


def load_data():
    if not CSV_PATH.exists():
        raise FileNotFoundError(
            f"File hasil backtest tidak ditemukan:\n{CSV_PATH}\n\n"
            "Jalankan terlebih dahulu:\n"
            "python ml/experiment/backtest_frozen_models_2-8_nov_2026.py"
        )

    df = pd.read_csv(CSV_PATH)

    required_columns = {
        TIME_COL, LOCATION_COL, ACTUAL_COL, SVR_COL, XGB_COL
    }
    missing = required_columns - set(df.columns)

    if missing:
        raise ValueError(
            f"Kolom berikut tidak ditemukan dalam CSV: {sorted(missing)}\n"
            f"Kolom yang tersedia: {df.columns.tolist()}"
        )

    df[TIME_COL] = pd.to_datetime(df[TIME_COL], errors="coerce")

    for col in [LOCATION_COL, ACTUAL_COL, SVR_COL, XGB_COL]:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    df = df.dropna(
        subset=[TIME_COL, LOCATION_COL, ACTUAL_COL, SVR_COL, XGB_COL]
    ).copy()

    # Hanya ambil 2 November 00:00 sampai 8 November 23:00.
    df = df[
        (df[TIME_COL] >= START_TIME)
        & (df[TIME_COL] < END_TIME_EXCLUSIVE)
    ].copy()

    df[LOCATION_COL] = df[LOCATION_COL].astype(int)
    df = df.sort_values([LOCATION_COL, TIME_COL]).reset_index(drop=True)

    return df


def validate_data(df):
    if df.empty:
        raise ValueError(
            "Tidak ada data pada periode 2–8 November 2026. "
            "Periksa isi frozen_model_predictions.csv dan jalankan ulang backtest "
            "jika file tersebut belum berisi periode yang diminta."
        )

    found_locations = set(df[LOCATION_COL].unique())
    if found_locations != EXPECTED_LOCATIONS:
        raise ValueError(
            f"Lokasi tidak lengkap. Ditemukan: {sorted(found_locations)}; "
            f"diharapkan: {sorted(EXPECTED_LOCATIONS)}."
        )

    expected_times = pd.date_range(
        START_TIME,
        END_TIME_EXCLUSIVE,
        freq="h",
        inclusive="left",
    )

    print("=" * 70)
    print("VALIDASI DATA BACKTEST 2–8 NOVEMBER 2026")
    print("=" * 70)

    for location_id, group in df.groupby(LOCATION_COL):
        group = group.sort_values(TIME_COL)

        duplicate_count = group[TIME_COL].duplicated().sum()
        actual_times = pd.DatetimeIndex(group[TIME_COL])

        missing_times = expected_times.difference(actual_times)
        extra_times = actual_times.difference(expected_times)

        print(
            f"{location_id:02d} - "
            f"{LOCATION_NAMES[location_id]}: "
            f"{len(group)} baris, "
            f"{duplicate_count} duplikat, "
            f"{len(missing_times)} jam hilang"
        )

        if (
            len(group) != EXPECTED_HOURS
            or duplicate_count > 0
            or len(missing_times) > 0
            or len(extra_times) > 0
        ):
            raise ValueError(
                f"Data lokasi {LOCATION_NAMES[location_id]} belum lengkap. "
                f"Diharapkan tepat {EXPECTED_HOURS} jam dari "
                f"{START_TIME} sampai 2026-11-08 23:00, "
                f"tetapi ditemukan {len(group)} baris, "
                f"{duplicate_count} duplikat, dan {len(missing_times)} jam hilang."
            )

    expected_total = EXPECTED_HOURS * len(EXPECTED_LOCATIONS)

    if len(df) != expected_total:
        raise ValueError(
            f"Total data tidak sesuai. Ditemukan {len(df)}, "
            f"diharapkan {expected_total} baris."
        )

    print("-" * 70)
    print(f"Total data valid : {len(df):,} baris")
    print(f"Jumlah lokasi    : {len(found_locations)}")
    print(f"Data per lokasi  : {EXPECTED_HOURS} jam")
    print(f"Periode          : {START_TIME} sampai 2026-11-08 23:00")
    print("=" * 70)


def create_location_graphs(df):
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    for location_id in sorted(EXPECTED_LOCATIONS):
        data = (
            df[df[LOCATION_COL] == location_id]
            .sort_values(TIME_COL)
            .copy()
        )

        location_name = LOCATION_NAMES[location_id]

        fig, ax = plt.subplots(figsize=(30, 14))

        ax.plot(
            data[TIME_COL],
            data[ACTUAL_COL],
            label="Aktual Open-Meteo",
            color="#222222",
            linewidth=3.0,
            alpha=0.95,
        )

        ax.plot(
            data[TIME_COL],
            data[SVR_COL],
            label="Prediksi SVR",
            color="#007f7b",
            linewidth=2.8,
            alpha=0.95,
        )

        ax.plot(
            data[TIME_COL],
            data[XGB_COL],
            label="Prediksi XGBoost",
            color="#d97706",
            linewidth=2.8,
            alpha=0.95,
        )

        # Judul grafik
        title = (
            f"Perbandingan Aktual dan Prediksi Konsentrasi NO₂\n"
            f"{location_name} | 2–8 November 2026 (168 Jam)"
        )

        fig.text(
            0.045,
            0.965,
            title,
            fontsize=40,
            fontweight="bold",
            ha="left",
            va="top",
        )

        # Legend di luar area grafik, sebelah kanan judul
        handles, labels = ax.get_legend_handles_labels()

        fig.legend(
            handles,
            labels,
            loc="upper right",
            bbox_to_anchor=(0.97, 0.965),
            frameon=True,
            fontsize=30,
            framealpha=0.95,
            borderpad=1.3,
            labelspacing=1.1,
            handlelength=3.0,
            handletextpad=1.0,
            edgecolor="#cccccc",
        )

        # Label sumbu X dan Y.
        ax.set_xlabel(
            "Waktu",
            fontsize=36,
            fontweight="bold",
            labelpad=20,
        )

        ax.set_ylabel(
            "Konsentrasi NO₂ (µg/m³)",
            fontsize=36,
            fontweight="bold",
            labelpad=22,
        )

        # Tampilkan tanggal dan jam agar rentang tujuh hari terbaca.
        ax.set_xlim(
            START_TIME,
            END_TIME_EXCLUSIVE - pd.Timedelta(hours=1),
        )

        ax.xaxis.set_major_locator(
            mdates.HourLocator(interval=12)
        )

        ax.xaxis.set_major_formatter(
            mdates.DateFormatter("%d Nov\n%H:%M")
        )

        ax.grid(
            True,
            linestyle="--",
            linewidth=0.9,
            alpha=0.35,
        )

        # Angka pada sumbu X dan Y
        ax.tick_params(
            axis="both",
            labelsize=30,
            width=2.2,
            length=11,
            pad=14,
        )

        # Tanggal dan jam
        ax.tick_params(
            axis="x",
            labelrotation=0,
            labelsize=26,
            pad=14,
        )

        ax.margins(x=0.005)

        # Sisakan ruang untuk judul dan legend
        fig.tight_layout(
            rect=[0.055, 0.07, 0.98, 0.72]
        )

        output_file = (
            OUTPUT_DIR / f"grafik_{location_id:02d}_{location_name.replace(' ', '_')}.png"
        )

        fig.savefig(
            output_file,
            dpi=300,
            bbox_inches="tight",
            pad_inches=0.5,
        )

        plt.close(fig)

        print(
            f"Grafik dibuat: {output_file.name} "
            f"({len(data)} titik per garis)"
        )


def main():
    print("Membaca hasil backtest frozen model...")
    df = load_data()

    validate_data(df)
    create_location_graphs(df)

    print("\nSELESAI")
    print(f"10 grafik tersimpan di:\n{OUTPUT_DIR}")
    print(
        "\nCatatan: nilai aktual merupakan arsip referensi Open-Meteo, "
        "bukan otomatis pengukuran sensor DLH."
    )


if __name__ == "__main__":
    main()
