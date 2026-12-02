"""
Compute the InfluMeter index and MEM activity band probabilities for each
region and forecast horizon, for a given Influcast forecasting week.

Standalone script: reads the ensemble forecast directly from the Influcast
GitHub repository and writes a CSV matching the Influcast dashboard data
schema (model_name, team_name, orizzonte, data_inizio, data_fine, luogo, 
target, p_baseline, p_low, p_medium, p_high, p_very_high, influmeter_index).

Usage:
    python compute_influmeter_index.py <forecasting_week> <output_path>

Example:
    python compute_influmeter_index.py 2026_09 ./output/2026_09_influmeter.csv
"""

import argparse
import sys
from datetime import date, timedelta

import numpy as np
import pandas as pd

ENSEMBLE_URL = "https://raw.githubusercontent.com/Predizioni-Epidemiologiche-Italia/Influcast/refs/heads/main/previsioni/Influcast-Ensemble/{}.csv"

MODEL_NAME = "Ensemble"
TEAM_NAME = "Influcast"
TARGET = "ARI"
HORIZONS = [1, 2, 3, 4]

LEVELS = ["baseline", "low", "medium", "high", "very_high"]
WKS = [0., 20., 40., 60., 80., 100.]

# MEM thresholds, in casi per mille assistiti (same unit as forecasted incidence).
MEM_THRESHOLDS = {
    "2025-2026": {
        "baseline": [0., 7.22],
        "low": [7.22, 13.35],
        "medium": [13.35, 17.43],
        "high": [17.43, 19.61],
        "very_high": [19.61, float("inf")],
    },
    "2026-2027": {
        "baseline": [0., 8.00],
        "low": [8.00, 13.77],
        "medium": [13.77, 17.76],
        "high": [17.76, 19.87],
        "very_high": [19.87, float("inf")],
    },
}

# Theoretical maximum incidence for the InfluMeter index, as a multiple of the
# season's very_high threshold. Values between the very_high threshold and
# the cap are interpolated linearly from 80 to 100; values at or above the cap
# are clipped to 100. Band probabilities keep the open-ended very_high band.
# 1.25 (~25 casi per mille) is about the 90th percentile of weekly incidence
# in the very_high band for Italy and the largest regions, seasons
# 2015-16 to 2025-26 excluding 2020-21 and 2021-22.
INDEX_MAX_RATIO = 1.25

# Full quantile spread published by the ensemble; treated as the entire
# probability mass (0% to 100%) when computing band probabilities.
QUANTILE_MIN = 0.01
QUANTILE_MAX = 0.99


def resolve_season(forecasting_week):
    """
    Resolve the surveillance season from a forecasting week id "YYYY_WW".

    Surveillance seasons start around week 40, so a week number greater
    than 35 is assigned to the season starting that year; otherwise it
    belongs to the season that started the previous year.
    """
    year_str, week_str = forecasting_week.split("_")
    year, week = int(year_str), int(week_str)
    if week > 35:
        return f"{year}-{year + 1}"
    return f"{year - 1}-{year}"


def get_influmeter_index(value, thresholds, index_max):
    """
    Map an incidence value to the InfluMeter index (0-100) and MEM level,
    via piecewise-linear interpolation within the matching MEM band.

    The open-ended very_high band is interpolated up to `index_max`
    (theoretical maximum incidence); values beyond it are clipped to 100.
    """
    for idx, level in enumerate(LEVELS):
        lo, hi = thresholds[level]
        if value >= lo and value < hi:
            if np.isinf(hi):
                if index_max <= lo:
                    raise ValueError(
                        f"index_max ({index_max}) must exceed the {level} threshold ({lo})"
                    )
                hi = index_max
            frac = min((value - lo) / (hi - lo), 1.0)
            index = WKS[idx] + (WKS[idx + 1] - WKS[idx]) * frac
            return index, level
    # value below the lowest threshold's lower bound (shouldn't happen, lo=0)
    return WKS[0], LEVELS[0]


def compute_band_probabilities(quantiles, values, thresholds):
    """
    Compute the probability (%) of the true value falling in each MEM band,
    from a set of predictive quantiles.

    The quantile spread [QUANTILE_MIN, QUANTILE_MAX] is rescaled to
    represent the full [0, 1] probability mass, with no further tail
    adjustment.
    """
    quantiles = np.asarray(quantiles, dtype=float)
    values = np.asarray(values, dtype=float)

    mask = (quantiles >= QUANTILE_MIN) & (quantiles <= QUANTILE_MAX)
    quantiles, values = quantiles[mask], values[mask]

    order = np.argsort(quantiles)
    quantiles, values = quantiles[order], values[order]

    cdf = (quantiles - QUANTILE_MIN) / (QUANTILE_MAX - QUANTILE_MIN)

    def F(x):
        if np.isinf(x):
            return 1.0
        return float(np.interp(x, values, cdf, left=0.0, right=1.0))

    probs = {}
    for level in LEVELS:
        lo, hi = thresholds[level]
        probs[level] = max(0.0, (F(hi) - F(lo)) * 100)

    total = sum(probs.values())
    if total > 0:
        probs = {level: p * 100 / total for level, p in probs.items()}
    return probs


def target_week_dates(year, week, horizon):
    """
    Compute the start (Monday) and end (Sunday) dates of the target week,
    i.e. `horizon` ISO weeks after the forecasting round's issue week.
    """
    issue_monday = date.fromisocalendar(year, week, 1)
    target_monday = issue_monday + timedelta(weeks=horizon)
    target_sunday = target_monday + timedelta(days=6)
    return target_monday.isoformat(), target_sunday.isoformat()


def fetch_ensemble(forecasting_week):
    url = ENSEMBLE_URL.format(forecasting_week)
    try:
        return pd.read_csv(url)
    except Exception as exc:
        raise RuntimeError(
            f"Could not load ensemble forecast for round '{forecasting_week}' from {url}: {exc}"
        ) from exc


def compute_influmeter(forecasting_week, ensemble_path=None):
    season = resolve_season(forecasting_week)
    if season not in MEM_THRESHOLDS:
        raise ValueError(
            f"No MEM thresholds defined for season '{season}' "
            f"(resolved from forecasting week '{forecasting_week}'). "
            f"Available seasons: {list(MEM_THRESHOLDS.keys())}"
        )
    thresholds = MEM_THRESHOLDS[season]
    index_max = INDEX_MAX_RATIO * thresholds["very_high"][0]

    # Automatic runs use the exact CSV attested by the source weekly run.
    # Existing manual calls retain the original remote-fetch behavior.
    df = pd.read_csv(ensemble_path) if ensemble_path else fetch_ensemble(forecasting_week)
    df = df[
        (df["target"] == TARGET)
        & (df["tipo_valore"] == "quantile")
        & (df["orizzonte"].isin(HORIZONS))
    ]

    rows = []
    for (location, horizon), group in df.groupby(["luogo", "orizzonte"]):
        year = int(group["anno"].iloc[0])
        week = int(group["settimana"].iloc[0])
        start_date, end_date = target_week_dates(year, week, int(horizon))

        median_rows = group[group["id_valore"] == 0.5]
        if median_rows.empty:
            continue
        median_value = median_rows["valore"].iloc[0]
        influmeter_index, _ = get_influmeter_index(median_value, thresholds, index_max)

        probs = compute_band_probabilities(
            group["id_valore"].values, group["valore"].values, thresholds
        )

        rows.append({
            "model_name": MODEL_NAME,
            "team_name": TEAM_NAME,
            "orizzonte": int(horizon),
            "data_inizio": start_date,
            "data_fine": end_date,
            "luogo": location,
            "target": TARGET,
            "p_baseline": round(probs["baseline"], 2),
            "p_low": round(probs["low"], 2),
            "p_medium": round(probs["medium"], 2),
            "p_high": round(probs["high"], 2),
            "p_very_high": round(probs["very_high"], 2),
            "influmeter_index": round(influmeter_index, 2),
        })

    result = pd.DataFrame(rows, columns=[
        "model_name", "team_name", "orizzonte", "data_inizio", "data_fine", "luogo",
        "target", "p_baseline", "p_low", "p_medium", "p_high",
        "p_very_high", "influmeter_index",
    ])
    result.sort_values(by=["luogo", "orizzonte"], inplace=True)
    result.reset_index(drop=True, inplace=True)
    return result


def main():
    parser = argparse.ArgumentParser(
        description="Compute the InfluMeter index and MEM band probabilities for a forecasting round."
    )
    parser.add_argument("forecasting_week", help="Forecasting round id, e.g. 2026_09")
    parser.add_argument("output_path", help="Path to write the output CSV to")
    parser.add_argument("--ensemble-path", help="Use an already verified local ensemble CSV")
    args = parser.parse_args()

    try:
        df = compute_influmeter(args.forecasting_week, ensemble_path=args.ensemble_path)
    except (RuntimeError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)

    df.to_csv(args.output_path, index=False)
    print(f"Wrote {len(df)} rows to {args.output_path}")


if __name__ == "__main__":
    main()
