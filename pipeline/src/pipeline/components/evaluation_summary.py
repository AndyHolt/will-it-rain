"""Versioned, portable evaluation data for run-specific reporting.

The HTML report remains a separate Vertex UI artifact. This JSON is derived
from the same EvaluationResult and contains no Python objects or ROC plot data.
"""

import json
from pathlib import Path

from pipeline.components.evaluate import EvalMetrics, EvaluationResult, eligible_for_registration


def _metrics_summary(metrics: EvalMetrics) -> dict[str, object]:
    return {
        "f1": float(metrics.f1),
        "precision": float(metrics.precision),
        "recall": float(metrics.recall),
        "predicted_positive_rate": float(metrics.predicted_positive_rate),
        "actual_positive_rate": float(metrics.actual_positive_rate),
        "n_rows": int(metrics.n_rows),
        # Rows are actual dry/rain; columns are predicted dry/rain.
        "matrix": [[int(cell) for cell in row] for row in metrics.matrix],
        "roc_auc": float(metrics.roc_auc) if metrics.roc_auc is not None else None,
        "average_precision": (
            float(metrics.average_precision) if metrics.average_precision is not None else None
        ),
        "brier_score": float(metrics.brier_score) if metrics.brier_score is not None else None,
    }


def evaluation_summary(result: EvaluationResult) -> dict[str, object]:
    """Summarize the actual scored folds and the shared registration gate."""
    return {
        "schema_version": 1,
        "test_window": {
            "start": result.test_start.isoformat(),
            "end": result.test_end.isoformat(),
            "n_rows": int(result.n_test_rows),
        },
        "registration_eligible": eligible_for_registration(result),
        "challenger": _metrics_summary(result.challenger),
        "champion": _metrics_summary(result.champion) if result.champion is not None else None,
        "baselines": {
            "persistence": _metrics_summary(result.baselines.persistence),
            "precipitation_threshold": _metrics_summary(result.baselines.precipitation_threshold),
        },
    }


def save_evaluation_summary(result: EvaluationResult, path: str | Path) -> None:
    """Write the run's standalone JSON report artifact."""
    Path(path).write_text(
        json.dumps(evaluation_summary(result), indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )
