import json
from typing import cast

import lightgbm as lgb
import numpy as np
import pandas as pd
import pytest

from pipeline.components.prepare import PreparedData
from pipeline.components.train import (
    SERVING_METADATA_FILENAME,
    SERVING_MODEL_FILENAME,
    save_serving_artefacts,
    save_training_summary,
    train,
    training_summary,
)
from will_it_rain_shared.predict import PREDICTION_WINDOW_HOURS, TrainedModel

FEATURE_COLS = [
    "best_match__precipitation",
    "best_match__precipitation__lag1h",
    "ecmwf_ifs__temperature_2m",
    "hour_of_day",
]


def _prepared_data() -> PreparedData:
    """A small, deterministic dataset with the shape `prepare` produces.

    The label is a noisy function of precipitation: signal enough for the
    booster to split on, noise enough that the isotonic calibrator fits more
    than one knot. `ecmwf_ifs__temperature_2m` carries NaNs, as the real
    outer merge across two forecast models does.
    """
    rng = np.random.default_rng(0)
    n = 240
    index = pd.date_range("2026-01-01", periods=n, freq="1h", tz="UTC")

    precipitation = rng.gamma(shape=0.5, scale=0.6, size=n)
    temperature = rng.normal(8.0, 3.0, size=n)
    temperature[rng.random(n) < 0.2] = np.nan

    wet = precipitation + rng.normal(0.0, 0.15, size=n) >= 0.3
    dataset = pd.DataFrame(
        {
            "best_match__precipitation": precipitation,
            "best_match__precipitation__lag1h": pd.Series(precipitation, index=index).shift(1),
            "ecmwf_ifs__temperature_2m": temperature,
            # `.dt.hour` via to_series() for the same reason build_features does:
            # `DatetimeIndex.hour` isn't in pandas-stubs.
            "hour_of_day": index.to_series().dt.hour,
            "will_rain": wet,
        },
        index=index,
    )

    return PreparedData(
        train=dataset.iloc[:144],
        val=dataset.iloc[144:192],
        test=dataset.iloc[192:],
        feature_cols=FEATURE_COLS,
        lag_hours=(1, 2, 3),
        sparse_columns=("ecmwf_ifs__showers",),
        schema_version=1,
    )


@pytest.fixture(scope="module")
def trained_model() -> TrainedModel:
    return train(_prepared_data(), n_estimators=25, early_stopping_rounds=5)


@pytest.fixture(scope="module")
def serving_dir(trained_model: TrainedModel, tmp_path_factory: pytest.TempPathFactory):
    # Nested under a directory that does not exist, so the mkdir is covered:
    # `serving.path` from KFP is a declared output path, not a made one.
    directory = tmp_path_factory.mktemp("artefacts") / "serving"
    save_serving_artefacts(trained_model, directory)
    return directory


@pytest.fixture(scope="module")
def metadata(serving_dir) -> dict:
    return json.loads((serving_dir / SERVING_METADATA_FILENAME).read_text())


def test_training_summary_early_stopping_and_json(tmp_path):
    prepared = _prepared_data()
    trained = train(prepared, n_estimators=100, early_stopping_rounds=5)
    path = tmp_path / "training.json"
    save_training_summary(prepared, trained, path)
    summary = json.loads(path.read_text(encoding="utf-8"))

    assert summary["schema_version"] == 1
    assert summary["split_rows"] == {"train": 144, "val": 48, "test": 48}
    assert summary["threshold"] == trained.threshold
    assert summary["best_iteration"] == trained.model.best_iteration_
    assert 0 < summary["best_iteration"] < 100
    # LightGBM records the patience rounds too, even though the fitted
    # booster uses only the best iteration for prediction.
    assert len(summary["validation_logloss"]) > summary["best_iteration"]
    assert len(summary["validation_logloss"]) == len(
        trained.model.evals_result_["valid_0"]["binary_logloss"]
    )


def test_training_summary_without_triggered_early_stop(trained_model):
    summary = training_summary(_prepared_data(), trained_model)
    assert summary["best_iteration"] == trained_model.model.n_iter_ == 25
    history = summary["validation_logloss"]
    assert isinstance(history, list)
    assert len(history) == 25


def test_training_summary_missing_history_and_numpy_scalars(trained_model, monkeypatch, tmp_path):
    prepared = _prepared_data()
    model = trained_model.model
    monkeypatch.setattr(model, "_evals_result", {})
    # With no early-stopping result, LightGBM reports 0; use the actual
    # number of fitted iterations instead of implying that no model was fit.
    monkeypatch.setattr(model, "_best_iteration", np.int64(0))
    trained = trained_model.model_copy(update={"threshold": np.float64(0.35)})
    path = tmp_path / "training.json"
    save_training_summary(prepared, trained, path)
    summary = json.loads(path.read_text(encoding="utf-8"))

    assert summary["validation_logloss"] is None
    assert summary["best_iteration"] == model.n_iter_
    assert type(summary["best_iteration"]) is int
    assert summary["threshold"] == 0.35
    assert type(summary["threshold"]) is float
    assert all(type(count) is int for count in summary["split_rows"].values())


def test_training_summary_converts_numpy_history(trained_model, monkeypatch, tmp_path):
    monkeypatch.setattr(
        trained_model.model,
        "_evals_result",
        {"valid_0": {"binary_logloss": [np.float32(0.8), np.float64(0.7)]}},
    )
    summary = training_summary(_prepared_data(), trained_model)
    assert summary["validation_logloss"] == pytest.approx([0.8, 0.7])
    path = tmp_path / "training.json"
    save_training_summary(_prepared_data(), trained_model, path)
    assert all(type(v) is float for v in json.loads(path.read_text())["validation_logloss"])


def test_writes_both_serving_files(serving_dir):
    assert (serving_dir / SERVING_MODEL_FILENAME).is_file()
    assert (serving_dir / SERVING_METADATA_FILENAME).is_file()


def test_native_model_scores_identically_to_the_bundle(serving_dir, trained_model: TrainedModel):
    """The native text model must reproduce `predict_proba`, NaNs included.

    This is the parity that a non-Python runtime depends on: it reads
    `model.txt` and has no access to the sklearn wrapper the bundle carries.
    """
    booster = lgb.Booster(model_file=str(serving_dir / SERVING_MODEL_FILENAME))
    rows = _prepared_data().test[FEATURE_COLS]
    assert rows["ecmwf_ifs__temperature_2m"].isna().any()

    probabilities = cast(np.ndarray, trained_model.model.predict_proba(rows))
    expected = probabilities[:, 1]
    # `Booster.predict` is typed as a union covering sparse and list returns.
    np.testing.assert_allclose(np.asarray(booster.predict(rows)), expected, rtol=0, atol=1e-12)


def test_metadata_matches_the_trained_model(metadata: dict, trained_model: TrainedModel):
    assert metadata["schema_version"] == trained_model.schema_version == 1
    assert metadata["feature_cols"] == trained_model.feature_cols
    assert metadata["lag_hours"] == list(trained_model.lag_hours)
    assert metadata["sparse_columns"] == list(trained_model.sparse_columns)
    assert metadata["threshold"] == pytest.approx(trained_model.threshold)
    assert metadata["prediction_window_hours"] == PREDICTION_WINDOW_HOURS


def test_metadata_holds_plain_json_scalars(metadata: dict):
    """numpy scalars survive `json.dumps` as bare numbers but read back oddly
    typed; assert the exact types a strict parser on the other side expects."""
    assert all(isinstance(c, str) for c in metadata["feature_cols"])
    assert all(isinstance(h, int) for h in metadata["lag_hours"])
    assert isinstance(metadata["threshold"], float)
    assert isinstance(metadata["prediction_window_hours"], int)


def test_isotonic_knots_interpolate_to_the_calibrator(metadata: dict, trained_model: TrainedModel):
    """Clamped linear interpolation over the knots == `calibrator.transform`.

    The knots are the whole calibrator as far as serving is concerned, so this
    pins the reduction. The probes deliberately run outside the knot range in
    both directions, which is where `out_of_bounds="clip"` shows up.
    """
    x = metadata["isotonic"]["x"]
    y = metadata["isotonic"]["y"]
    assert len(x) == len(y) >= 2

    probes = np.concatenate([[0.0, x[0] - 0.1], np.linspace(0.0, 1.0, 101), [x[-1] + 0.1, 1.0]])
    interpolated = np.interp(probes, x, y)  # np.interp clamps outside the range

    expected = trained_model.calibrator.transform(probes)
    np.testing.assert_allclose(interpolated, expected, rtol=0, atol=1e-12)
