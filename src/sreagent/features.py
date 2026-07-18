from __future__ import annotations

import numpy as np
import pandas as pd


NON_METRIC_COLUMNS = {"timestamp", "host", "availability", "label"}


def _rolling(series: pd.Series, window: int, statistic: str) -> pd.Series:
    minimum = min(3, window)
    rolling = series.rolling(window=window, min_periods=minimum)
    return getattr(rolling, statistic)()


def build_features(table: pd.DataFrame) -> tuple[pd.DataFrame, list[str]]:
    required = {"timestamp", "host"}
    missing = required.difference(table.columns)
    if missing:
        raise ValueError(f"Feature input is missing columns: {sorted(missing)}")

    result = table.copy().sort_values(["host", "timestamp"]).reset_index(drop=True)
    metric_columns = [
        column
        for column in result.columns
        if column not in NON_METRIC_COLUMNS and pd.api.types.is_numeric_dtype(result[column])
    ]
    if not metric_columns:
        raise ValueError("No numeric telemetry metrics are available for feature engineering")

    feature_columns: list[str] = []
    for metric in metric_columns:
        values = pd.to_numeric(result[metric], errors="coerce")
        grouped = values.groupby(result["host"], sort=False)

        current = f"{metric}_current"
        result[current] = values
        feature_columns.append(current)

        if (values.dropna() >= 0).all():
            log_column = f"{metric}_log1p"
            result[log_column] = np.log1p(values)
            feature_columns.append(log_column)

        for lag in (1, 5):
            lag_column = f"{metric}_lag_{lag}m"
            result[lag_column] = grouped.shift(lag)
            feature_columns.append(lag_column)

        for lag in (1, 5):
            delta_column = f"{metric}_delta_{lag}m"
            result[delta_column] = values - grouped.shift(lag)
            feature_columns.append(delta_column)

        slope_column = f"{metric}_slope_5m"
        result[slope_column] = (values - grouped.shift(5)) / 5.0
        feature_columns.append(slope_column)

        for window in (5, 15):
            for statistic in ("mean", "max", "std"):
                column = f"{metric}_{statistic}_{window}m"
                result[column] = grouped.transform(
                    lambda series, w=window, stat=statistic: _rolling(series, w, stat)
                )
                feature_columns.append(column)

        baseline = grouped.transform(
            lambda series: series.shift(1).rolling(15, min_periods=3).median()
        )
        ratio_column = f"{metric}_vs_baseline"
        result[ratio_column] = values / baseline.replace(0, np.nan)
        feature_columns.append(ratio_column)

        missing_column = f"{metric}_missing"
        result[missing_column] = values.isna().astype("int8")
        feature_columns.append(missing_column)

    result[feature_columns] = result[feature_columns].replace([np.inf, -np.inf], np.nan)
    return result, feature_columns

