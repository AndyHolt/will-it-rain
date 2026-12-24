"""Production anchor, label and boundary contract on synthetic UTC data."""

import numpy as np
import pandas as pd
import pytest

from pipeline.components.prepare import build_labels, prepare
from will_it_rain_shared.features import build_features

CUTOFF = "2026-01-05T00:00:00Z"


def frames():
    hours = pd.date_range(end=CUTOFF, periods=97, freq="h")
    forecast = pd.DataFrame(
        {
            "ukmo__temperature_2m": np.arange(97, dtype=float),
            "ukmo__precipitation": np.arange(97, dtype=float),
            "ecmwf_ifs__showers": np.full(97, np.nan),
        },
        index=hours,
    )
    halves = pd.date_range(hours[0], CUTOFF, freq="30min", inclusive="left")
    # Four rainy hours every eight hours, so all three folds contain both classes.
    observations = pd.DataFrame(
        {"pluvio": [0.1 if t.hour % 8 == 0 else 0.0 for t in halves]}, index=halves
    )
    return forecast, observations


def test_complete_labels_use_hourly_max_not_four_hour_sum():
    _, observations = frames()
    labels = build_labels(observations)
    t = observations.index[0]
    assert labels.loc[t, "will_rain"]  # 0.1 in an exact hour
    assert not labels.loc[t + pd.Timedelta(hours=1), "will_rain"]
    observations.loc[t + pd.Timedelta(minutes=30), "pluvio"] = np.nan
    assert t not in build_labels(observations).index
    observations = observations.drop(t + pd.Timedelta(hours=2, minutes=30))
    assert t not in build_labels(observations).index


def test_shared_anchors_fixed_boundaries_and_cutoff():
    forecast, observations = frames()
    # Missing forecast hours must not become anchors, but must remain NaN in leads.
    hole = forecast.index[20]
    forecast = forecast.drop(hole)
    forecast.loc[forecast.index[21], "ukmo__temperature_2m"] = np.nan
    # Missing station data removes only the windows that need it.
    missing = observations.index[30]
    observations = observations.drop(missing)
    prepared = prepare(forecast, observations, cutoff=CUTOFF)
    eligible = forecast.index.intersection(build_labels(observations).index)
    eligible = eligible[eligible + pd.Timedelta(hours=4) <= pd.Timestamp(CUTOFF)]
    train_end, val_end = int(len(eligible) * 0.6), int(len(eligible) * 0.8)
    latest_train_anchor = prepared.train.index.max()
    assert isinstance(latest_train_anchor, pd.Timestamp)
    assert latest_train_anchor + pd.Timedelta(hours=4) <= eligible[train_end]
    latest_val_anchor = prepared.val.index.max()
    assert isinstance(latest_val_anchor, pd.Timestamp)
    assert latest_val_anchor + pd.Timedelta(hours=4) <= eligible[val_end]
    assert prepared.test.index.equals(eligible[val_end:])
    latest_test_anchor = prepared.test.index.max()
    assert isinstance(latest_test_anchor, pd.Timestamp)
    assert latest_test_anchor + pd.Timedelta(hours=4) == pd.Timestamp(CUTOFF)
    assert missing not in prepared.train.index
    assert hole not in prepared.train.index
    assert pd.isna(prepared.train.loc[forecast.index[19], "ukmo__temperature_2m__lead1h"])
    assert pd.isna(prepared.train.loc[forecast.index[19], "ukmo__temperature_2m__lead3h"])
    assert prepared.test["will_rain"].equals(
        build_labels(observations).loc[prepared.test.index, "will_rain"]
    )
    assert prepared.feature_cols == list(
        build_features(forecast.drop(columns="ecmwf_ifs__showers"), schema_version=2).columns
    )
    assert "ecmwf_ifs__showers" not in prepared.feature_cols
    assert prepared.test.index.is_unique


def test_cutoff_stamped_total_is_available_but_not_an_anchor():
    forecast, observations = frames()
    prepared = prepare(forecast, observations, cutoff=CUTOFF)
    last = pd.Timestamp(CUTOFF) - pd.Timedelta(hours=4)
    assert (
        prepared.test.loc[last, "ukmo__precipitation__lead4h"]
        == forecast.loc[pd.Timestamp(CUTOFF), "ukmo__precipitation"]
    )
    assert pd.Timestamp(CUTOFF) not in prepared.test.index
    # Missing the end-stamped hour does not invalidate the observation label;
    # its v2 lead is NaN rather than an adjacent forecast hour or zero.
    without_end = prepare(forecast.iloc[:-1], observations, cutoff=CUTOFF)
    assert last in without_end.test.index
    assert pd.isna(without_end.test.loc[last, "ukmo__precipitation__lead4h"])
    # A delayed station excludes only the incomplete tail.
    delayed = observations.iloc[:-2]
    delayed_prepared = prepare(forecast, delayed, cutoff=CUTOFF)
    assert last not in delayed_prepared.test.index
    # Data returned beyond the resolved cutoff cannot create more anchors or
    # change labels; a sparse column absent entirely is also supported.
    extended_forecast = pd.concat(
        [forecast, forecast.iloc[-1:].set_axis([pd.Timestamp(CUTOFF) + pd.Timedelta(hours=1)])]
    )
    extended_observations = pd.concat(
        [observations, pd.DataFrame({"pluvio": [10.0]}, index=[pd.Timestamp(CUTOFF)])]
    )
    bounded = prepare(
        extended_forecast.drop(columns="ecmwf_ifs__showers"),
        extended_observations,
        cutoff=CUTOFF,
    )
    assert bounded.test.index.equals(prepared.test.index)
    assert bounded.test["will_rain"].equals(prepared.test["will_rain"])


@pytest.mark.parametrize("fault", ["empty", "one_class"])
def test_invalid_folds_fail(fault):
    forecast, observations = frames()
    if fault == "empty":
        observations = observations.iloc[:12]
    else:
        observations["pluvio"] = 0.0
    with pytest.raises(ValueError, match="fold is empty or has only one label class"):
        prepare(forecast, observations, cutoff=CUTOFF)


def test_rejects_invalid_cutoff_and_duplicate_forecast_hours():
    forecast, observations = frames()
    with pytest.raises(ValueError, match="UTC midnight"):
        prepare(forecast, observations, cutoff="2026-01-05T01:00:00Z")
    with pytest.raises(ValueError, match="unique"):
        prepare(pd.concat([forecast, forecast.iloc[-1:]]), observations, cutoff=CUTOFF)
