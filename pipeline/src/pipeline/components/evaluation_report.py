"""Self-contained, script-free HTML for inspecting a pipeline evaluation run."""

from html import escape
from io import StringIO
from typing import NamedTuple

from jinja2 import Environment, PackageLoader, StrictUndefined, select_autoescape
from matplotlib import rc_context
from matplotlib.figure import Figure
import seaborn as sns

from pipeline.components.evaluate import EvalMetrics, EvaluationResult

# Stable model-to-colour mapping from Seaborn's colourblind-friendly palette.
_COLOURS = sns.color_palette("colorblind").as_hex()
_MODELS = (
    ("Challenger", "challenger", _COLOURS[0]),
    ("Champion", "champion", _COLOURS[3]),
    ("Persistence baseline", "persistence", _COLOURS[2]),
    ("Precipitation baseline", "precipitation_threshold", _COLOURS[4]),
)
_TEMPLATES = Environment(
    loader=PackageLoader("pipeline.components", "templates"),
    autoescape=select_autoescape(("html",)),
    undefined=StrictUndefined,
)
_FIELDS = (
    ("F1", "f1"),
    ("Precision", "precision"),
    ("Recall", "recall"),
    ("Predicted rain rate", "predicted_positive_rate"),
    ("Actual rain rate", "actual_positive_rate"),
    ("Rows scored", "n_rows"),
    ("ROC AUC", "roc_auc"),
    ("Average precision", "average_precision"),
    ("Brier score", "brier_score"),
)


class EvaluationRow(NamedTuple):
    name: str
    metrics: EvalMetrics
    colour: str


def _rows(result: EvaluationResult) -> list[EvaluationRow]:
    values = {
        "challenger": result.challenger,
        "champion": result.champion,
        "persistence": result.baselines.persistence,
        "precipitation_threshold": result.baselines.precipitation_threshold,
    }
    return [
        EvaluationRow(name, value, colour)
        for name, key, colour in _MODELS
        if (value := values[key]) is not None
    ]


def _format(value: float | int | None, *, count: bool = False) -> str:
    if value is None:
        return "N/A"
    if count:
        return str(value)
    return f"{value:.3f}"


def _svg(figure: Figure, label: str) -> str:
    """Embed a plot as an accessible, standalone SVG with no linked assets."""
    # Matplotlib emits an XML declaration and doctype ahead of the SVG root;
    # only the root element belongs inside an HTML document. Keep text as text
    # for search, accessibility and smaller output, not outlined glyph paths.
    with rc_context({"svg.fonttype": "none"}):
        output = StringIO()
        figure.savefig(output, format="svg", metadata={"Date": None})
    svg = output.getvalue()
    return svg[svg.index("<svg ") :].replace(
        "<svg ", f'<svg role="img" aria-label="{escape(label, quote=True)}" ', 1
    )


def _f1_chart(rows: list[EvaluationRow]) -> str:
    """Compare F1 on the same zero-to-one scale for all models."""
    # Context managers keep Seaborn's typography/grid defaults local to the
    # report rather than changing rcParams for other plotting code.
    with sns.axes_style("whitegrid"), sns.plotting_context("notebook", font_scale=0.9):
        figure = Figure(figsize=(7, max(2.5, len(rows) * 0.65 + 1.2)))
        ax = figure.subplots()
        for i, row in enumerate(rows):
            ax.barh(i, row.metrics.f1, color=row.colour, height=0.6)
            ax.annotate(
                f"{row.metrics.f1:.3f}",
                (row.metrics.f1, i),
                xytext=(4, 0),
                textcoords="offset points",
                va="center",
            )
        ax.set_yticks(range(len(rows)), [row.name for row in rows])
        ax.invert_yaxis()
        ax.set_xlim(0, 1.18)  # space for labels even when F1 is 1
        ax.set_xticks((0, 0.25, 0.5, 0.75, 1))
        ax.set_xlabel("F1 score (0–1)")
        ax.grid(axis="y", visible=False)
        sns.despine(ax=ax)
        figure.tight_layout()
        return _svg(figure, "F1 scores, from zero to one")


def _roc_chart(rows: list[EvaluationRow]) -> str:
    """Plot only models with probability scores and two test classes."""
    curves = [row for row in rows if row.metrics.roc is not None]
    if not curves:
        return "<p>No ROC curve: the test set has only one class.</p>"
    with sns.axes_style("whitegrid"), sns.plotting_context("notebook", font_scale=0.9):
        figure = Figure(figsize=(7, 4.5))
        ax = figure.subplots()
        ax.plot((0, 1), (0, 1), color="#666666", linestyle="--", label="Random ranking")
        for row in curves:
            assert row.metrics.roc is not None  # narrowed by the filter above
            # sklearn's initial (0, 0) has an infinite threshold, so EvalMetrics
            # omits it for KFP's classification chart; include it for this plot.
            ax.plot(
                [0, *row.metrics.roc.fpr],
                [0, *row.metrics.roc.tpr],
                color=row.colour,
                linewidth=2,
                label=f"{row.name} (AUC {_format(row.metrics.roc_auc)})",
            )
        ax.set(xlim=(0, 1), ylim=(0, 1), xlabel="False positive rate", ylabel="True positive rate")
        ax.set_aspect("equal", adjustable="box")
        ax.legend(loc="lower right")
        sns.despine(ax=ax)
        figure.tight_layout()
        return _svg(figure, "ROC curves: true positive rate versus false positive rate")


def _matrix_rows(matrix: list[list[int]]) -> list[tuple[str, list[str]]]:
    """Keep absolute counts and normalise each cell by its actual-class row."""
    formatted = []
    for label, counts in zip(("dry", "rain"), matrix, strict=True):
        total = sum(counts)
        formatted.append(
            (
                label,
                [
                    f"{count} ({count / total:.1%})" if total else f"{count} (N/A)"
                    for count in counts
                ],
            )
        )
    return formatted


def render_evaluation_report(result: EvaluationResult) -> str:
    """Render scores from the same evaluation used for gating and KFP charts.

    Baselines have no probability scores; ROC AUC, average precision and Brier
    score are therefore N/A. Persistence excludes initial anchors without
    in-test history, so its row count differs from the common test count.
    """
    rows = _rows(result)
    view_rows = [
        {
            "name": row.name,
            "f1": _format(row.metrics.f1),
            "metrics": [
                _format(getattr(row.metrics, field), count=field == "n_rows")
                for _, field in _FIELDS
            ],
            "matrix": _matrix_rows(row.metrics.matrix),
        }
        for row in rows
    ]
    # The two chart fragments are generated locally by Matplotlib (or a fixed
    # fallback message); only these trusted fragments bypass Jinja escaping.
    return _TEMPLATES.get_template("evaluation_report.html").render(
        rows=view_rows,
        fields=_FIELDS,
        champion_missing=result.champion is None,
        test_start=result.test_start.isoformat(),
        test_end=result.test_end.isoformat(),
        n_test_rows=result.n_test_rows,
        f1_chart=_f1_chart(rows),
        roc_chart=_roc_chart(rows),
    )
