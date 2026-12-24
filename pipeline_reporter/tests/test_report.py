import base64
import copy
import json
import re
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from unittest.mock import Mock

import pytest
from cloudevents.http import CloudEvent
from google.cloud import aiplatform_v1
from resend.exceptions import ResendError

from report import event_job_name, render

# Both functions have a flat-layout main.py; load this entry point by path.
_spec = spec_from_file_location("reporter_main", Path(__file__).parents[1] / "main.py")
assert _spec is not None and _spec.loader is not None
main = module_from_spec(_spec)
_spec.loader.exec_module(main)

PROJECT = "test-project"
PROJECT_NUMBER = "123456789"
REGION = "europe-west2"
NAME = f"projects/{PROJECT}/locations/{REGION}/pipelineJobs/run-123"
NUMBERED_NAME = f"projects/{PROJECT_NUMBER}/locations/{REGION}/pipelineJobs/run-123"
MODEL = f"projects/{PROJECT}/locations/{REGION}/models/42@2"
NUMBERED_MODEL = f"projects/{PROJECT_NUMBER}/locations/{REGION}/models/42@2"
BUCKET = f"{PROJECT}-model-artefacts"


def entry(state="PIPELINE_STATE_SUCCEEDED"):
    return {
        "logName": f"projects/{PROJECT}/logs/aiplatform.googleapis.com%2Fpipeline_job_events",
        "resource": {
            "type": "aiplatform.googleapis.com/PipelineJob",
            "labels": {
                "resource_container": f"projects/{PROJECT_NUMBER}",
                "location": REGION,
                "pipeline_job_id": "run-123",
            },
        },
        "jsonPayload": {"pipelineName": "will-it-rain-train", "state": state},
    }


def job(state="PIPELINE_STATE_SUCCEEDED"):
    return {
        "name": NAME,
        "state": state,
        "pipeline_name": "will-it-rain-train",
        "create_time": "2025-01-01T00:00:00Z",
        "start_time": "2025-01-01T01:00:00Z",
        "end_time": "2025-01-01T01:01:30Z",
        "tasks": [],
    }


def metric():
    return {
        "f1": 0.6,
        "precision": 0.7,
        "recall": 0.5,
        "roc_auc": None,
        "n_rows": 3,
        "matrix": [[1, 0], [1, 1]],
    }


def summaries(eligible=True, promoted=None, champion=True, *, model_name=MODEL):
    data = {
        "training_report": {
            "schema_version": 1,
            "split_rows": {"train": 10, "val": 5, "test": 3},
            "threshold": 0.5,
            "best_iteration": 5,
            "validation_logloss": None,
        },
        "evaluation_summary": {
            "schema_version": 1,
            "registration_eligible": eligible,
            "test_window": {"start": "2024-12-01", "end": "2025-01-01", "n_rows": 3},
            "challenger": metric(),
            "champion": metric() if champion else None,
            "baselines": {"persistence": metric(), "precipitation_threshold": metric()},
        },
    }
    if promoted is not None:
        data["promotion_summary"] = {
            "schema_version": 1,
            "promoted": promoted,
            "registered_model_resource_name": model_name,
        }
    return {key: json.dumps(value).encode() for key, value in data.items()}


def rendered(job_data, summary_data):
    return render(
        job_data,
        summary_data,
        project=PROJECT,
        project_number=PROJECT_NUMBER,
        region=REGION,
        sender="reports@example.org",
        recipient="ops@example.org",
    )


@pytest.mark.parametrize(
    "eligible,promoted,outcome",
    [
        (False, None, "Not registered (baseline gate)"),
        (True, False, "Registered, not promoted"),
        (True, True, "Promoted (alias moved)"),
    ],
)
def test_success_outcomes_and_deterministic_replay(eligible, promoted, outcome):
    args = job(), summaries(eligible, promoted, champion=False)
    params, key = rendered(*args)
    assert (params, key) == rendered(*copy.deepcopy(args))
    assert outcome in params["text"]
    assert re.search(r"Champion\s+\|\s+N/A\s+\|\s+N/A", params["text"])
    assert "Elapsed: 0:01:30" in params["text"]
    assert "UTC" in params["text"]
    assert "runs/run-123?project=test-project" in params["text"]
    assert len(key) < 256
    assert re.search(r"<h2[^>]*>Registration and promotion</h2>", params["html"])
    assert re.search(r"<h2[^>]*>Evaluation</h2>", params["html"])
    assert "http" not in params["html"].split("<table width=", 1)[1].split("</table>", 1)[0]


def test_evaluation_compares_models_across_metric_columns():
    data = summaries(eligible=True, promoted=False)
    evaluation = json.loads(data["evaluation_summary"])
    for name, f1 in (("persistence", 0.111), ("precipitation_threshold", 0.222)):
        evaluation["baselines"][name]["f1"] = f1
    evaluation["champion"]["f1"] = 0.333
    evaluation["challenger"]["f1"] = 0.444
    data["evaluation_summary"] = json.dumps(evaluation).encode()

    params, _ = rendered(job(), data)
    table = params["html"].split('<table id="evaluation-results"', 1)[1].split("</table>", 1)[0]
    assert re.findall(r'<th scope="col"[^>]*>([^<]+)</th>', table) == [
        "Model",
        "Rows",
        "F1",
        "Precision",
        "Recall",
        "ROC AUC",
    ]
    rows = re.findall(
        r'<tr><th scope="row"[^>]*>([^<]+)</th>((?:<td[^>]*>[^<]*</td>){5})</tr>', table
    )
    assert [name for name, _ in rows] == [
        "Persistence baseline",
        "Precipitation baseline",
        "Champion",
        "Challenger",
    ]
    cells = [re.findall(r"<td[^>]*>([^<]*)</td>", content) for _, content in rows]
    assert [row[1] for row in cells] == ["0.111", "0.222", "0.333", "0.444"]
    assert all(row[0] == "3" and row[4] == "N/A" for row in cells)
    assert re.search(r"Model\s+\|\s+Rows\s+\|\s+F1\s+\|\s+Precision", params["text"])
    assert re.search(r"Challenger\s+\|\s+3\s+\|\s+0\.444\s+\|\s+0\.700", params["text"])
    matrices = re.split(r"<h2[^>]*>Confusion matrices</h2>", params["html"], maxsplit=1)[1]
    assert "Percentages are of each actual-class row" in matrices
    assert re.findall(r"<h3[^>]*>([^<]+)</h3>", matrices) == [
        "Persistence baseline",
        "Precipitation baseline",
        "Champion",
        "Challenger",
    ]
    # Each model has its own 2x2 actual-by-predicted table, not a single
    # flattened table of TN/FP/FN/TP values.
    assert matrices.count('<table width="100%"') == 4
    challenger = re.split(r"<h3[^>]*>Challenger</h3>", matrices, maxsplit=1)[1].split(
        "</table>", 1
    )[0]
    assert re.search(r'<th scope="col"[^>]*>Actual / Predicted</th>', challenger)
    assert re.search(
        r'<th scope="row"[^>]*>Dry</th><td[^>]*>1 \(100.0%\)</td><td[^>]*>0 \(0.0%\)</td>',
        challenger,
    )
    assert re.search(
        r'<th scope="row"[^>]*>Rain</th><td[^>]*>1 \(50.0%\)</td><td[^>]*>1 \(50.0%\)</td>',
        challenger,
    )
    assert "Percentages are of each actual-class row" in params["text"]
    assert re.search(r"Challenger\nActual / Predicted\s+\|\s+Dry\s+\|\s+Rain", params["text"])


def test_missing_champion_and_zero_actual_class_have_no_misleading_percentages():
    data = summaries(eligible=False, champion=False)
    evaluation = json.loads(data["evaluation_summary"])
    evaluation["challenger"]["matrix"] = [[0, 0], [1, 2]]
    data["evaluation_summary"] = json.dumps(evaluation).encode()
    params, _ = rendered(job(), data)
    matrices = re.split(r"<h2[^>]*>Confusion matrices</h2>", params["html"], maxsplit=1)[1]
    assert re.search(
        r"<h3[^>]*>Champion</h3>\s*<p[^>]*>No champion available; no confusion matrix.</p>",
        matrices,
    )
    challenger = re.split(r"<h3[^>]*>Challenger</h3>", matrices, maxsplit=1)[1]
    assert re.search(
        r'<th scope="row"[^>]*>Dry</th><td[^>]*>0 \(N/A\)</td><td[^>]*>0 \(N/A\)</td>',
        challenger,
    )
    assert re.search(
        r'<th scope="row"[^>]*>Rain</th><td[^>]*>1 \(33.3%\)</td><td[^>]*>2 \(66.7%\)</td>',
        challenger,
    )
    assert "No champion available; no confusion matrix." in params["text"]
    assert "0 (N/A)" in params["text"]


@pytest.mark.parametrize("state", ["PIPELINE_STATE_FAILED", "PIPELINE_STATE_CANCELLED"])
def test_failure_and_cancellation_without_artifacts(state):
    run = job(state)
    run["error"] = {"code": 13, "message": "Request https://private.example/?token=oops failed"}
    run["tasks"] = [{"state": "FAILED", "task_name": "fetch-op", "error": {"message": "oops"}}]
    params, _ = rendered(run, {})
    assert "Error: Code 13" in params["text"]
    assert "private.example" not in params["text"]
    assert "oops" not in params["text"]
    assert "Failed task: fetch-op" in params["text"]
    assert "Outcome" not in params["text"]
    assert (
        "Failure context" if state == "PIPELINE_STATE_FAILED" else "Cancellation context"
    ) in params["text"]
    assert "Evaluation" not in params["html"]


@pytest.mark.parametrize(
    "change",
    [
        lambda data: data.pop("training_report"),
        lambda data: data.pop("promotion_summary"),
        lambda data: data.__setitem__("evaluation_summary", b'{"schema_version": 2}'),
        lambda data: data.__setitem__("evaluation_summary", b"not-json"),
    ],
)
def test_inconsistent_success_is_an_error(change):
    data = summaries(promoted=True)
    change(data)
    with pytest.raises(ValueError):
        rendered(job(), data)


@pytest.mark.parametrize(
    ("summary_name", "field", "value", "message"),
    [
        ("training_report", "threshold", True, "Invalid report metric"),
        ("evaluation_summary", "challenger", [], "Missing or invalid Challenger metrics"),
        ("training_report", "split_rows", [], "Missing or invalid training split or test window"),
        (
            "evaluation_summary",
            "test_window",
            [],
            "Missing or invalid training split or test window",
        ),
        ("evaluation_summary", "baselines", [], "Missing or invalid baselines"),
    ],
)
def test_rejects_malformed_success_summary_field(summary_name, field, value, message):
    data = summaries(eligible=False)
    summary = json.loads(data[summary_name])
    summary[field] = value
    data[summary_name] = json.dumps(summary).encode()
    with pytest.raises(ValueError, match=message):
        rendered(job(), data)


@pytest.mark.parametrize(
    "model_name",
    [
        NUMBERED_MODEL.replace(PROJECT_NUMBER, "987654321"),
        NUMBERED_MODEL.replace(REGION, "us-east1"),
    ],
)
def test_promotion_rejects_model_in_different_project_or_region(model_name):
    with pytest.raises(ValueError, match="Unexpected registered model resource name"):
        rendered(job(), summaries(promoted=True, model_name=model_name))


def test_email_styles_use_inline_frontend_neutrals_and_failure_accent():
    for state in ("PIPELINE_STATE_SUCCEEDED", "PIPELINE_STATE_FAILED", "PIPELINE_STATE_CANCELLED"):
        data = summaries(eligible=False) if state == "PIPELINE_STATE_SUCCEEDED" else {}
        html = rendered(job(state), data)[0]["html"]
        assert 'role="presentation"' in html
        assert "font-family:&#39;Inter Variable&#39;, Inter," in html
        assert 'bgcolor="#f5f5f5"' in html
        assert "background-color:#ffffff" in html
        assert "border:1px solid #e5e5e5" in html
        assert "color:#0a0a0a" in html
        assert (
            "border:1px solid #bbf7d0;border-radius:6px;background-color:#f0fdf4;color:#166534"
            in html
        ) == (state == "PIPELINE_STATE_SUCCEEDED")
        assert (
            "border:1px solid #fecaca;border-radius:6px;background-color:#fef2f2;color:#b91c1c"
            in html
        ) == (state == "PIPELINE_STATE_FAILED")
        assert (
            "border:1px solid #e5e5e5;border-radius:6px;background-color:#f5f5f5;color:#0a0a0a"
            in html
        ) == (state == "PIPELINE_STATE_CANCELLED")
        assert "<style" not in html and "<link" not in html and "@import" not in html


def test_html_autoescapes_untrusted_vertex_and_summary_fields():
    run = job("PIPELINE_STATE_FAILED")
    run["tasks"] = [{"state": "FAILED", "task_name": '<script>alert("x")</script>'}]
    params, _ = rendered(run, {})
    assert "<script>" not in params["html"]
    assert "&lt;script&gt;" in params["html"]
    assert '<script>alert("x")</script>' in params["text"]

    data = summaries(eligible=False)
    evaluation = json.loads(data["evaluation_summary"])
    evaluation["test_window"]["start"] = "<b>injected</b>"
    data["evaluation_summary"] = json.dumps(evaluation).encode()
    params, _ = rendered(job(), data)
    assert "<b>injected</b>" not in params["html"]
    assert "&lt;b&gt;injected&lt;/b&gt;" in params["html"]


def test_log_entry_rejects_json_array():
    with pytest.raises(ValueError, match="Invalid log entry"):
        event_job_name(json.loads("[]"), PROJECT, PROJECT_NUMBER, REGION)


@pytest.mark.parametrize(
    ("replacement", "message"),
    [
        ({"resource": []}, "Invalid log resource"),
        ({"resource": {"labels": []}}, "Invalid log labels or payload"),
        ({"jsonPayload": []}, "Invalid log labels or payload"),
    ],
)
def test_log_entry_rejects_malformed_fields(replacement, message):
    bad = entry()
    bad.update(replacement)
    with pytest.raises(ValueError, match=message):
        event_job_name(bad, PROJECT, PROJECT_NUMBER, REGION)


def test_unrelated_or_malformed_delivery():
    # Vertex's PipelineJob log resource uses numeric resource_container,
    # not project_id; reject a different project's events before Vertex GET.
    assert event_job_name(entry(), PROJECT, PROJECT_NUMBER, REGION) == NAME
    for replacement in (
        {"logName": "wrong"},
        {"resource": {"labels": {}}},
        {"jsonPayload": {"pipelineName": "other"}},
    ):
        bad = entry()
        bad.update(replacement)
        with pytest.raises(ValueError):
            event_job_name(bad, PROJECT, PROJECT_NUMBER, REGION)
    bad = entry()
    bad["resource"]["labels"]["resource_container"] = "projects/987654321"
    with pytest.raises(ValueError):
        event_job_name(bad, PROJECT, PROJECT_NUMBER, REGION)
    with pytest.raises(ValueError):
        main.decode_event(
            CloudEvent({"type": "test", "source": "test"}, {"message": {"data": "???"}})
        )


def test_vertex_proto_extracts_pipeline_and_task_outputs():
    proto = aiplatform_v1.PipelineJob(
        name=NAME,
        state=aiplatform_v1.PipelineState.PIPELINE_STATE_SUCCEEDED,
        pipeline_spec={"pipelineInfo": {"name": "will-it-rain-train"}},
    )

    class Client:
        def get_pipeline_job(self, **kwargs):
            assert kwargs == {"name": NAME, "timeout": 20}
            return proto

    result = main._get_job(Client(), NAME)
    assert result["pipeline_name"] == "will-it-rain-train"
    assert result["state"] == "PIPELINE_STATE_SUCCEEDED"


def test_only_expected_task_and_bucket_outputs():
    uri = f"gs://{BUCKET}/pipeline-runs/run-123/train/training_report"
    run = job()
    run["tasks"] = [
        {"task_name": "train-op", "outputs": {"training_report": {"artifacts": [{"uri": uri}]}}}
    ]
    assert main._uris(run, BUCKET) == {
        "training_report": "pipeline-runs/run-123/train/training_report"
    }
    run["tasks"][0]["outputs"]["training_report"]["artifacts"][0]["uri"] = uri.replace(
        BUCKET, "other"
    )
    with pytest.raises(ValueError):
        main._uris(run, BUCKET)


def test_send_retries_concurrent_conflict_with_identical_request(monkeypatch):
    calls = []
    sleeps = []

    def fake_send(params, options):
        calls.append((copy.deepcopy(params), copy.deepcopy(options)))
        if len(calls) == 1:
            raise ResendError(409, "concurrent_idempotent_requests", "busy", "")

    monkeypatch.setattr(main.resend.Emails, "send", fake_send)
    monkeypatch.setattr(main.time, "sleep", sleeps.append)
    params, key = rendered(job(), summaries(promoted=True))
    main.send(params, key, "dummy")
    assert calls == [(params, {"idempotency_key": key})] * 2
    assert sleeps == [1]
    # First send accepted but the handler crashes before acknowledging it.
    # Redelivery must make the same request so Resend suppresses the duplicate.
    with pytest.raises(RuntimeError, match="post-send crash"):
        main.send(params, key, "dummy")
        raise RuntimeError("post-send crash")
    replay_params, replay_key = rendered(job(), summaries(promoted=True))
    main.send(replay_params, replay_key, "dummy")
    assert calls[-1] == calls[1]


def test_changed_payload_409_is_not_rekeyed(monkeypatch):
    calls = []

    def reject(params, options):
        calls.append(options)
        raise ResendError(409, "invalid_idempotent_request", "different payload", "")

    monkeypatch.setattr(main.resend.Emails, "send", reject)
    params, key = rendered(job(), summaries(promoted=True))
    with pytest.raises(RuntimeError, match="Report delivery failed"):
        main.send(params, key, "dummy")
    assert calls == [{"idempotency_key": key}]


def test_transient_send_failure_surfaces_for_eventarc_retry(monkeypatch):
    calls = []

    def reject(params, options):
        calls.append(options)
        raise ResendError(503, "application_error", "private details", "")

    monkeypatch.setattr(main.resend.Emails, "send", reject)
    params, key = rendered(job(), summaries(promoted=True))
    with pytest.raises(RuntimeError, match="Report delivery failed"):
        main.send(params, key, "dummy")
    assert calls == [{"idempotency_key": key}]


@pytest.fixture
def reporter_env(monkeypatch):
    monkeypatch.setenv("PROJECT", PROJECT)
    monkeypatch.setenv("PROJECT_NUMBER", PROJECT_NUMBER)
    monkeypatch.setenv("REGION", REGION)
    monkeypatch.setenv("REPORT_SENDER", "reports@example.org")
    monkeypatch.setenv("NOTIFICATION_EMAIL", "ops@example.org")
    monkeypatch.setenv("RESEND_API_KEY", "dummy")


def delivery():
    return CloudEvent(
        {"type": "google.cloud.pubsub.topic.v1.messagePublished", "source": "test"},
        {"message": {"data": base64.b64encode(json.dumps(entry()).encode()).decode()}},
    )


def test_function_sends_same_report_for_project_number_and_id(monkeypatch, reporter_env):
    vertex = Mock()
    send = Mock()
    fetch = Mock()
    monkeypatch.setattr(main.aiplatform_v1, "PipelineServiceClient", lambda **kwargs: vertex)
    monkeypatch.setattr(main.storage, "Client", Mock())
    monkeypatch.setattr(main, "_fetch_summaries", fetch)
    monkeypatch.setattr(main, "send", send)

    for job_name, model_name in ((NUMBERED_NAME, NUMBERED_MODEL), (NAME, MODEL)):
        vertex.get_pipeline_job.return_value = aiplatform_v1.PipelineJob(
            name=job_name,
            state=aiplatform_v1.PipelineState.PIPELINE_STATE_SUCCEEDED,
            pipeline_spec={"pipelineInfo": {"name": "will-it-rain-train"}},
        )
        fetch.return_value = summaries(promoted=True, model_name=model_name)
        main.report_pipeline(delivery())
        vertex.get_pipeline_job.assert_called_with(name=NAME, timeout=20)

    assert send.call_count == 2
    assert send.call_args_list[0] == send.call_args_list[1]
    params, key, _ = send.call_args.args
    assert "Promoted (alias moved)" in params["text"]
    assert MODEL in params["text"]
    assert key == rendered(job(), summaries(promoted=True))[1]


@pytest.mark.parametrize(
    "vertex_name,state,mismatch",
    [
        (NUMBERED_NAME, "PIPELINE_STATE_FAILED", "state"),
        (NUMBERED_NAME.replace(PROJECT_NUMBER, "987654321"), "PIPELINE_STATE_SUCCEEDED", "name"),
        (NUMBERED_NAME.replace(REGION, "us-east1"), "PIPELINE_STATE_SUCCEEDED", "name"),
        (NUMBERED_NAME.replace("run-123", "run-456"), "PIPELINE_STATE_SUCCEEDED", "name"),
    ],
)
def test_function_rejects_mismatched_vertex_job_before_fetch(
    monkeypatch, reporter_env, vertex_name, state, mismatch
):
    run = {**job(state), "name": vertex_name}
    monkeypatch.setattr(main.aiplatform_v1, "PipelineServiceClient", Mock())
    monkeypatch.setattr(main, "_get_job", Mock(return_value=run))
    fetch = Mock()
    send = Mock()
    monkeypatch.setattr(main.storage, "Client", Mock())
    monkeypatch.setattr(main, "_fetch_summaries", fetch)
    monkeypatch.setattr(main, "send", send)
    with pytest.raises(ValueError, match=f"Vertex job {mismatch} does not match"):
        main.report_pipeline(delivery())
    fetch.assert_not_called()
    send.assert_not_called()
