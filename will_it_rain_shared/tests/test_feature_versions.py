"""Pinned hourly-window contract; the production pipeline switch is a later PR."""

import json
from pathlib import Path
from typing import cast

import lightgbm as lgb
import numpy as np
import pandas as pd
import pytest
from pydantic import ValidationError
from sklearn.isotonic import IsotonicRegression

from will_it_rain_shared.features import (
    _BUILDERS,
    FeatureSchema,
    build_features,
    build_row_shifted_anchor_features,
)
from will_it_rain_shared.predict import TrainedModel, predict_from_model


def test_every_feature_schema_has_exactly_one_registered_builder():
    assert set(_BUILDERS) == set(FeatureSchema)


def test_synthetic_vector_matches_go_fixture():
    fixture = json.loads(
        (
            Path(__file__).resolve().parents[2] / "backend/testdata/full_window_synthetic.json"
        ).read_text()
    )
    forecast = pd.DataFrame(
        fixture["forecast"]["columns"],
        index=pd.to_datetime(fixture["forecast"]["times_utc"], utc=True),
    )
    trimmed = forecast.drop(columns=fixture["sparse_columns"])
    features = build_features(trimmed, fixture["lag_hours"], fixture["schema_version"])
    assert list(features.columns) == fixture["feature_cols"]
    actual = features.loc[pd.Timestamp(fixture["anchor_utc"])].to_numpy(dtype=float)
    expected = np.array([np.nan if v is None else v for v in fixture["feature_vector"]])
    np.testing.assert_allclose(actual, expected, rtol=0, atol=0)


def _forecast() -> pd.DataFrame:
    index = pd.date_range("2026-01-01 07:00", periods=8, freq="h", tz="UTC")
    return pd.DataFrame(
        {
            "ukmo__temperature_2m": np.arange(7.0, 15.0),
            "ukmo__precipitation": np.arange(8, dtype=float) / 10,
            "ukmo__rain": [np.nan, 0, 0, 0, 0, 0, 0, 0],
            "ecmwf_ifs__showers": [np.nan] * 8,
        },
        index=index,
    )


def test_window_endpoints_order_and_sparse_columns():
    forecast = _forecast().drop(columns="ecmwf_ifs__showers")
    features = build_features(forecast, schema_version=FeatureSchema.UTC_HOURLY_FULL_WINDOW)
    anchor = pd.Timestamp("2026-01-01 10:00", tz="UTC")
    assert list(features.columns) == (
        list(forecast.columns)
        + [f"{col}__lag{lag}h" for lag in (1, 2, 3) for col in forecast.columns]
        + [f"{col}__lead{lead}h" for lead in (1, 2, 3) for col in forecast.columns]
        + ["ukmo__precipitation__lead4h", "ukmo__rain__lead4h", "hour_of_day", "month"]
    )
    row = features.loc[anchor]
    assert row["ukmo__precipitation"] == 0.3  # (09:00, 10:00] is past context
    assert row["ukmo__temperature_2m__lead3h"] == 13
    assert row["ukmo__precipitation__lead4h"] == 0.7  # (13:00, 14:00]
    assert row["ukmo__temperature_2m__lag3h"] == 7
    assert not any("showers" in col for col in features.columns)
    assert not any("temperature_2m__lead4h" in col for col in features.columns)


def test_gaps_nulls_and_uncovered_future_are_nan_without_new_anchors():
    forecast = _forecast().drop(pd.Timestamp("2026-01-01 11:00", tz="UTC"))
    forecast.loc[pd.Timestamp("2026-01-01 12:00", tz="UTC"), "ukmo__rain"] = np.nan
    features = build_features(forecast, schema_version=2)
    anchor = pd.Timestamp("2026-01-01 10:00", tz="UTC")
    assert features.index.equals(forecast.index)
    assert pd.isna(features.loc[anchor, "ukmo__temperature_2m__lead1h"])
    assert features.loc[anchor, "ukmo__temperature_2m__lead2h"] == 12
    assert pd.isna(features.loc[anchor, "ukmo__rain__lead2h"])
    assert pd.isna(features.loc[pd.Timestamp("2026-01-01 14:00", tz="UTC"), "ukmo__rain__lead4h"])
    # v1 is still *row based* on the original input, even with a missing hour.
    assert build_features(forecast).loc[anchor, "ukmo__temperature_2m__lag1h"] == 9
    assert (
        build_features(forecast).loc[
            pd.Timestamp("2026-01-01 12:00", tz="UTC"), "ukmo__temperature_2m__lag1h"
        ]
        == 10
    )


@pytest.mark.parametrize(
    "index",
    [
        pd.date_range("2026-01-01", periods=2, freq="h"),
        pd.date_range("2026-01-01", periods=2, freq="h", tz="Europe/London"),
        pd.DatetimeIndex(["2026-01-01 10:00Z", "2026-01-01 10:00Z"]),
        pd.DatetimeIndex(["2026-01-01 11:00Z", "2026-01-01 10:00Z"]),
        pd.DatetimeIndex(["2026-01-01 10:30Z", "2026-01-01 11:30Z"]),
    ],
)
def test_v2_rejects_invalid_timestamps(index):
    with pytest.raises(ValueError):
        build_features(pd.DataFrame({"ukmo__rain": [0.0, 1.0]}, index=index), schema_version=2)


def test_rejects_unknown_schema_and_invalid_variables():
    with pytest.raises(ValueError, match="Unsupported"):
        build_features(_forecast(), schema_version=3)
    with pytest.raises(ValueError, match="Unknown"):
        build_features(
            _forecast().rename(columns={"ukmo__rain": "ukmo__mystery"}), schema_version=2
        )


@pytest.mark.parametrize("schema_version", [True, "1", 1.0])
def test_bundle_does_not_coerce_schema_version(schema_version):
    with pytest.raises(ValidationError, match="Unsupported feature schema version"):
        TrainedModel.model_validate({"schema_version": schema_version})


def test_v1_bundle_without_discriminator_predicts_unchanged():
    forecast = _forecast()
    trimmed = forecast.drop(columns="ecmwf_ifs__showers")
    features = build_row_shifted_anchor_features(trimmed)
    # A deterministic fitted estimator is needed to check the inference path,
    # not just feature names. This also checks the legacy metadata default.
    classifier = lgb.LGBMClassifier(n_estimators=3, min_child_samples=1, verbosity=-1)
    X = features.fillna(0).iloc[:8]
    classifier.fit(X, np.array([0, 1] * 4))
    calibrator = IsotonicRegression(out_of_bounds="clip").fit([0.0, 1.0], [0.0, 1.0])
    bundle = TrainedModel.model_validate(
        {
            "model": classifier,
            "calibrator": calibrator,
            "threshold": 0.5,
            "feature_cols": list(features.columns),
            "lag_hours": [1, 2, 3],
            "sparse_columns": ["ecmwf_ifs__showers"],
        }
    )
    anchor = forecast.index[3]
    prediction = predict_from_model(bundle, forecast, anchor)
    probabilities = cast(np.ndarray, classifier.predict_proba(features.loc[[anchor]]))
    expected_raw = float(probabilities[0, 1])
    assert bundle.schema_version == FeatureSchema.ROW_SHIFTED_ANCHOR_LAGS
    assert prediction.raw_prob == pytest.approx(expected_raw)
    assert prediction.calibrated_prob == pytest.approx(calibrator.transform([expected_raw])[0])

    v2_features = build_features(trimmed, schema_version=2)
    v2_classifier = lgb.LGBMClassifier(n_estimators=3, min_child_samples=1, verbosity=-1)
    v2_classifier.fit(v2_features.fillna(0), np.array([0, 1] * 4))
    v2 = bundle.model_copy(
        update={
            "model": v2_classifier,
            "schema_version": 2,
            "feature_cols": list(v2_features.columns),
        }
    )
    assert predict_from_model(v2, forecast, anchor).anchor_utc == anchor
    with pytest.raises(ValueError, match="ordered feature columns"):
        predict_from_model(
            bundle.model_copy(update={"feature_cols": bundle.feature_cols[::-1]}), forecast, anchor
        )
    with pytest.raises(ValidationError, match="Unsupported"):
        TrainedModel.model_validate({**bundle.model_dump(), "schema_version": 3})
