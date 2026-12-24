"""Pure validation and deterministic presentation of one terminal PipelineJob.

Only task outputs of the exact run are consulted. No current model alias, HTML
artifact or wall-clock time participates in the report or Resend request.
"""

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from urllib.parse import quote

from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape

STATES = {
    "PIPELINE_STATE_SUCCEEDED": "Succeeded",
    "PIPELINE_STATE_FAILED": "Failed",
    "PIPELINE_STATE_CANCELLED": "Cancelled",
}
LOG_SUFFIX = "/logs/aiplatform.googleapis.com%2Fpipeline_job_events"
JOB_ID = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}$")
MAX_SUMMARY_BYTES = 128 * 1024

# Use the same validated rows in both formats; HTML autoescaping must be on
# even though these templates are local, because Vertex fields are not trusted.
TEMPLATES = Environment(
    loader=FileSystemLoader(Path(__file__).parent / "templates"),
    autoescape=select_autoescape(("html",)),
    undefined=StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
)


def event_job_name(entry: object, project: str, project_number: str, region: str) -> str:
    """Reject unrelated or malformed log exports before making any API calls."""
    if not isinstance(entry, dict):
        # Non-object JSON is a malformed log entry, not a caller type error.
        raise ValueError("Invalid log entry")  # noqa: TRY004
    entry = cast(dict, entry)
    if entry.get("logName") != f"projects/{project}{LOG_SUFFIX}":
        raise ValueError("Unexpected log name")
    # A wrong-shaped section makes the log entry invalid, just like a missing one.
    resource = entry.get("resource")
    if not isinstance(resource, dict):
        raise ValueError("Invalid log resource")  # noqa: TRY004
    labels = resource.get("labels")
    payload = entry.get("jsonPayload")
    if not isinstance(labels, dict) or not isinstance(payload, dict):
        raise ValueError("Invalid log labels or payload")  # noqa: TRY004
    job_id = labels.get("pipeline_job_id")
    if (
        resource.get("type") != "aiplatform.googleapis.com/PipelineJob"
        or labels.get("resource_container") != f"projects/{project_number}"
        or labels.get("location") != region
        or payload.get("pipelineName") != "will-it-rain-train"
        or payload.get("state") not in STATES
        or not isinstance(job_id, str)
        or not JOB_ID.fullmatch(job_id)
    ):
        raise ValueError("Unrelated or malformed pipeline event")
    return f"projects/{project}/locations/{region}/pipelineJobs/{job_id}"


def normalize_resource_project(name: str, project: str, project_number: str) -> str:
    """Map Vertex's numeric project prefix to the configured project ID."""
    prefix = f"projects/{project_number}/"
    if name.startswith(prefix):
        return f"projects/{project}/{name.removeprefix(prefix)}"
    return name


def _time(value: str | None) -> datetime | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("Timestamp lacks timezone")
    return parsed.astimezone(UTC)


def _utc(value: str | None) -> str:
    parsed = _time(value)
    return parsed.strftime("%Y-%m-%d %H:%M:%S UTC") if parsed else "N/A"


def _safe_error(value: object) -> str:
    """Include only short status context; never include arbitrary user data/URLs."""
    if not isinstance(value, dict):
        return ""
    fields = cast(dict[str, object], value)
    code = fields.get("code")
    message = fields.get("message", "")
    if not isinstance(message, str):
        return ""
    # Freeform Vertex errors may contain weather rows, coordinates, URLs or
    # credentials. Surface only the status code and a known error category;
    # the run link provides the full context to authorized operators.
    category = re.search(
        r"\b(PermissionDenied|DeadlineExceeded|ResourceExhausted|NotFound|"
        r"FailedPrecondition|Unavailable|InternalError)\b",
        message,
    )
    parts = [f"Code {code}"] if type(code) is int else []
    if category:
        parts.append(category.group(0))
    return ": ".join(parts)


def _summary(raw: bytes, kind: str) -> dict:
    if len(raw) > MAX_SUMMARY_BYTES:
        raise ValueError(f"Oversized {kind} summary")
    value = json.loads(raw)
    if (
        not isinstance(value, dict)
        or type(value.get("schema_version")) is not int
        or value["schema_version"] != 1
    ):
        raise ValueError(f"Unsupported {kind} summary")
    return value


def _number(value: object) -> str:
    # JSON booleans are invalid metrics even though Python's bool subclasses int.
    if isinstance(value, bool) or not isinstance(value, (float, int)):
        raise ValueError("Invalid report metric")  # noqa: TRY004
    return f"{value:.3f}"


@dataclass(frozen=True)
class ConfusionRow:
    actual: str
    predicted_dry: str
    predicted_rain: str


@dataclass(frozen=True)
class EvaluationRow:
    model: str
    rows: str
    f1: str
    precision: str
    recall: str
    roc_auc: str
    confusion: tuple[ConfusionRow, ConfusionRow] | None


def _confusion_rows(matrix: object) -> tuple[ConfusionRow, ConfusionRow]:
    if (
        not isinstance(matrix, list)
        or len(matrix) != 2
        or any(not isinstance(row, list) or len(row) != 2 for row in matrix)
    ):
        raise ValueError("Invalid confusion matrix")
    cells = cast(list[list[object]], matrix)
    formatted = []
    for actual, row in zip(("Dry", "Rain"), cells, strict=True):
        dry, rain = (_count(cell) for cell in row)
        total = dry + rain
        formatted.append(
            ConfusionRow(
                actual=actual,
                predicted_dry=f"{dry} ({dry / total:.1%})" if total else f"{dry} (N/A)",
                predicted_rain=f"{rain} ({rain / total:.1%})" if total else f"{rain} (N/A)",
            )
        )
    return formatted[0], formatted[1]


def _metric(name: str, data: object) -> EvaluationRow:
    if data is None and name == "Champion":
        return EvaluationRow(name, "N/A", "N/A", "N/A", "N/A", "N/A", None)
    if not isinstance(data, dict):
        # Required metrics are malformed whether absent or the wrong JSON type.
        raise ValueError(f"Missing or invalid {name} metrics")  # noqa: TRY004
    fields = cast(dict[str, object], data)
    return EvaluationRow(
        model=name,
        rows=str(_count(fields.get("n_rows"))),
        f1=_number(fields.get("f1")),
        precision=_number(fields.get("precision")),
        recall=_number(fields.get("recall")),
        roc_auc="N/A" if fields.get("roc_auc") is None else _number(fields["roc_auc"]),
        confusion=_confusion_rows(fields.get("matrix")),
    )


def _job_rows(job: dict, project: str, region: str) -> tuple[str, str, str, list[tuple[str, str]]]:
    name = job.get("name")
    state = job.get("state")
    if (
        not isinstance(name, str)
        or not name.startswith(f"projects/{project}/locations/{region}/pipelineJobs/")
        or not JOB_ID.fullmatch(name.rsplit("/", 1)[-1])
    ):
        raise ValueError("Unexpected Vertex job")
    if state not in STATES or job.get("pipeline_name") != "will-it-rain-train":
        raise ValueError("Vertex job is not the matching terminal pipeline")
    job_id = name.rsplit("/", 1)[-1]
    start, end = _time(job.get("start_time")), _time(job.get("end_time"))
    if start and end and end < start:
        raise ValueError("End precedes start")
    url = (
        f"https://console.cloud.google.com/vertex-ai/locations/{quote(region)}/pipelines/runs/"
        f"{quote(job_id)}?project={quote(project)}"
    )
    rows = [
        ("Job", job_id),
        ("State", STATES[state]),
        ("Created", _utc(job.get("create_time"))),
        ("Started", _utc(job.get("start_time"))),
        ("Ended", _utc(job.get("end_time"))),
        ("Elapsed", str(end - start) if start and end else "N/A"),
    ]
    return job_id, url, name, rows


def _promotion_rows(
    summaries: dict[str, bytes], evaluation: dict, project: str, project_number: str, region: str
) -> list[tuple[str, str]]:
    eligible = evaluation.get("registration_eligible")
    if type(eligible) is not bool:
        raise ValueError("Missing registration decision")
    if not eligible:
        if "promotion_summary" in summaries:
            raise ValueError("Baseline-gated run has promotion output")
        return [("Outcome", "Not registered (baseline gate)")]
    if "promotion_summary" not in summaries:
        raise ValueError("Eligible run lacks promotion decision")
    promotion = _summary(summaries["promotion_summary"], "promotion")
    model = promotion.get("registered_model_resource_name")
    if type(promotion.get("promoted")) is not bool or not isinstance(model, str):
        raise ValueError("Invalid promotion decision")
    model = normalize_resource_project(model, project, project_number)
    if not model.startswith(f"projects/{project}/locations/{region}/models/"):
        raise ValueError("Unexpected registered model resource name")
    outcome = "Promoted (alias moved)" if promotion["promoted"] else "Registered, not promoted"
    return [("Registered model", model), ("Outcome", outcome)]


@dataclass(frozen=True)
class SuccessSections:
    decision: list[tuple[str, str]]
    training: list[tuple[str, str]]
    metrics: list[EvaluationRow]


def _success_sections(
    summaries: dict[str, bytes], project: str, project_number: str, region: str
) -> SuccessSections:
    if "training_report" not in summaries or "evaluation_summary" not in summaries:
        raise ValueError("Successful run lacks required summaries")
    train = _summary(summaries["training_report"], "training")
    evaluation = _summary(summaries["evaluation_summary"], "evaluation")
    decision = _promotion_rows(summaries, evaluation, project, project_number, region)
    split = train.get("split_rows")
    window = evaluation.get("test_window")
    if not isinstance(split, dict) or not isinstance(window, dict):
        # A successful run's summaries must describe both sections as JSON objects.
        raise ValueError("Missing or invalid training split or test window")  # noqa: TRY004
    training: list[tuple[str, str]] = [
        (f"{label} rows", str(_count(split[key])))
        for label, key in (("Train", "train"), ("Validation", "val"), ("Test", "test"))
    ]
    training.extend(
        [
            ("Threshold", _number(train.get("threshold"))),
            (
                "Best iteration",
                str(_count(train["best_iteration"]))
                if train.get("best_iteration") is not None
                else "N/A",
            ),
            (
                "Validation log loss",
                _number(train["validation_logloss"][-1])
                if isinstance(train.get("validation_logloss"), list) and train["validation_logloss"]
                else "N/A",
            ),
            (
                "Test window",
                f"{window['start']} – {window['end']} ({_count(window['n_rows'])} rows)",
            ),
        ]
    )
    baselines = evaluation.get("baselines")
    if not isinstance(baselines, dict):
        # Baseline metrics are required even when they rule out registration.
        raise ValueError("Missing or invalid baselines")  # noqa: TRY004
    metrics = [
        _metric("Persistence baseline", baselines.get("persistence")),
        _metric("Precipitation baseline", baselines.get("precipitation_threshold")),
        _metric("Champion", evaluation.get("champion")),
        _metric("Challenger", evaluation.get("challenger")),
    ]
    return SuccessSections(decision=decision, training=training, metrics=metrics)


def _failure_rows(job: dict) -> list[tuple[str, str]]:
    rows = []
    error = _safe_error(job.get("error"))
    if error:
        rows.append(("Error", error))
    for task in job.get("tasks", []):
        if task.get("state") == "FAILED":
            rows.append(("Failed task", str(task.get("task_name", "unknown"))[:100]))
            context = _safe_error(task.get("error"))
            if context:
                rows.append(("Task error", context))
            break
    return rows


def render(
    job: dict,
    summaries: dict[str, bytes],
    *,
    project: str,
    project_number: str,
    region: str,
    sender: str,
    recipient: str,
) -> tuple[dict, str]:
    """Validate one run and render deterministic text and escaped HTML mail."""
    job_id, url, name, job_rows = _job_rows(job, project, region)
    state = job["state"]
    success = (
        _success_sections(summaries, project, project_number, region)
        if state == "PIPELINE_STATE_SUCCEEDED"
        else None
    )
    failure = _failure_rows(job) if success is None else None
    context = {
        "state": STATES[state],
        "job_rows": job_rows,
        "success": success,
        "failure": failure,
        "url": url,
    }
    params = {
        "from": sender,
        "to": [recipient],
        "subject": f"Pipeline {STATES[state]} — {job_id}",
        "text": TEMPLATES.get_template("report.txt").render(**context),
        "html": TEMPLATES.get_template("report.html").render(**context),
    }
    return params, "pipeline-report/" + hashlib.sha256(name.encode()).hexdigest()


def _count(value: object) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("Invalid report count")
    return value
