"""Evaluate the challenger against baselines and (when available) the champion."""

from dataclasses import dataclass
from typing import cast

import numpy as np
import pandas as pd
from sklearn.metrics import (
    average_precision_score,
    brier_score_loss,
    confusion_matrix,
    f1_score,
    precision_score,
    recall_score,
    roc_auc_score,
    roc_curve,
)

from pipeline.components.prepare import PreparedData
from will_it_rain_shared.features import (
    build_features,
    canonical_utc_index,
    validated_schema_version,
)
from will_it_rain_shared.predict import TrainedModel

PERSISTENCE_WINDOW_HOURS = 4
PRECIP_BASELINE_COLUMN = "ukmo_uk_deterministic_2km__precipitation"
PRECIP_BASELINE_THRESHOLD_MM = 0.1


class _BundleFeatureMismatch(RuntimeError):
    """Internal: signal from ``_score_model`` that its bundle's feature_cols
    don't match the test set. Translated at the ``evaluate`` boundary into a
    role-specific public subclass of ``FeatureSchemaMismatchError``. Not part
    of the public API — callers should never catch this directly.
    """

    def __init__(self, missing: list[str], extra: list[str], order_mismatch: bool = False) -> None:
        self.missing = missing
        self.extra = extra
        self.order_mismatch = order_mismatch
        super().__init__(f"missing={missing}, extra={extra}, order_mismatch={order_mismatch}")


class FeatureSchemaMismatchError(RuntimeError):
    """Abstract base for feature-schema mismatch errors raised by ``evaluate``.

    Never raised directly — always one of the concrete subclasses below.
    Catch this class to handle any feature mismatch regardless of role; catch
    a subclass to handle one role specifically. Subclasses set ``description``
    and ``remediation`` to identify the role and the fix.
    """

    description = ""
    remediation = ""

    def __init__(self, missing: list[str], extra: list[str], order_mismatch: bool = False) -> None:
        self.missing = missing
        self.extra = extra
        super().__init__(
            " ".join(
                [
                    self.description,
                    f"Missing (expected, not in test set): {missing}.",
                    f"Extra (in test set, not expected): {extra}.",
                    f"Ordered columns differ: {order_mismatch}.",
                    self.remediation,
                ]
            ).strip()
        )


class ChallengerFeatureMismatchError(FeatureSchemaMismatchError):
    description = "Challenger bundle's features don't match the test set it was trained against."
    remediation = (
        "This indicates a bug in the train/prepare components, not feature drift between runs."
    )


class ChampionFeatureMismatchError(FeatureSchemaMismatchError):
    description = "Champion bundle's features don't match the current test set."
    remediation = (
        "Check the champion bundle metadata against its supported schema and raw forecast."
    )


@dataclass(frozen=True)
class RocPoints:
    fpr: list[float]
    tpr: list[float]
    thresholds: list[float]


@dataclass(frozen=True)
class EvalMetrics:
    f1: float
    precision: float
    recall: float
    predicted_positive_rate: float
    actual_positive_rate: float
    n_rows: int
    matrix: list[list[int]]
    roc: RocPoints | None = None
    roc_auc: float | None = None
    average_precision: float | None = None
    brier_score: float | None = None


@dataclass(frozen=True)
class BaselineMetrics:
    persistence: EvalMetrics
    precipitation_threshold: EvalMetrics


@dataclass(frozen=True)
class EvaluationResult:
    challenger: EvalMetrics
    baselines: BaselineMetrics
    champion: EvalMetrics | None
    test_start: pd.Timestamp
    test_end: pd.Timestamp
    n_test_rows: int


def eligible_for_registration(result: EvaluationResult) -> bool:
    """Register only challengers matching or beating the persistence baseline."""
    return bool(result.challenger.f1 >= result.baselines.persistence.f1)


def _metrics(
    y_true: np.ndarray, y_pred: np.ndarray, probabilities: np.ndarray | None = None
) -> EvalMetrics:
    y_true_arr = np.asarray(y_true).astype(bool)
    y_pred_arr = np.asarray(y_pred).astype(bool)
    roc = None
    roc_auc = None
    average_precision = None
    brier = None
    if probabilities is not None:
        brier = float(brier_score_loss(y_true_arr, probabilities))
        if np.unique(y_true_arr).size == 2:
            fpr, tpr, thresholds = roc_curve(y_true_arr, probabilities)
            # sklearn starts with an infinite threshold for (0, 0); KFP's
            # confidence thresholds must be finite probabilities.
            roc = RocPoints(fpr[1:].tolist(), tpr[1:].tolist(), thresholds[1:].tolist())
            roc_auc = float(roc_auc_score(y_true_arr, probabilities))
            average_precision = float(average_precision_score(y_true_arr, probabilities))
    return EvalMetrics(
        f1=float(f1_score(y_true_arr, y_pred_arr, zero_division=0.0)),
        precision=float(precision_score(y_true_arr, y_pred_arr, zero_division=0.0)),
        recall=float(recall_score(y_true_arr, y_pred_arr, zero_division=0.0)),
        predicted_positive_rate=float(y_pred_arr.mean()) if len(y_pred_arr) else 0.0,
        actual_positive_rate=float(y_true_arr.mean()) if len(y_true_arr) else 0.0,
        n_rows=len(y_true_arr),
        matrix=confusion_matrix(y_true_arr, y_pred_arr, labels=[False, True]).tolist(),
        roc=roc,
        roc_auc=roc_auc,
        average_precision=average_precision,
        brier_score=brier,
    )


def _score_model_columns(test_df: pd.DataFrame, trained_model: TrainedModel) -> None:
    """Reject missing, extra and reordered features, before scoring."""
    expected = list(trained_model.feature_cols)
    missing = [c for c in expected if c not in test_df.columns]
    extra = [c for c in test_df.columns if c not in expected and c != "will_rain"]
    # Extra columns and reordered columns are schema mismatches even though
    # selecting by name could allow scoring with them silently.
    actual = [c for c in test_df.columns if c != "will_rain"]
    if (
        actual != expected
        or len(set(expected)) != len(expected)
        or "will_rain" in expected
        or not test_df.columns.is_unique
    ):
        raise _BundleFeatureMismatch(missing, extra, order_mismatch=not missing and not extra)


def _score_model(test_df: pd.DataFrame, trained_model: TrainedModel) -> EvalMetrics:
    """Score on exactly the bundle's ordered features and shared labels."""
    _score_model_columns(test_df, trained_model)
    X = test_df[trained_model.feature_cols]
    y_true = test_df["will_rain"].astype(int).to_numpy()
    probabilities = cast(np.ndarray, trained_model.model.predict_proba(X))
    raw = probabilities[:, 1]
    calibrated = trained_model.calibrator.transform(raw)
    y_pred = calibrated >= trained_model.threshold
    return _metrics(y_true, y_pred, calibrated)


def _evaluate_persistence(test_df: pd.DataFrame) -> EvalMetrics:
    """Persistence baseline: predict rain in [T, T+4h) by what happened in
    [T-4h, T). Implemented as label-shift-forward by ``PERSISTENCE_WINDOW_HOURS``.

    The first few test rows have no in-sample history to look back on (the
    shift produces NaN), and are excluded from the metric — a small loss on
    a large test set.
    """
    actual = test_df["will_rain"].astype(bool)
    predicted = test_df["will_rain"].shift(PERSISTENCE_WINDOW_HOURS)
    eligible = predicted.notna()
    return _metrics(actual[eligible].to_numpy(), predicted[eligible].astype(bool).to_numpy())


def _evaluate_precip_threshold(test_df: pd.DataFrame) -> EvalMetrics:
    """Naive forecast baseline: rain iff ``ukmo_uk_deterministic_2km__precipitation`` ≥ 0.1mm at T."""
    y_true = test_df["will_rain"].astype(bool).to_numpy()
    y_pred = (test_df[PRECIP_BASELINE_COLUMN] >= PRECIP_BASELINE_THRESHOLD_MM).to_numpy()
    return _metrics(y_true, y_pred)


def _matrix_for_model(
    forecast: pd.DataFrame, anchors: pd.Index, labels: pd.Series, model: TrainedModel
) -> pd.DataFrame:
    """Rebuild a schema's features from the original fetched forecast frame.

    In particular v1's lags shift *raw rows*, not a v2 grid or a selection
    restricted to test anchors. Use the saved sparse/lag settings for both.
    """
    validated_schema_version(model.schema_version)
    trimmed = forecast.drop(columns=[c for c in model.sparse_columns if c in forecast.columns])
    features = build_features(trimmed, model.lag_hours, model.schema_version)
    # For v1, shift the original rows before normalizing their index: changing
    # the timestamps must not change which raw row supplies each legacy lag.
    features.index = canonical_utc_index(features.index)
    if (
        not features.index.is_unique
        or not anchors.is_unique
        or not anchors.isin(features.index).all()
    ):
        raise ValueError("Cannot reconstruct every test anchor uniquely from raw forecast.")
    selected = features.loc[anchors].copy()
    if not selected.index.equals(anchors) or not labels.index.equals(anchors):
        raise ValueError("Model matrix anchors and labels differ from the shared test set.")
    selected["will_rain"] = labels
    return selected


def evaluate(
    prepared: PreparedData,
    challenger: TrainedModel,
    champion: TrainedModel | None = None,
    *,
    forecast: pd.DataFrame,
) -> EvaluationResult:
    """Score challenger, baselines, and (if provided) champion on the same test set.

    ``champion`` is the validated @production bundle, or None only for a
    missing alias. Both models see the same anchors and labels; each uses its
    own versioned feature builder and saved feature metadata.
    """
    test = prepared.test
    if test.empty or not test.index.is_unique or test["will_rain"].isna().any():
        raise ValueError("Prepared test anchors and labels must be unique, complete and nonempty.")
    validated_schema_version(prepared.schema_version)
    validated_schema_version(challenger.schema_version)
    if list(prepared.feature_cols) != [c for c in test.columns if c != "will_rain"]:
        raise ValueError("Prepared feature_cols differ from the ordered test matrix.")
    if challenger.schema_version != prepared.schema_version:
        raise ChallengerFeatureMismatchError([], [], order_mismatch=True)
    try:
        challenger_metrics = _score_model(test, challenger)
        reconstructed = _matrix_for_model(forecast, test.index, test["will_rain"], challenger)
        _score_model_columns(reconstructed, challenger)
    except _BundleFeatureMismatch as exc:
        raise ChallengerFeatureMismatchError(exc.missing, exc.extra, exc.order_mismatch) from exc
    try:
        pd.testing.assert_frame_equal(reconstructed, test)
    except AssertionError as exc:
        raise ValueError(
            "Challenger test matrix differs from the raw forecast reconstruction."
        ) from exc
    persistence = _evaluate_persistence(test)
    precipitation_threshold = _evaluate_precip_threshold(test)
    champion_metrics: EvalMetrics | None = None
    if champion is not None:
        try:
            champion_test = _matrix_for_model(forecast, test.index, test["will_rain"], champion)
            champion_metrics = _score_model(champion_test, champion)
        except _BundleFeatureMismatch as exc:
            raise ChampionFeatureMismatchError(exc.missing, exc.extra, exc.order_mismatch) from exc

    return EvaluationResult(
        challenger=challenger_metrics,
        baselines=BaselineMetrics(
            persistence=persistence,
            precipitation_threshold=precipitation_threshold,
        ),
        champion=champion_metrics,
        test_start=test.index[0],
        test_end=test.index[-1],
        n_test_rows=len(test),
    )
