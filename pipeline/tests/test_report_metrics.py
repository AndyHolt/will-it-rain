"""Pipeline classification artifacts use the same predictions as scalar metrics."""

import numpy as np
import pytest
from kfp.dsl import ClassificationMetrics, Metrics

from pipeline.components.evaluate import _metrics
from pipeline.components.report_metrics import report_classification


def test_probabilistic_model_chart_and_scalars():
    y_true = np.array([0, 0, 1, 1])
    probabilities = np.array([0.1, 0.8, 0.4, 0.9])
    result = _metrics(y_true, probabilities >= 0.5, probabilities)
    scalars = Metrics()
    chart = ClassificationMetrics()

    report_classification("challenger", result, scalars, chart)

    assert result.matrix == [[1, 1], [1, 1]]
    assert scalars.metadata["challenger_f1"] == pytest.approx(0.5)
    assert scalars.metadata["challenger_roc_auc"] == pytest.approx(0.75)
    assert scalars.metadata["challenger_average_precision"] > 0
    assert scalars.metadata["challenger_brier_score"] > 0
    assert scalars.metadata["challenger_n_rows"] == 4
    assert chart.metadata["confusionMatrix"]["rows"] == [{"row": row} for row in result.matrix]
    readings = chart.metadata["confidenceMetrics"]
    assert readings
    assert all(0 <= reading["confidenceThreshold"] <= 1 for reading in readings)


def test_hard_prediction_baseline_has_matrix_but_no_roc():
    result = _metrics(np.array([0, 1, 1]), np.array([0, 0, 1]))
    scalars = Metrics()
    chart = ClassificationMetrics()

    report_classification("baseline_persistence", result, scalars, chart)

    assert chart.metadata["confusionMatrix"]["rows"] == [{"row": [1, 0]}, {"row": [1, 1]}]
    assert "confidenceMetrics" not in chart.metadata
    assert "baseline_persistence_roc_auc" not in scalars.metadata
    assert scalars.metadata["baseline_persistence_n_rows"] == 3


def test_single_class_test_set_has_no_undefined_curve_or_auc():
    result = _metrics(np.array([0, 0]), np.array([0, 1]), np.array([0.2, 0.9]))
    scalars = Metrics()
    chart = ClassificationMetrics()

    report_classification("champion", result, scalars, chart)

    assert chart.metadata["confusionMatrix"]["rows"] == [{"row": [1, 1]}, {"row": [0, 0]}]
    assert "confidenceMetrics" not in chart.metadata
    assert "champion_roc_auc" not in scalars.metadata
    assert "champion_average_precision" not in scalars.metadata
    assert "champion_brier_score" in scalars.metadata
