"""KFP DSL wrappers around the plain-Python components.

Each ``@dsl.component`` runs in a container built from ``pipeline/Dockerfile``,
which has the ``pipeline`` and ``will_it_rain_shared`` packages installed.
The wrapper bodies do the artifact (de)serialisation; the actual logic lives
in the unwrapped functions in this same package.
"""

from kfp import dsl
from kfp.dsl import Artifact, ClassificationMetrics, Dataset, HTML, Input, Metrics, Model, Output

from will_it_rain_shared.gcp import IMAGE_REPO


# Tag is set at submit time by the schedule resource — this is a placeholder.
# The import above runs at compile time only: KFP captures component function
# bodies, so `will_it_rain_shared.gcp` is never imported inside the container.
PIPELINE_IMAGE = f"{IMAGE_REPO}/pipeline:latest"

# `install_kfp_package=False` on every component: kfp is already installed in
# the base image via uv, and the uv-managed venv has no `pip`, so KFP's
# launcher-time `python -m pip install kfp==...` step fails with
# "No module named pip". Skip it.


@dsl.component(base_image=PIPELINE_IMAGE, install_kfp_package=False)
def resolve_cutoff_op() -> str:
    """Fix one exclusive UTC cutoff for all tasks (including their retries)."""
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).date().isoformat() + "T00:00:00Z"


@dsl.component(base_image=PIPELINE_IMAGE, install_kfp_package=False)
def fetch_forecast_op(
    latitude: float,
    longitude: float,
    start_date: str,
    cutoff: str,
    forecast: Output[Dataset],
) -> None:
    from pipeline.components.fetch_forecast import fetch_forecast
    from pipeline.components.prepare import parse_cutoff

    # Open-Meteo's end date is inclusive. Keep the cutoff-stamped total for
    # (cutoff-1h, cutoff], but never use later timestamps as anchors.
    end_date = parse_cutoff(cutoff).date().isoformat()
    df = fetch_forecast(latitude, longitude, start_date, end_date)
    df.to_parquet(forecast.path)


@dsl.component(base_image=PIPELINE_IMAGE, install_kfp_package=False)
def fetch_observations_op(
    site_code: str,
    start_date: str,
    cutoff: str,
    observations: Output[Dataset],
) -> None:
    from datetime import date

    from pipeline.components.fetch_observations import fetch_observations
    from pipeline.components.prepare import parse_cutoff

    df = fetch_observations(
        site_code, date.fromisoformat(start_date), parse_cutoff(cutoff).to_pydatetime()
    )
    df.to_parquet(observations.path)


@dsl.component(base_image=PIPELINE_IMAGE, install_kfp_package=False)
def prepare_op(
    forecast: Input[Dataset],
    observations: Input[Dataset],
    cutoff: str,
    prepared: Output[Artifact],
) -> None:
    import joblib
    import pandas as pd

    from pipeline.components.prepare import prepare

    forecast_df = pd.read_parquet(forecast.path)
    observations_df = pd.read_parquet(observations.path)
    result = prepare(forecast_df, observations_df, cutoff=cutoff)
    joblib.dump(result, prepared.path)


@dsl.component(base_image=PIPELINE_IMAGE, install_kfp_package=False)
def train_op(
    prepared: Input[Artifact],
    bundle: Output[Model],
    serving: Output[Artifact],
    training_report: Output[Artifact],
) -> None:
    import joblib

    from pipeline.components.train import (
        save_bundle,
        save_serving_artefacts,
        save_training_summary,
        train,
    )

    prepared_data = joblib.load(prepared.path)
    trained = train(prepared_data)
    save_bundle(trained, bundle.path)
    # `serving.path` is a directory here, not a file — save_serving_artefacts
    # writes model.txt and serving.json into it.
    save_serving_artefacts(trained, serving.path)
    save_training_summary(prepared_data, trained, training_report.path)


@dsl.component(base_image=PIPELINE_IMAGE, install_kfp_package=False)
def evaluate_op(
    prepared: Input[Artifact],
    forecast: Input[Dataset],
    challenger_bundle: Input[Model],
    project: str,
    location: str,
    model_display_name: str,
    evaluation: Output[Artifact],
    metrics: Output[Metrics],
    report: Output[HTML],
    evaluation_summary: Output[Artifact],
    challenger_chart: Output[ClassificationMetrics],
    persistence_chart: Output[ClassificationMetrics],
    precipitation_chart: Output[ClassificationMetrics],
    champion_chart: Output[ClassificationMetrics],
) -> bool:
    """Returns True iff the challenger should be registered.

    Gating policy lives here (not in the DAG). F1 scores, classification
    charts and the HTML report are task outputs; the serialised evaluation
    also supplies the F1-based registration and promotion decisions.
    """
    from pathlib import Path

    import joblib
    import pandas as pd

    from pipeline.components.evaluate import eligible_for_registration, evaluate
    from pipeline.components.evaluation_report import render_evaluation_report
    from pipeline.components.evaluation_summary import save_evaluation_summary
    from pipeline.components.report_metrics import report_classification
    from will_it_rain_shared.champion import load_champion
    from will_it_rain_shared.predict import TrainedModel

    prepared_data = joblib.load(prepared.path)
    challenger = TrainedModel.model_validate(joblib.load(challenger_bundle.path))

    champion = load_champion(
        model_display_name=model_display_name,
        project=project,
        location=location,
    )
    forecast_df = pd.read_parquet(forecast.path)
    result = evaluate(
        prepared_data,
        challenger,
        champion.trained_model if champion else None,
        forecast=forecast_df,
    )
    joblib.dump(result, evaluation.path)
    Path(report.path).write_text(render_evaluation_report(result), encoding="utf-8")
    save_evaluation_summary(result, evaluation_summary.path)

    report_classification("challenger", result.challenger, metrics, challenger_chart)
    report_classification(
        "baseline_persistence", result.baselines.persistence, metrics, persistence_chart
    )
    report_classification(
        "baseline_precipitation",
        result.baselines.precipitation_threshold,
        metrics,
        precipitation_chart,
    )
    # On the first run there is no champion to plot; this output stays empty.
    if result.champion is not None:
        report_classification("champion", result.champion, metrics, champion_chart)

    # The JSON and DAG gate must use the same registration policy.
    return eligible_for_registration(result)


@dsl.component(base_image=PIPELINE_IMAGE, install_kfp_package=False)
def register_op(
    bundle: Input[Model],
    serving: Input[Artifact],
    evaluation: Input[Artifact],
    project: str,
    location: str,
    artefacts_bucket: str,
    model_display_name: str,
) -> str:
    import joblib

    from pipeline.components.register import register

    evaluation_obj = joblib.load(evaluation.path)
    model = register(
        bundle_path=bundle.path,
        serving_dir=serving.path,
        evaluation=evaluation_obj,
        project=project,
        location=location,
        artefacts_bucket=artefacts_bucket,
        model_display_name=model_display_name,
    )
    return model.versioned_resource_name


@dsl.component(base_image=PIPELINE_IMAGE, install_kfp_package=False)
def promote_op(
    registered_model_resource_name: str,
    evaluation: Input[Artifact],
    project: str,
    location: str,
    promotion_summary: Output[Artifact],
) -> bool:
    import joblib
    from google.cloud import aiplatform

    from pipeline.components.promote import (
        DEFAULT_PRODUCTION_ALIAS,
        DEFAULT_PROMOTION_EPSILON,
        promote,
    )
    from pipeline.components.promotion_summary import save_promotion_summary

    aiplatform.init(project=project, location=location)
    new_version = aiplatform.Model(model_name=registered_model_resource_name)
    evaluation_obj = joblib.load(evaluation.path)
    promoted = promote(
        new_version,
        evaluation_obj,
        project=project,
        location=location,
        promotion_epsilon=DEFAULT_PROMOTION_EPSILON,
        production_alias=DEFAULT_PRODUCTION_ALIAS,
    )
    save_promotion_summary(
        registered_model_resource_name,
        evaluation_obj,
        promoted,
        promotion_summary.path,
        promotion_epsilon=DEFAULT_PROMOTION_EPSILON,
        production_alias=DEFAULT_PRODUCTION_ALIAS,
    )
    return promoted


@dsl.component(base_image=PIPELINE_IMAGE, install_kfp_package=False)
def publish_promotion_op(
    registered_model_resource_name: str,
    project: str,
    location: str,
    model_display_name: str,
) -> str:
    from google.cloud import aiplatform

    from pipeline.components.publish_promotion import publish_promotion

    aiplatform.init(project=project, location=location)
    model = aiplatform.Model(model_name=registered_model_resource_name)
    return publish_promotion(
        project=project,
        model_display_name=model_display_name,
        version_id=model.version_id,
        resource_name=model.versioned_resource_name,
    )
