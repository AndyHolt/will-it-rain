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
    # Keep the task's metric view scannable; the HTML report holds the details.
    metrics.log_metric(f"{name}_f1", result.f1)

    chart.log_confusion_matrix(categories=["dry", "rain"], matrix=result.matrix)
    if result.roc is not None:
        chart.log_roc_curve(result.roc.fpr, result.roc.tpr, result.roc.thresholds)
