"""Generate synthetic terminal-run mail for review without GCP or Resend.

Run: uv run --package pipeline-reporter python scripts/preview-pipeline-report.py
Only calls the pure reporter renderer; does not query Vertex or send email.
"""

import argparse
import json
from pathlib import Path

from report import render

PROJECT = "preview-project"
PROJECT_NUMBER = "123456789"
REGION = "europe-west2"
DEFAULT_OUTPUT = Path(__file__).resolve().parents[1] / "docs" / "pipeline-report-examples"


def metric(matrix: list[list[int]], auc: float) -> dict:
    """Keep each example's displayed scores consistent with its confusion matrix."""
    tp, fp, fn = matrix[1][1], matrix[0][1], matrix[1][0]
    return {
        "f1": 2 * tp / (2 * tp + fp + fn),
        "precision": tp / (tp + fp),
        "recall": tp / (tp + fn),
        "roc_auc": auc,
        "n_rows": sum(sum(row) for row in matrix),
        "matrix": matrix,
    }


def summaries(*, eligible: bool, promoted: bool | None, champion: bool = True) -> dict[str, bytes]:
    data: dict[str, object] = {
        "training_report": {
            "schema_version": 1,
            "split_rows": {"train": 240, "val": 60, "test": 40},
            "threshold": 0.42,
            "best_iteration": 87,
            "validation_logloss": [0.51, 0.43, 0.39],
        },
        "evaluation_summary": {
            "schema_version": 1,
            "registration_eligible": eligible,
            "test_window": {
                "start": "2025-05-01T00:00:00+00:00",
                "end": "2025-06-01T00:00:00+00:00",
                "n_rows": 40,
            },
            "challenger": metric([[11, 9], [11, 9]], 0.55)
            if not eligible
            else metric([[16, 4], [6, 14]], 0.81),
            "champion": metric([[18, 2], [4, 16]], 0.87) if champion else None,
            "baselines": {
                "persistence": metric([[12, 8], [10, 10]], 0.61),
                "precipitation_threshold": metric([[14, 6], [9, 11]], 0.65),
            },
        },
    }
    if promoted is not None:
        data["promotion_summary"] = {
            "schema_version": 1,
            "promoted": promoted,
            "registered_model_resource_name": f"projects/{PROJECT}/locations/{REGION}/models/123@2",
        }
    return {key: json.dumps(value).encode() for key, value in data.items()}


def job(sample: str, state: str) -> dict:
    return {
        "name": f"projects/{PROJECT}/locations/{REGION}/pipelineJobs/preview-{sample}",
        "pipeline_name": "will-it-rain-train",
        "state": state,
        "create_time": "2025-06-01T08:00:00Z",
        "start_time": "2025-06-01T08:03:00Z",
        "end_time": "2025-06-01T08:17:30Z",
        "tasks": [],
    }


def build_previews() -> dict[str, str]:
    """Produce deterministic HTML and text for every terminal outcome."""
    success = "PIPELINE_STATE_SUCCEEDED"
    cases = {
        "baseline-gated": (
            job("baseline-gated", success),
            summaries(eligible=False, promoted=None),
        ),
        "registered-not-promoted": (
            job("registered-not-promoted", success),
            summaries(eligible=True, promoted=False),
        ),
        "promoted": (
            job("promoted", success),
            summaries(eligible=True, promoted=True, champion=False),
        ),
        "failed": (job("failed", "PIPELINE_STATE_FAILED"), {}),
        "cancelled": (job("cancelled", "PIPELINE_STATE_CANCELLED"), {}),
    }
    cases["failed"][0]["error"] = {"code": 13, "message": "PermissionDenied: private URL"}
    cases["failed"][0]["tasks"] = [
        {
            "task_name": "fetch-observations-op",
            "state": "FAILED",
            "error": {"code": 7, "message": "PermissionDenied: private location"},
        }
    ]
    previews = {}
    for case, (run, artifacts) in cases.items():
        params, _ = render(
            run,
            artifacts,
            project=PROJECT,
            project_number=PROJECT_NUMBER,
            region=REGION,
            sender="reports@example.invalid",
            recipient="ops@example.invalid",
        )
        previews[f"{case}.html"] = params["html"].rstrip("\n") + "\n"
        previews[f"{case}.txt"] = params["text"].rstrip("\n") + "\n"
    return previews


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    for name, contents in build_previews().items():
        (args.output_dir / name).write_text(contents, encoding="utf-8")
    print(f"Wrote synthetic mail previews to {args.output_dir}")


if __name__ == "__main__":
    main()
