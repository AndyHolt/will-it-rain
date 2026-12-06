"""The alias result and JSON report come from the same promote invocation."""

from dataclasses import replace
import json
from types import SimpleNamespace

import joblib
import numpy as np
import pandas as pd
import pytest
import yaml
from google.cloud import aiplatform
from kfp import compiler

from pipeline.components.evaluate import BaselineMetrics, EvaluationResult, _metrics
from pipeline.components.promote import DEFAULT_PROMOTION_EPSILON
from pipeline.kfp_components import promote_op
from pipeline.pipeline import will_it_rain_pipeline

MODEL_NAME = "projects/example/locations/europe-west2/models/123@456"


def _evaluation(*, challenger_f1: float, champion_f1: float | None) -> EvaluationResult:
    metrics = _metrics(np.array([0, 0, 1, 1]), np.array([0, 1, 0, 1]))
    challenger = replace(metrics, f1=challenger_f1)
    champion = replace(metrics, f1=champion_f1) if champion_f1 is not None else None
    window = pd.date_range("2026-01-01", periods=2, freq="D", tz="UTC")
    return EvaluationResult(
        challenger=challenger,
        champion=champion,
        baselines=BaselineMetrics(
            persistence=replace(metrics, f1=0.1), precipitation_threshold=metrics
        ),
        test_start=window[0],
        test_end=window[-1],
        n_test_rows=4,
    )


@pytest.mark.parametrize(
    "challenger_f1,champion_f1,promoted",
    [(0.5, None, True), (0.5, 0.4, True), (0.5, 0.5, False)],
)
def test_promotion_output_and_json_agree(
    tmp_path, monkeypatch, challenger_f1, champion_f1, promoted
):
    evaluation = _evaluation(challenger_f1=challenger_f1, champion_f1=champion_f1)
    evaluation_path = tmp_path / "evaluation.joblib"
    output_path = tmp_path / "promotion.json"
    joblib.dump(evaluation, evaluation_path)
    alias_calls = []

    class Registry:
        def add_version_aliases(self, **kwargs):
            alias_calls.append(kwargs)

    class Version:
        version_id = "456"
        versioning_registry = Registry()

    monkeypatch.setattr(aiplatform, "init", lambda **_: None)
    monkeypatch.setattr(aiplatform, "Model", lambda **_: Version())
    # Run the actual KFP wrapper body with local artifacts, not a second
    # reimplementation of the gate or of the summary-writing call sequence.
    result = promote_op.python_func(
        registered_model_resource_name=MODEL_NAME,
        evaluation=SimpleNamespace(path=str(evaluation_path)),
        project="example",
        location="europe-west2",
        promotion_summary=SimpleNamespace(path=str(output_path)),
    )
    summary = json.loads(output_path.read_text(encoding="utf-8"))
    assert result is promoted
    assert summary == {
        "schema_version": 1,
        "registered_model_resource_name": MODEL_NAME,
        "promoted": promoted,
        "production_alias": "production",
        "challenger_f1": challenger_f1,
        "champion_f1": champion_f1,
        "promotion_epsilon": DEFAULT_PROMOTION_EPSILON,
    }
    assert alias_calls == ([{"new_aliases": ["production"], "version": "456"}] if promoted else [])


def test_promotion_artifact_is_absent_when_registration_is_skipped(tmp_path):
    spec_path = tmp_path / "pipeline.yaml"
    compiler.Compiler().compile(will_it_rain_pipeline, str(spec_path))
    spec = yaml.safe_load(spec_path.read_text())
    components = spec["components"]
    root_tasks = spec["root"]["dag"]["tasks"]
    registration = root_tasks["condition-1"]
    assert "promote-op" not in root_tasks
    assert registration["triggerPolicy"]["condition"] == (
        "inputs.parameter_values['pipelinechannel--evaluate-op-Output'] == true"
    )
    gated_tasks = components["comp-condition-1"]["dag"]["tasks"]
    assert "promote-op" in gated_tasks
    assert "promotion_summary" in components["comp-promote-op"]["outputDefinitions"]["artifacts"]
    assert (
        components["comp-promote-op"]["outputDefinitions"]["parameters"]["Output"]["parameterType"]
        == "BOOLEAN"
    )
    publishing = gated_tasks["condition-2"]
    assert publishing["triggerPolicy"]["condition"] == (
        "inputs.parameter_values['pipelinechannel--promote-op-Output'] == true"
    )
    assert publishing["inputs"]["parameters"]["pipelinechannel--promote-op-Output"] == {
        "taskOutputParameter": {"outputParameterKey": "Output", "producerTask": "promote-op"}
    }
    assert "publish-promotion-op" in components["comp-condition-2"]["dag"]["tasks"]
