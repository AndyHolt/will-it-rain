"""Load the model currently aliased as ``production`` from the registry.

Lives in `shared` from when a Python backend loaded the champion at startup
as well. The pipeline (champion evaluation) is the only importer now: the Go
backend resolves the same ``@production`` alias over the same registry APIs,
but reads the ``model.txt`` / ``serving.json`` the train component emits
rather than this joblib bundle. Keeping the loader here means there is one
place that knows how to materialise the bundle back into a TrainedModel.
"""

import logging
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

import joblib
from google.api_core.exceptions import NotFound
from google.cloud import aiplatform, storage

from will_it_rain_shared.predict import TrainedModel

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Champion:
    trained_model: TrainedModel
    version_id: str
    resource_name: str


def load_champion(
    *,
    model_display_name: str,
    project: str,
    location: str,
    production_alias: str = "production",
) -> Champion | None:
    """Return the @production version's loaded TrainedModel + registry metadata.

    Only an absent parent or absent production alias means a first run.
    Registry, artifact and validation failures must abort evaluation rather
    than authorising a promotion without a champion comparison.
    """
    # `aiplatform.Model("<display_name>@<alias>")` does NOT work — the SDK
    # treats the part before @ as a resource ID, not a display name. So we
    # resolve display_name → resource_name first, then look up the alias
    # against the full resource name.
    parents = aiplatform.Model.list(
        filter=f'display_name="{model_display_name}"',
        project=project,
        location=location,
    )
    if not parents:
        logger.info(
            "No model registered under display_name=%r — treating as first run.",
            model_display_name,
        )
        return None
    if len(parents) != 1:
        raise RuntimeError(f"Expected one parent for {model_display_name!r}, found {len(parents)}.")
    parent_resource = parents[0].resource_name
    try:
        production = aiplatform.Model(
            model_name=f"{parent_resource}@{production_alias}",
            project=project,
            location=location,
        )
    except NotFound:
        # A parent returned by list could disappear before alias lookup. Only
        # the absent alias, not a missing/deleted parent, is a first-run case.
        aiplatform.Model(model_name=parent_resource, project=project, location=location)
        logger.info(
            "Parent model %s exists but has no @%s alias — treating as first run.",
            parent_resource,
            production_alias,
        )
        return None

    uri = production.uri
    if not uri or not uri.startswith("gs://"):
        raise RuntimeError(
            f"Production version {production.version_id} has invalid artifact URI {uri!r}."
        )
    bucket_name, sep, prefix = uri.removeprefix("gs://").partition("/")
    if not bucket_name or not sep or not prefix.strip("/"):
        raise RuntimeError(f"Production version {production.version_id} has invalid URI {uri!r}.")

    bucket = storage.Client(project=project).bucket(bucket_name)
    # The artifact URI is a directory; a similarly prefixed sibling (e.g.
    # models/1234 vs models/12345) cannot satisfy this lookup. More than one
    # bundle is ambiguous and must not select an arbitrary registry version.
    directory = prefix.rstrip("/") + "/"
    bundles = [
        blob
        for blob in bucket.list_blobs(prefix=directory)
        if blob.name.startswith(directory) and blob.name.endswith(".joblib")
    ]
    if len(bundles) != 1:
        raise RuntimeError(
            f"Expected one .joblib bundle at {uri} for version {production.version_id}, "
            f"found {len(bundles)}."
        )
    with TemporaryDirectory() as tmp:
        local_path = Path(tmp) / "model.joblib"
        bundles[0].download_to_filename(str(local_path))
        trained_model = TrainedModel.model_validate(joblib.load(local_path))
    logger.info("Loaded champion from %s (version %s).", uri, production.version_id)
    return Champion(
        trained_model=trained_model,
        version_id=production.version_id,
        resource_name=production.resource_name,
    )
