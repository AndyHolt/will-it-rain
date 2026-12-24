"""Feature building for will-it-rain.

The single source of truth for feature construction on the Python side. The
serving backend is Go and rebuilds these features in ``internal/features``, so
the drift that would silently break predictions is now cross-language.
``golden_fixtures/`` is what pins the two together: it computes expected
outputs through this module for the Go tests to assert against.
"""

from collections.abc import Callable, Sequence
from enum import IntEnum

import pandas as pd

DEFAULT_LAG_HOURS: tuple[int, ...] = (1, 2, 3)


class FeatureSchema(IntEnum):
    """Stable on-disk schema IDs; names describe how each vector is assembled."""

    ROW_SHIFTED_ANCHOR_LAGS = 1
    UTC_HOURLY_FULL_WINDOW = 2


# Open-Meteo Forecast / Historical Forecast hourly semantics: temperature and
# other non-totals describe the instant stamped H; precipitation/rain/showers
# stamped H are totals for (H-1h, H]. At T=10:00 the outcome [10:00,14:00)
# therefore uses instantaneous leads 11–13 and total leads 11–14. The
# unsuffixed total at 10:00 is past context (09:00,10:00].
_TOTAL_VARIABLES = frozenset({"precipitation", "rain", "showers"})
_INSTANT_VARIABLES = frozenset(
    {
        "temperature_2m",
        "relative_humidity_2m",
        "apparent_temperature",
        "cloud_cover",
        "wind_speed_10m",
        "wind_direction_10m",
    }
)


def build_row_shifted_anchor_features(
    forecast: pd.DataFrame,
    lag_hours: Sequence[int] = DEFAULT_LAG_HOURS,
) -> pd.DataFrame:
    """Legacy row-shift builder. Do not grid/reinterpret gaps in v1 bundles.

    Caller drops sparse columns first. Order is originals, each lag's columns
    in original order, then hour_of_day and month.
    """
    index = forecast.index
    if not isinstance(index, pd.DatetimeIndex):
        raise TypeError("forecast must have a DatetimeIndex.")
    features = forecast.copy()
    for lag in lag_hours:
        lagged = forecast.shift(lag).add_suffix(f"__lag{lag}h")
        features = features.join(lagged)
    # `DatetimeIndex.hour` / `.month` exist at runtime but aren't in
    # pandas-stubs. Going via `to_series().dt` uses the typed Series accessor.
    timestamps = index.to_series()
    features["hour_of_day"] = timestamps.dt.hour
    features["month"] = timestamps.dt.month
    return features


def canonical_utc_index(index: pd.Index) -> pd.DatetimeIndex:
    """Use one UTC timezone representation and nanosecond unit for joins/comparison.

    Parquet and upstream APIs can produce different datetime units and UTC
    tzinfo implementations for the same hours. Combining those indexes can
    fall back to an object index, which fails exact index comparisons.
    """
    if not isinstance(index, pd.DatetimeIndex) or index.tz is None or str(index.tz) != "UTC":
        raise ValueError("Expected a timezone-aware UTC DatetimeIndex.")
    return index.tz_convert("UTC").as_unit("ns")


def _utc_hourly_index(forecast: pd.DataFrame) -> pd.DatetimeIndex:
    index = forecast.index
    if not isinstance(index, pd.DatetimeIndex):
        raise TypeError("forecast must have a DatetimeIndex.")
    if index.tz is None or str(index.tz) != "UTC":
        raise ValueError("v2 forecast index must be timezone-aware UTC.")
    if index.hasnans or not index.is_monotonic_increasing or not index.is_unique:
        raise ValueError("v2 forecast index must be sorted, unique and non-null.")
    timestamps = index.to_series()
    if (timestamps != timestamps.dt.floor("h")).any():
        raise ValueError("v2 forecast timestamps must be exact UTC hours.")
    return index


def build_utc_hourly_full_window_features(
    forecast: pd.DataFrame,
    lag_hours: Sequence[int] = DEFAULT_LAG_HOURS,
) -> pd.DataFrame:
    """Build full-window features on exact UTC hours, returning *fetched* anchors.

    Insert missing hours as NaN for lookups only. Never fill a missing value or
    make an inserted hour a training anchor. Order: original columns, each lag
    in original-column order, leads 1–3 in original-column order, lead 4 for
    totals only, then hour_of_day and month. Sparse columns are dropped by the
    caller, as for v1 (notably ecmwf_ifs__showers).
    """
    index = _utc_hourly_index(forecast)
    if not index.size:
        raise ValueError("v2 forecast must have at least one timestamp.")
    if len(set(forecast.columns)) != len(forecast.columns):
        raise ValueError("v2 forecast columns must be unique.")
    for col in forecast.columns:
        if not isinstance(col, str) or "__" not in col:
            raise ValueError(f"Invalid v2 forecast column: {col!r}.")
        model_name, variable = col.split("__", 1)
        if not model_name or variable not in _TOTAL_VARIABLES | _INSTANT_VARIABLES:
            raise ValueError(f"Unknown v2 forecast variable: {col!r}.")
    if any(type(lag) is not int or lag <= 0 for lag in lag_hours) or len(set(lag_hours)) != len(
        lag_hours
    ):
        raise ValueError("v2 lag_hours must be distinct positive integers.")

    grid = forecast.reindex(pd.date_range(index[0], index[-1], freq="1h", tz="UTC"))
    parts = [grid]
    for lag in lag_hours:
        parts.append(grid.shift(lag).add_suffix(f"__lag{lag}h"))
    for lead in (1, 2, 3):
        parts.append(grid.shift(-lead).add_suffix(f"__lead{lead}h"))
    totals = [col for col in forecast.columns if col.split("__", 1)[1] in _TOTAL_VARIABLES]
    parts.append(grid[totals].shift(-4).add_suffix("__lead4h"))
    features = pd.concat(parts, axis=1).loc[index].copy()
    if not features.columns.is_unique:
        raise ValueError("v2 feature names collide.")
    timestamps = index.to_series()
    features["hour_of_day"] = timestamps.dt.hour
    features["month"] = timestamps.dt.month
    return features


FeatureBuilder = Callable[[pd.DataFrame, Sequence[int]], pd.DataFrame]
_BUILDERS: dict[FeatureSchema, FeatureBuilder] = {
    FeatureSchema.ROW_SHIFTED_ANCHOR_LAGS: build_row_shifted_anchor_features,
    FeatureSchema.UTC_HOURLY_FULL_WINDOW: build_utc_hourly_full_window_features,
}


def validated_schema_version(schema_version: object) -> int:
    """Validate a persisted ID against the registered builders, without coercion."""
    if not isinstance(schema_version, int) or isinstance(schema_version, bool):
        # Pydantic wraps ValueError as a field error but propagates TypeError.
        raise ValueError(f"Unsupported feature schema version: {schema_version!r}.")  # noqa: TRY004
    try:
        schema = FeatureSchema(schema_version)
        _BUILDERS[schema]
    except (ValueError, KeyError) as exc:
        raise ValueError(f"Unsupported feature schema version: {schema_version!r}.") from exc
    return int(schema)


def feature_builder(schema_version: int) -> FeatureBuilder:
    """Resolve a persisted ID. Register future schema builders in _BUILDERS."""
    return _BUILDERS[FeatureSchema(validated_schema_version(schema_version))]


def build_features(
    forecast: pd.DataFrame,
    lag_hours: Sequence[int] = DEFAULT_LAG_HOURS,
    schema_version: int = FeatureSchema.ROW_SHIFTED_ANCHOR_LAGS,
) -> pd.DataFrame:
    """Dispatch by saved schema ID; absent IDs in old bundles use row-shifted lags."""
    return feature_builder(schema_version)(forecast, lag_hours)
