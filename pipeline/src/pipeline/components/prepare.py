"""Join forecast + observations, label, build features, split train/val/test."""

from collections.abc import Sequence
from dataclasses import dataclass

import pandas as pd

from will_it_rain_shared.features import (
    DEFAULT_LAG_HOURS,
    FeatureSchema,
    build_features,
    canonical_utc_index,
)
from will_it_rain_shared.predict import PREDICTION_WINDOW_HOURS

DEFAULT_SPARSE_COLUMNS: tuple[str, ...] = ("ecmwf_ifs__showers",)


@dataclass(frozen=True)
class PreparedData:
    train: pd.DataFrame
    val: pd.DataFrame
    test: pd.DataFrame
    feature_cols: list[str]
    lag_hours: Sequence[int]
    sparse_columns: Sequence[str]
    schema_version: int


def parse_cutoff(cutoff: str | pd.Timestamp) -> pd.Timestamp:
    """Require an exclusive UTC midnight, shared across all pipeline tasks."""
    timestamp = pd.Timestamp(cutoff)
    if (
        pd.isna(timestamp)
        or timestamp.tz is None
        or str(timestamp.tz) != "UTC"
        or timestamp != timestamp.floor("D")
    ):
        raise ValueError("cutoff must be a UTC midnight.")
    assert isinstance(timestamp, pd.Timestamp)
    return timestamp


def build_labels(
    observations: pd.DataFrame,
    window_hours: int = PREDICTION_WINDOW_HOURS,
    rain_threshold_mm: float = 0.1,
) -> pd.DataFrame:
    """Require all eight exact half-hour readings for each four-hour label.

    COSMOS readings are indexed by half-hour *start*, unlike Open-Meteo's
    end-stamped hourly rainfall totals. A window is rainy if any one of its
    complete hourly totals reaches the threshold.
    """
    if window_hours < 1:
        raise ValueError("window_hours must be positive.")
    index = observations.index
    if not isinstance(index, pd.DatetimeIndex):
        raise TypeError("observations must have a DatetimeIndex.")
    if (
        index.tz is None
        or str(index.tz) != "UTC"
        or index.hasnans
        or not index.is_unique
        or not index.is_monotonic_increasing
        or (index.to_series() != index.to_series().dt.floor("30min")).any()
    ):
        raise ValueError("observations must have sorted, unique, exact UTC half-hour timestamps.")
    if index.empty:
        return pd.DataFrame(columns=["max_hourly_mm", "will_rain"], index=index)

    # Reindexing makes missing half-hours explicit. min_count=2 prevents an
    # absent or null reading from becoming a dry hour.
    grid = observations["pluvio"].reindex(
        pd.date_range(
            index[0].floor("h"), index[-1].floor("h") + pd.Timedelta(minutes=30), freq="30min"
        )
    )
    hourly = grid.resample("1h").sum(min_count=2)
    forward_max = pd.concat([hourly.shift(-i) for i in range(window_hours)], axis=1).max(
        axis=1, skipna=False
    )
    complete = forward_max.dropna()
    return pd.DataFrame({"max_hourly_mm": complete, "will_rain": complete >= rain_threshold_mm})


def prepare(
    forecast: pd.DataFrame,
    observations: pd.DataFrame,
    sparse_columns: Sequence[str] = DEFAULT_SPARSE_COLUMNS,
    lag_hours: Sequence[int] = DEFAULT_LAG_HOURS,
    train_frac: float = 0.60,
    val_frac: float = 0.20,
    window_hours: int = PREDICTION_WINDOW_HOURS,
    rain_threshold_mm: float = 0.1,
    *,
    cutoff: str | pd.Timestamp,
) -> PreparedData:
    """Split shared eligible anchors by position, then purge overlapping windows.

    Sparse forecast columns are removed before feature construction. Other
    missing forecast values remain NaN (LightGBM handles them); only incomplete
    *observation labels* disqualify an anchor. Split boundaries are never moved
    after purging, so no target or lead crosses into the following fold.
    """
    end = parse_cutoff(cutoff)
    if not 0 < train_frac < 1 or not 0 < val_frac < 1 or train_frac + val_frac >= 1:
        raise ValueError("train_frac and val_frac must leave a nonempty test fraction.")
    if window_hours != PREDICTION_WINDOW_HOURS:
        raise ValueError("v2 features require a four-hour prediction window.")
    # Validate the entire fetched index before filtering; do not silently
    # accept malformed/duplicate timestamps beyond the cutoff.
    from will_it_rain_shared.features import _utc_hourly_index

    _utc_hourly_index(forecast)
    forecast = forecast.loc[forecast.index <= end].copy()
    forecast.index = canonical_utc_index(forecast.index)
    # No post-cutoff station reading can contribute to a label.
    observations = observations.loc[observations.index < end]
    labels = build_labels(observations, window_hours, rain_threshold_mm)
    labels.index = canonical_utc_index(labels.index)
    trimmed = forecast.drop(columns=[c for c in sparse_columns if c in forecast.columns])
    features = build_features(trimmed, lag_hours, FeatureSchema.UTC_HOURLY_FULL_WINDOW)
    dataset = features.join(labels["will_rain"], how="inner")
    dataset = dataset.loc[dataset.index + pd.Timedelta(hours=window_hours) <= end]

    n = len(dataset)
    train_end = int(n * train_frac)
    val_end = int(n * (train_frac + val_frac))
    train = dataset.iloc[:train_end]
    val = dataset.iloc[train_end:val_end]
    test = dataset.iloc[val_end:]
    duration = pd.Timedelta(hours=window_hours)
    if not val.empty:
        train = train.loc[train.index + duration <= val.index[0]]
    if not test.empty:
        val = val.loc[val.index + duration <= test.index[0]]
    for name, fold in (("train", train), ("val", val), ("test", test)):
        if fold.empty or fold["will_rain"].nunique() != 2:
            raise ValueError(f"{name} fold is empty or has only one label class.")

    return PreparedData(
        train=train,
        val=val,
        test=test,
        feature_cols=list(features.columns),
        lag_hours=lag_hours,
        sparse_columns=sparse_columns,
        schema_version=FeatureSchema.UTC_HOURLY_FULL_WINDOW,
    )
