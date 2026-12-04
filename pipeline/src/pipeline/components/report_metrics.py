"""Publish evaluation summaries as KFP task metrics and classification charts."""

from kfp.dsl import ClassificationMetrics, Metrics

from pipeline.components.evaluate import EvalMetrics


def report_classification(
    name: str, result: EvalMetrics, metrics: Metrics, chart: ClassificationMetrics
) -> None:
    """Use the same predictions for scalar metrics and the confusion matrix.

    Only probabilistic models have a ROC curve: the baselines make fixed
    binary predictions. Single-class test sets also have no defined ROC/AUC.
    """
    for key in (
        "f1",
        "precision",
        "recall",
        "predicted_positive_rate",
        "actual_positive_rate",
        "n_rows",
    ):
        metrics.log_metric(f"{name}_{key}", float(getattr(result, key)))
    for key in ("roc_auc", "average_precision", "brier_score"):
        value = getattr(result, key)
        if value is not None:
            metrics.log_metric(f"{name}_{key}", value)

    chart.log_confusion_matrix(categories=["dry", "rain"], matrix=result.matrix)
    if result.roc is not None:
        chart.log_roc_curve(result.roc.fpr, result.roc.tpr, result.roc.thresholds)
