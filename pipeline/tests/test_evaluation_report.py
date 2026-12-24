"""HTML report covers the same evaluation, including absent/undefined scores."""

import json
from dataclasses import replace
from html.parser import HTMLParser
from xml.etree import ElementTree

import numpy as np
import pandas as pd
import pytest
import seaborn as sns
import yaml
from kfp import compiler
from kfp.dsl import ClassificationMetrics, Metrics
from matplotlib import rcParams

from pipeline.components import evaluation_report
from pipeline.components.evaluate import (
    BaselineMetrics,
    EvaluationResult,
    _metrics,
    eligible_for_registration,
)
from pipeline.components.evaluation_report import EvaluationRow, _rows, render_evaluation_report
from pipeline.components.evaluation_summary import save_evaluation_summary
from pipeline.components.report_metrics import report_classification


class ReportParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[str]]] = []
        self._row: list[str] | None = None
        self._cell: list[str] | None = None
        self.svg_labels: list[str | None] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "table":
            self.tables.append([])
        elif tag == "tr":
            self._row = []
        elif tag in ("th", "td"):
            self._cell = []
        elif tag == "svg":
            self.svg_labels.append(dict(attrs).get("aria-label"))

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag in ("th", "td") and self._cell is not None and self._row is not None:
            self._row.append("".join(self._cell))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            self.tables[-1].append(self._row)
            self._row = None


def _evaluation(*, champion: bool = True, single_class: bool = False) -> EvaluationResult:
    truth = np.array([0, 0, 1, 1]) if not single_class else np.array([0, 0])
    probabilities = np.array([0.1, 0.8, 0.4, 0.9]) if not single_class else np.array([0.2, 0.9])
    model = _metrics(truth, probabilities >= 0.5, probabilities)
    baseline = _metrics(truth[1:], np.zeros(len(truth) - 1))
    return EvaluationResult(
        challenger=model,
        champion=model if champion else None,
        baselines=BaselineMetrics(persistence=baseline, precipitation_threshold=baseline),
        test_start=pd.date_range("2025-01-01", periods=1, tz="UTC")[0],
        test_end=pd.date_range("2025-01-02", periods=1, tz="UTC")[0],
        n_test_rows=len(truth),
    )


def _parse(result: EvaluationResult) -> tuple[str, ReportParser]:
    html = render_evaluation_report(result)
    parser = ReportParser()
    parser.feed(html)
    return html, parser


def test_evaluation_rows_name_the_model_metrics_and_colour():
    result = _evaluation(champion=False)
    rows = _rows(result)

    assert all(isinstance(row, EvaluationRow) for row in rows)
    assert [row.name for row in rows] == [
        "Challenger",
        "Persistence baseline",
        "Precipitation baseline",
    ]
    assert rows[0].metrics is result.challenger
    assert rows[0].colour == evaluation_report._COLOURS[0]


def test_evaluation_component_declares_renderable_html_output(tmp_path):
    from pipeline.kfp_components import evaluate_op

    spec_path = tmp_path / "evaluation.yaml"
    compiler.Compiler().compile(evaluate_op, str(spec_path))
    spec = yaml.safe_load(spec_path.read_text())
    artifacts = spec["components"]["comp-evaluate-op"]["outputDefinitions"]["artifacts"]
    assert artifacts["report"]["artifactType"]["schemaTitle"] == "system.HTML"
    assert artifacts["evaluation_summary"]["artifactType"]["schemaTitle"] == "system.Artifact"
    assert artifacts["metrics"]["artifactType"]["schemaTitle"] == "system.Metrics"


def test_complete_report_and_kfp_artifacts_agree():
    result = _evaluation()
    html, parsed = _parse(result)

    assert html.startswith("<!doctype html>")
    assert '<html lang="en">' in html
    assert "2025-01-01T00:00:00+00:00" in html
    assert "2025-01-02T00:00:00+00:00" in html
    assert "(4 test anchors)" in html
    assert parsed.tables[0] == [
        ["Model", "F1"],
        ["Challenger", "0.500"],
        ["Champion", "0.500"],
        ["Persistence baseline", "0.000"],
        ["Precipitation baseline", "0.000"],
    ]
    assert parsed.tables[1][0] == [
        "Model",
        "F1",
        "Precision",
        "Recall",
        "Predicted rain rate",
        "Actual rain rate",
        "Rows scored",
        "ROC AUC",
        "Average precision",
        "Brier score",
    ]
    assert parsed.tables[1][1] == [
        "Challenger",
        "0.500",
        "0.500",
        "0.500",
        "0.500",
        "0.500",
        "4",
        "0.750",
        f"{result.challenger.average_precision:.3f}",
        f"{result.challenger.brier_score:.3f}",
    ]
    assert parsed.tables[1][3] == [
        "Persistence baseline",
        "0.000",
        "0.000",
        "0.000",
        "0.000",
        "0.667",
        "3",
        "N/A",
        "N/A",
        "N/A",
    ]
    assert "Confusion matrices — count (% of actual class)" in html
    assert parsed.tables[2] == [
        ["Actual / predicted", "Dry", "Rain"],
        ["Actual dry", "1 (50.0%)", "1 (50.0%)"],
        ["Actual rain", "1 (50.0%)", "1 (50.0%)"],
    ]
    assert parsed.tables[4][1:] == [
        ["Actual dry", "1 (100.0%)", "0 (0.0%)"],
        ["Actual rain", "2 (100.0%)", "0 (0.0%)"],
    ]
    assert len(parsed.tables) == 6  # summary, details, four matrices
    assert parsed.svg_labels == [
        "F1 scores, from zero to one",
        "ROC curves: true positive rate versus false positive rate",
    ]
    assert "Challenger (AUC 0.750)" in html
    assert "Random ranking" in html
    assert "False positive rate" in html
    assert "<script" not in html
    # Both plots must be self-contained, valid SVG fragments embedded in HTML.
    for fragment in html.split("<svg ")[1:]:
        ElementTree.fromstring("<svg " + fragment.split("</svg>")[0] + "</svg>")

    scalars = Metrics()
    chart = ClassificationMetrics()
    report_classification("challenger", result.challenger, scalars, chart)
    assert scalars.metadata == {"challenger_f1": pytest.approx(0.5)}
    assert chart.metadata["confusionMatrix"]["rows"] == [{"row": [1, 1]}, {"row": [1, 1]}]


def test_evaluation_json_agrees_with_html_and_gate(tmp_path):
    result = _evaluation()
    _, parsed = _parse(result)
    path = tmp_path / "evaluation.json"
    save_evaluation_summary(result, path)
    summary = json.loads(path.read_text(encoding="utf-8"))

    assert summary["schema_version"] == 1
    assert summary["test_window"] == {
        "start": result.test_start.isoformat(),
        "end": result.test_end.isoformat(),
        "n_rows": 4,
    }
    assert summary["registration_eligible"] is eligible_for_registration(result) is True
    values = (
        summary["challenger"],
        summary["champion"],
        summary["baselines"]["persistence"],
        summary["baselines"]["precipitation_threshold"],
    )
    for row, metrics in zip(parsed.tables[1][1:], values, strict=True):
        assert metrics["f1"] == pytest.approx(float(row[1]), abs=0.0005)
        assert metrics["n_rows"] == int(row[6])
        assert metrics["roc_auc"] == (
            None if row[7] == "N/A" else pytest.approx(float(row[7]), abs=0.0005)
        )
    assert summary["challenger"]["matrix"] == [[1, 1], [1, 1]]
    assert parsed.tables[2][1:] == [
        ["Actual dry", "1 (50.0%)", "1 (50.0%)"],
        ["Actual rain", "1 (50.0%)", "1 (50.0%)"],
    ]
    persistence = summary["baselines"]["persistence"]
    assert persistence["n_rows"] == int(parsed.tables[1][3][6]) == 3
    assert persistence["matrix"] == [[1, 0], [2, 0]]
    assert persistence["roc_auc"] is None
    assert summary["baselines"]["precipitation_threshold"]["n_rows"] == 3


@pytest.mark.parametrize("baseline_f1,eligible", [(0.5, True), (0.6, False)])
def test_evaluation_json_uses_exact_registration_gate(tmp_path, baseline_f1, eligible):
    result = _evaluation()
    result = replace(
        result,
        baselines=replace(
            result.baselines,
            persistence=replace(result.baselines.persistence, f1=baseline_f1),
        ),
    )
    path = tmp_path / "evaluation.json"
    save_evaluation_summary(result, path)
    summary = json.loads(path.read_text())
    _, parsed = _parse(result)
    assert summary["registration_eligible"] is eligible_for_registration(result) is eligible
    assert summary["baselines"]["persistence"]["f1"] == float(parsed.tables[1][3][1])


def test_evaluation_json_missing_champion_and_undefined_auc(tmp_path):
    result = _evaluation(champion=False, single_class=True)
    path = tmp_path / "evaluation.json"
    save_evaluation_summary(result, path)
    summary = json.loads(path.read_text())
    _, parsed = _parse(result)
    assert summary["champion"] is None
    assert "No champion was available" in render_evaluation_report(result)
    assert summary["challenger"]["roc_auc"] is None
    assert summary["challenger"]["average_precision"] is None
    assert summary["challenger"]["brier_score"] is not None
    assert parsed.tables[1][1][7:9] == ["N/A", "N/A"]
    assert summary["challenger"]["matrix"] == [[1, 1], [0, 0]]
    assert summary["baselines"]["persistence"]["n_rows"] == 1
    assert summary["test_window"]["n_rows"] == 2


def test_evaluation_json_converts_numpy_numeric_values(tmp_path):
    result = _evaluation()
    result = replace(
        result,
        challenger=replace(
            result.challenger,
            f1=np.float32(0.5),
            n_rows=np.int64(4),
            matrix=[[np.int64(1), np.int64(1)], [np.int64(1), np.int64(1)]],
        ),
        n_test_rows=np.int64(4),
    )
    path = tmp_path / "evaluation.json"
    save_evaluation_summary(result, path)
    summary = json.loads(path.read_text())
    assert type(summary["challenger"]["f1"]) is float
    assert type(summary["challenger"]["matrix"][0][0]) is int
    assert type(summary["test_window"]["n_rows"]) is int


def test_confusion_matrix_percentages_use_each_actual_class_not_total_rows():
    result = _evaluation()
    challenger = _metrics(np.array([0, 0, 0, 1]), np.array([0, 0, 1, 1]))
    _, parsed = _parse(replace(result, challenger=challenger))
    assert parsed.tables[2][1:] == [
        ["Actual dry", "2 (66.7%)", "1 (33.3%)"],
        ["Actual rain", "0 (0.0%)", "1 (100.0%)"],
    ]


def test_seaborn_palette_is_shared_by_charts_without_changing_global_style():
    style_keys = ("axes.grid", "axes.facecolor", "font.size")
    original = {key: rcParams[key] for key in style_keys}
    html = render_evaluation_report(_evaluation())

    assert {key: rcParams[key] for key in style_keys} == original
    palette = sns.color_palette("colorblind").as_hex()
    assert html.count(palette[0]) >= 2  # challenger bar and ROC curve
    assert html.count(palette[3]) >= 2  # champion bar and ROC curve


def test_template_escapes_model_names_even_with_embedded_svg(monkeypatch):
    labels = list(evaluation_report._MODELS)
    labels[0] = ("Challenger <script>alert(1)</script>", *labels[0][1:])
    monkeypatch.setattr(evaluation_report, "_MODELS", tuple(labels))

    html = render_evaluation_report(_evaluation())
    assert "<script" not in html
    assert "Challenger &lt;script&gt;alert(1)&lt;/script&gt;" in html


def test_first_run_omits_champion_but_keeps_challenger_curve():
    html, parsed = _parse(_evaluation(champion=False))
    assert "No champion was available" in html
    assert not any("Champion" in cell for table in parsed.tables for row in table for cell in row)
    assert len(parsed.svg_labels) == 2
    assert len(parsed.tables) == 5


def test_single_class_omits_undefined_auc_but_keeps_brier_and_matrices():
    html, parsed = _parse(_evaluation(single_class=True))
    assert parsed.tables[1][1][7:9] == ["N/A", "N/A"]
    assert parsed.tables[1][1][-1] != "N/A"  # Brier remains defined
    assert parsed.tables[1][2][7:9] == ["N/A", "N/A"]
    assert parsed.tables[2][1] == ["Actual dry", "1 (50.0%)", "1 (50.0%)"]
    assert parsed.tables[2][2] == ["Actual rain", "0 (N/A)", "0 (N/A)"]
    assert "No ROC curve: the test set has only one class." in html
    assert parsed.svg_labels == ["F1 scores, from zero to one"]
