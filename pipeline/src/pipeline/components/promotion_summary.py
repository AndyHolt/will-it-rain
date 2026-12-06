"""Portable, run-specific result of the production-alias decision."""

import json
from pathlib import Path

from pipeline.components.evaluate import EvaluationResult
from pipeline.components.promote import DEFAULT_PRODUCTION_ALIAS, DEFAULT_PROMOTION_EPSILON


def promotion_summary(
    registered_model_resource_name: str,
    evaluation: EvaluationResult,
    promoted: bool,
    *,
    promotion_epsilon: float = DEFAULT_PROMOTION_EPSILON,
    production_alias: str = DEFAULT_PRODUCTION_ALIAS,
) -> dict[str, object]:
    """Record the result of promote(), not a prediction from a second gate."""
    return {
        "schema_version": 1,
        "registered_model_resource_name": registered_model_resource_name,
        "promoted": bool(promoted),
        "production_alias": production_alias,
        "challenger_f1": float(evaluation.challenger.f1),
        "champion_f1": float(evaluation.champion.f1) if evaluation.champion is not None else None,
        "promotion_epsilon": float(promotion_epsilon),
    }


def save_promotion_summary(
    registered_model_resource_name: str,
    evaluation: EvaluationResult,
    promoted: bool,
    path: str | Path,
    *,
    promotion_epsilon: float = DEFAULT_PROMOTION_EPSILON,
    production_alias: str = DEFAULT_PRODUCTION_ALIAS,
) -> None:
    """Write the decision only after promote() has returned successfully."""
    Path(path).write_text(
        json.dumps(
            promotion_summary(
                registered_model_resource_name,
                evaluation,
                promoted,
                promotion_epsilon=promotion_epsilon,
                production_alias=production_alias,
            ),
            indent=2,
            allow_nan=False,
        )
        + "\n",
        encoding="utf-8",
    )
