"""Offline head-to-head scoring on one raw forecast artifact and shared labels."""

from typing import cast
from zoneinfo import ZoneInfo

import json

import joblib
import lightgbm as lgb
import numpy as np
import pandas as pd
import pytest
from google.cloud import aiplatform
from sklearn.isotonic import IsotonicRegression

from pipeline.components.evaluate import (
    ChallengerFeatureMismatchError,
    ChampionFeatureMismatchError,
    evaluate,
)
from pipeline.components.prepare import prepare
from pipeline.components.promote import promote
from pipeline.components.train import save_bundle, save_serving_artefacts, train
from will_it_rain_shared.features import build_features
from will_it_rain_shared.predict import TrainedModel

CUTOFF = "2026-01-09T00:00:00Z"


def example(tmp_path, *, mixed_datetime_units=False):
    hours = pd.date_range(end=CUTOFF, periods=193, freq="h")
    if mixed_datetime_units:
        hours = hours.as_unit("ms").tz_convert(ZoneInfo("UTC"))
    forecast = pd.DataFrame(
        {
            "ukmo_uk_deterministic_2km__precipitation": np.arange(len(hours), dtype=float) / 10,
            "ukmo_uk_deterministic_2km__temperature_2m": np.arange(len(hours), dtype=float),
            "ecmwf_ifs__showers": np.full(len(hours), np.nan),
        },
        index=hours,
    )
    # A gap in the raw source proves that v1 must shift rows before selecting
    # the shared anchors, not grid/shift its train/test subset.
    forecast = forecast.drop(hours[170])
    halves = pd.date_range(hours[0], CUTOFF, freq="30min", inclusive="left")
    if mixed_datetime_units:
        halves = halves.as_unit("us").tz_convert(ZoneInfo("UTC"))
    observations = pd.DataFrame(
        {"pluvio": [0.1 if t.hour % 8 == 0 else 0.0 for t in halves]}, index=halves
    )
    artifact = tmp_path / "forecast.parquet"
    forecast.to_parquet(artifact)
    raw = pd.read_parquet(artifact)
    prepared = prepare(raw, observations, cutoff=CUTOFF)
    prepared_artifact = tmp_path / "prepared.joblib"
    joblib.dump(prepared, prepared_artifact)
    return raw, joblib.load(prepared_artifact)


def bundle(raw, prepared, version, threshold):
    trimmed = raw.drop(columns="ecmwf_ifs__showers")
    features = build_features(trimmed, schema_version=version)
    columns = list(features.columns)
    classifier = lgb.LGBMClassifier(n_estimators=4, min_child_samples=1, verbosity=-1)
    classifier.fit(
        features.loc[prepared.train.index].fillna(0), prepared.train["will_rain"].astype(int)
    )
    calibrator = IsotonicRegression(out_of_bounds="clip").fit([0.0, 1.0], [0.0, 1.0])
    return TrainedModel(
        model=classifier,
        calibrator=calibrator,
        threshold=threshold,
        feature_cols=columns,
        lag_hours=[1, 2, 3],
        sparse_columns=["ecmwf_ifs__showers"],
        schema_version=version,
    )


def test_v1_vs_v2_same_anchors_labels_and_original_row_shift(tmp_path):
    raw, prepared = example(tmp_path)
    challenger = bundle(raw, prepared, 2, 0.0)
    champion = bundle(raw, prepared, 1, 2.0)
    v1 = build_features(raw.drop(columns="ecmwf_ifs__showers"))
    after_gap = raw.index[170]
    assert (
        v1.loc[after_gap, "ukmo_uk_deterministic_2km__temperature_2m__lag1h"]
        == raw.loc[raw.index[169], "ukmo_uk_deterministic_2km__temperature_2m"]
    )
    assert after_gap in prepared.test.index
    result = evaluate(prepared, challenger, champion, forecast=raw)
    assert result.n_test_rows == len(prepared.test)
    assert result.test_start == prepared.test.index[0]
    assert result.test_end == prepared.test.index[-1]
    assert result.champion is not None
    assert result.champion.f1 == 0.0
    assert result.challenger.f1 > result.champion.f1 + 0.01
    assert result.challenger.f1 >= result.baselines.persistence.f1
    assert result.challenger.n_rows == result.champion.n_rows == result.n_test_rows
    assert result.challenger.roc is not None
    assert result.champion.roc is not None
    assert result.challenger.roc_auc is not None
    assert result.challenger.brier_score is not None
    assert result.baselines.persistence.n_rows == result.n_test_rows - 4
    assert result.baselines.persistence.roc is None
    assert result.baselines.precipitation_threshold.roc is None


def test_mixed_parquet_and_observation_datetime_units_keep_shared_anchors(tmp_path):
    raw, prepared = example(tmp_path, mixed_datetime_units=True)
    assert raw.index.unit == "ms"
    assert prepared.test.index.dtype == pd.DatetimeTZDtype(unit="ns", tz="UTC")
    assert prepared.test.index.is_unique
    challenger = bundle(raw, prepared, 2, 0.0)
    champion = bundle(raw, prepared, 1, 2.0)
    result = evaluate(prepared, challenger, champion, forecast=raw)
    assert result.n_test_rows == len(prepared.test)
    assert result.champion is not None


def test_v2_vs_v2_champion_win_and_first_run(tmp_path, monkeypatch):
    raw, prepared = example(tmp_path)
    challenger = bundle(raw, prepared, 2, 2.0)
    champion = bundle(raw, prepared, 2, 0.0)
    result = evaluate(prepared, challenger, champion, forecast=raw)
    assert result.champion is not None
    assert result.champion.f1 > result.challenger.f1

    # No GCP calls: assert only the unchanged F1+epsilon/first-run alias policy.
    monkeypatch.setattr("pipeline.components.promote.aiplatform.init", lambda **_: None)

    class Registry:
        def __init__(self):
            self.calls = []

        def add_version_aliases(self, **kwargs):
            self.calls.append(kwargs)

    class Version:
        version_id = "v2"
        versioning_registry = Registry()

    version = Version()
    registry_model = cast(aiplatform.Model, version)
    assert not promote(registry_model, result, project="test", location="test")
    assert version.versioning_registry.calls == []
    win = evaluate(prepared, champion, challenger, forecast=raw)
    assert promote(registry_model, win, project="test", location="test")
    assert len(version.versioning_registry.calls) == 1
    first = evaluate(prepared, champion, forecast=raw)
    assert first.champion is None
    assert promote(registry_model, first, project="test", location="test")
    assert len(version.versioning_registry.calls) == 2


def test_trained_v2_bundle_and_serving_metadata_agree_with_evaluation(tmp_path):
    raw, prepared = example(tmp_path)
    trained = train(prepared, n_estimators=12, early_stopping_rounds=3)
    save_bundle(trained, tmp_path / "bundle.joblib")
    save_serving_artefacts(trained, tmp_path / "serving")
    loaded = TrainedModel.model_validate(joblib.load(tmp_path / "bundle.joblib"))
    serving = json.loads((tmp_path / "serving" / "serving.json").read_text())
    assert prepared.schema_version == loaded.schema_version == serving["schema_version"] == 2
    assert serving["feature_cols"] == loaded.feature_cols == prepared.feature_cols
    assert serving["lag_hours"] == loaded.lag_hours == list(prepared.lag_hours)
    assert serving["sparse_columns"] == loaded.sparse_columns == list(prepared.sparse_columns)
    assert evaluate(prepared, loaded, forecast=raw).n_test_rows == len(prepared.test)


def test_schema_mismatch_unknown_and_inconsistent_source_fail(tmp_path):
    raw, prepared = example(tmp_path)
    challenger = bundle(raw, prepared, 2, 0.5)
    champion = bundle(raw, prepared, 1, 0.5)
    with pytest.raises(ChampionFeatureMismatchError):
        evaluate(
            prepared,
            challenger,
            champion.model_copy(update={"feature_cols": champion.feature_cols[::-1]}),
            forecast=raw,
        )
    with pytest.raises(ChallengerFeatureMismatchError):
        evaluate(
            prepared,
            challenger.model_copy(update={"feature_cols": challenger.feature_cols[::-1]}),
            champion,
            forecast=raw,
        )
    with pytest.raises(ValueError, match="Unsupported"):
        evaluate(
            prepared, challenger, champion.model_copy(update={"schema_version": 99}), forecast=raw
        )
    with pytest.raises(ValueError, match="reconstruct every test anchor"):
        evaluate(prepared, challenger, champion, forecast=raw.drop(prepared.test.index[0]))
    changed = raw.copy()
    changed.loc[prepared.test.index[0], "ukmo_uk_deterministic_2km__temperature_2m"] = -100
    with pytest.raises(ValueError, match="Challenger test matrix differs"):
        evaluate(prepared, challenger, champion, forecast=changed)
    with pytest.raises(ChampionFeatureMismatchError):
        evaluate(
            prepared,
            challenger,
            champion.model_copy(update={"sparse_columns": []}),
            forecast=raw,
        )
    with pytest.raises(ChallengerFeatureMismatchError):
        evaluate(prepared, champion, forecast=raw)  # v1 bundle against v2 PreparedData
