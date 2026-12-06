"""Will-it-rain training pipeline DAG.

Composed of the @dsl.component wrappers in ``pipeline.kfp_components``.
Compile with ``kfp.compiler.Compiler().compile(will_it_rain_pipeline, "pipeline.json")``
or submit directly via ``aiplatform.PipelineJob``.
"""

from kfp import dsl

from pipeline.kfp_components import (
    evaluate_op,
    fetch_forecast_op,
    fetch_observations_op,
    prepare_op,
    promote_op,
    publish_promotion_op,
    register_op,
    resolve_cutoff_op,
    train_op,
)

DEFAULT_MODEL_DISPLAY_NAME = "will-it-rain"


@dsl.pipeline(
    name="will-it-rain-train",
    description="fetch → prepare → train → evaluate → register/promote.",
)
def will_it_rain_pipeline(
    latitude: float,
    longitude: float,
    site_code: str,
    training_window_start_date: str,
    project: str,
    location: str,
    artefacts_bucket: str,
    model_display_name: str = DEFAULT_MODEL_DISPLAY_NAME,
) -> None:
    # The cutoff is resolved once per run and reused on task retry; disable
    # caching so a later pipeline run cannot reuse an earlier day's cutoff.
    cutoff = resolve_cutoff_op().set_display_name("Set UTC cutoff").set_caching_options(False)
    # Caching off on the fetch tasks: observations can arrive late even for
    # the same cutoff, so a repeat run must fetch again.
    # Downstream tasks keep caching on — they'll cache-miss naturally when
    # the fresh fetch outputs differ.
    # The forecast fetch also retries at the task level, on top of the HTTP
    # retries inside the component. That covers what the in-process retries
    # can't — a lost worker, or Open-Meteo being down for longer than one
    # component's patience. One extra attempt only: past that the failure is
    # real, and a weekly job gains nothing from failing more slowly.
    fetch_forecast = (
        fetch_forecast_op(
            latitude=latitude,
            longitude=longitude,
            start_date=training_window_start_date,
            cutoff=cutoff.output,
        )
        .set_display_name("Fetch Open-Meteo forecasts")
        .set_caching_options(False)
        .set_retry(num_retries=1, backoff_duration="120s")
    )
    fetch_observations = (
        fetch_observations_op(
            site_code=site_code,
            start_date=training_window_start_date,
            cutoff=cutoff.output,
        )
        .set_display_name("Fetch COSMOS observations")
        .set_caching_options(False)
    )
    prepare = prepare_op(
        forecast=fetch_forecast.outputs["forecast"],
        observations=fetch_observations.outputs["observations"],
        cutoff=cutoff.output,
    ).set_display_name("Build labeled training data")
    train = train_op(
        prepared=prepare.outputs["prepared"],
    ).set_display_name("Train rainfall classifier")
    evaluate = evaluate_op(
        prepared=prepare.outputs["prepared"],
        forecast=fetch_forecast.outputs["forecast"],
        challenger_bundle=train.outputs["bundle"],
        project=project,
        location=location,
        model_display_name=model_display_name,
    ).set_display_name("Evaluate models and baselines")

    # Gate: evaluate_op returns True iff the challenger should ship. Policy
    # (which baseline must be beaten) is owned by the component, not the DAG.
    # `== True` is deliberate: the channel is a PipelineParameterChannel, not
    # a bool, and KFP overloads __eq__ to build a pipeline-time comparison.
    # A bare channel would be truthy at compile time and the gate would always
    # fire. Hence the E712 suppression. "Output" is KFP's default name for the
    # function return value when the component also has Output[...] params.
    with dsl.If(evaluate.outputs["Output"] == True, name="register-and-promote"):  # noqa: E712
        register = register_op(
            bundle=train.outputs["bundle"],
            serving=train.outputs["serving"],
            evaluation=evaluate.outputs["evaluation"],
            project=project,
            location=location,
            artefacts_bucket=artefacts_bucket,
            model_display_name=model_display_name,
        ).set_display_name("Register model version")
        promote = promote_op(
            registered_model_resource_name=register.output,
            evaluation=evaluate.outputs["evaluation"],
            project=project,
            location=location,
        ).set_display_name("Promote production model")

        # Same `== True` dance as the evaluate gate above: the Boolean
        # return channel is named "Output" alongside the JSON artifact.
        # The publish step only runs when the alias was actually moved
        # (first run or challenger win) —
        # downstream, a Cloud Function bumps the backend Cloud Run service so
        # the next revision picks up the new @production model.
        with dsl.If(promote.outputs["Output"] == True, name="publish-promotion"):  # noqa: E712
            publish_promotion_op(
                registered_model_resource_name=register.output,
                project=project,
                location=location,
                model_display_name=model_display_name,
            ).set_display_name("Publish model promotion")
