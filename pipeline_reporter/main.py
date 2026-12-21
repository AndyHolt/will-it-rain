"""Pub/Sub CloudEvent function for terminal Vertex PipelineJob log exports.

The log entry only identifies the job. Vertex is authoritative for state, timing
and output URIs; Resend's 24-hour idempotency window is the only send dedupe.
Replays after that window can send another email (no durable delivery ledger).
"""

import base64
import json
import logging
import os
import time
from typing import Any, cast
from urllib.parse import urlsplit

import functions_framework
import resend
from cloudevents.http import CloudEvent
from google.cloud import aiplatform_v1, storage
from google.protobuf.json_format import MessageToDict
from resend.exceptions import ResendError
from resend.http_client_requests import RequestsClient

from report import MAX_SUMMARY_BYTES, event_job_name, normalize_resource_project, render

logger = logging.getLogger(__name__)
OUTPUT_TASKS = {
    "training_report": "train-op",
    "evaluation_summary": "evaluate-op",
    "promotion_summary": "promote-op",
}


def decode_event(event: CloudEvent) -> dict:
    try:
        encoded = event.data["message"]["data"]
        return json.loads(base64.b64decode(encoded, validate=True))
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("Invalid Pub/Sub log delivery") from exc


def _get_job(client: aiplatform_v1.PipelineServiceClient, name: str) -> dict:
    job = client.get_pipeline_job(name=name, timeout=20)
    result = MessageToDict(job._pb, preserving_proto_field_name=True)  # noqa: SLF001
    return {
        "name": result.get("name"),
        "state": result.get("state"),
        "pipeline_name": result.get("pipeline_spec", {}).get("pipelineInfo", {}).get("name"),
        "create_time": result.get("create_time"),
        "start_time": result.get("start_time"),
        "end_time": result.get("end_time"),
        "error": result.get("error"),
        "tasks": result.get("job_detail", {}).get("task_details", []),
    }


def _uris(job: dict, bucket_name: str) -> dict[str, str]:
    found: dict[str, str] = {}
    for task in job["tasks"]:
        for output, expected_task in OUTPUT_TASKS.items():
            if task.get("task_name") != expected_task or output not in task.get("outputs", {}):
                continue
            artifacts = task["outputs"][output].get("artifacts", [])
            if len(artifacts) != 1 or output in found:
                raise ValueError(f"Ambiguous {output} artifact")
            uri = artifacts[0].get("uri", "")
            parsed = urlsplit(uri)
            if (
                parsed.scheme != "gs"
                or parsed.netloc != bucket_name
                or not parsed.path.startswith("/pipeline-runs/")
                or any(part in ("", ".", "..") for part in parsed.path[1:].split("/"))
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError(f"Unexpected {output} artifact location")
            found[output] = parsed.path[1:]
    return found


def _fetch_summaries(job: dict, bucket_name: str, client: storage.Client) -> dict[str, bytes]:
    bucket = client.bucket(bucket_name)
    result = {}
    for kind, path in _uris(job, bucket_name).items():
        blob = bucket.blob(path)
        blob.reload(timeout=20)
        if blob.size is None or blob.size > MAX_SUMMARY_BYTES:
            raise ValueError(f"Oversized {kind} summary")
        result[kind] = blob.download_as_bytes(timeout=20)
    return result


def send(params: dict, key: str, api_key: str) -> None:
    """Retry only the documented concurrent-key conflict locally.

    Other HTTP/transient errors propagate so Eventarc can redeliver with the
    same request and key. Changed-payload 409s are not automatically rekeyed.
    """
    resend.api_key = api_key
    resend.default_http_client = RequestsClient(timeout=15)
    for attempt in range(3):
        try:
            resend.Emails.send(cast(Any, params), {"idempotency_key": key})
            return
        except ResendError as exc:
            if (
                str(exc.code) == "409"
                and exc.error_type == "concurrent_idempotent_requests"
                and attempt < 2
            ):
                time.sleep(2**attempt)
                continue
            # Never log the SDK exception: it could contain request details.
            logger.error("Resend rejected report: HTTP %s, type %s", exc.code, exc.error_type)
            raise RuntimeError("Report delivery failed") from None


@functions_framework.cloud_event
def report_pipeline(event: CloudEvent) -> None:
    project = os.environ["PROJECT"]
    project_number = os.environ["PROJECT_NUMBER"]
    region = os.environ["REGION"]
    entry = decode_event(event)
    name = event_job_name(entry, project, project_number, region)
    client = aiplatform_v1.PipelineServiceClient(
        client_options={"api_endpoint": f"{region}-aiplatform.googleapis.com"}
    )
    job = _get_job(client, name)
    vertex_name = job["name"]
    if (
        not isinstance(vertex_name, str)
        or normalize_resource_project(vertex_name, project, project_number) != name
    ):
        raise ValueError("Vertex job name does not match terminal event")
    # A stale terminal event must not send a second, differently-stated report.
    if job["state"] != entry["jsonPayload"]["state"]:
        raise ValueError("Vertex job state does not match terminal event")
    # Keep the project-ID form used to derive the report's idempotency key.
    job["name"] = name
    summaries = (
        _fetch_summaries(job, f"{project}-model-artefacts", storage.Client(project=project))
        if job["state"] == "PIPELINE_STATE_SUCCEEDED"
        else {}
    )
    params, key = render(
        job,
        summaries,
        project=project,
        project_number=project_number,
        region=region,
        sender=os.environ["REPORT_SENDER"],
        recipient=os.environ["NOTIFICATION_EMAIL"],
    )
    send(params, key, os.environ["RESEND_API_KEY"])
    logger.info("Report delivery accepted for job %s", name)
