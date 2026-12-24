"""Pure inference function: trained model + forecast frame → prediction.

Lives in `shared` so the train/serve contract has exactly one consumer-side
definition. Drift between this function and `train.save_bundle` would
silently break predictions; that's the same hazard `features.py` and
`champion.py` are kept here to avoid.
"""

from dataclasses import dataclass
from typing import cast

import lightgbm as lgb
import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict, field_validator
from sklearn.isotonic import IsotonicRegression

from will_it_rain_shared.features import FeatureSchema, build_features, validated_schema_version

# Forward window the model predicts over. Used at train time as the label
# horizon (build_labels) and at serve time as the reported window end. These
# two uses must agree or predictions become meaningless, so the constant
# lives here in shared rather than being duplicated.
PREDICTION_WINDOW_HOURS: int = 4


class TrainedModel(BaseModel):
    """Train/serve contract: a fitted classifier with everything needed to use it.

    The bundle of fields (classifier + calibrator + threshold + feature
    metadata) is what `save_bundle` writes to disk and `model_validate`
    reconstructs at load time. Validating here at the load boundary means
    a malformed artefact fails with a clear schema error rather than a
    downstream KeyError. `arbitrary_types_allowed` is required for the
    pickled estimator fields; pydantic still isinstance-checks them on
    validate.
    """

    # `protected_namespaces=()` lifts pydantic's default ban on the `model_*`
    # prefix so the field can be called `model` to match the on-disk key.
    model_config = ConfigDict(arbitrary_types_allowed=True, protected_namespaces=())

    model: lgb.LGBMClassifier
    calibrator: IsotonicRegression
    threshold: float
    feature_cols: list[str]
    lag_hours: list[int]
    sparse_columns: list[str]
    # Old joblib dictionaries have no discriminator and must remain v1.
    schema_version: int = FeatureSchema.ROW_SHIFTED_ANCHOR_LAGS

    @field_validator("schema_version", mode="before")
    @classmethod
    def supported_schema(cls, version: object) -> int:
        return validated_schema_version(version)


@dataclass(frozen=True)
class Prediction:
    anchor_utc: pd.Timestamp
    raw_prob: float
    calibrated_prob: float
    threshold: float
    will_rain: bool


def predict_from_model(
    model: TrainedModel,
    forecast: pd.DataFrame,
    anchor_utc: pd.Timestamp,
) -> Prediction:
    """Predict will_rain at ``anchor_utc`` using a trained model.

    The sparse columns the model was trained without are dropped first.
    v1 keeps row-based shifts; v2 looks up exact UTC hours including future
    leads, leaving uncovered/missing hours as NaN.
    """
    trimmed = forecast.drop(columns=[c for c in model.sparse_columns if c in forecast.columns])
    features = build_features(trimmed, model.lag_hours, model.schema_version)

    if anchor_utc not in features.index:
        raise KeyError(
            f"anchor_utc {anchor_utc} not present in forecast index "
            f"(range: {features.index.min()} → {features.index.max()})."
        )
    if list(features.columns) != model.feature_cols:
        raise ValueError("Bundle feature_cols do not match its schema's ordered feature columns.")
    row = features.loc[[anchor_utc], model.feature_cols]

    probabilities = cast(np.ndarray, model.model.predict_proba(row))
    raw = float(probabilities[0, 1])
    calibrated = float(model.calibrator.transform([raw])[0])
    return Prediction(
        anchor_utc=anchor_utc,
        raw_prob=raw,
        calibrated_prob=calibrated,
        threshold=model.threshold,
        will_rain=calibrated >= model.threshold,
    )
