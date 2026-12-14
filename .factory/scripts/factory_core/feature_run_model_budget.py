from __future__ import annotations

"""Hard upper bounds for authorized production FeatureRun model usage (M0)."""

MAX_FEATURE_RUN_PLANNER_CALLS = 1
MAX_FEATURE_RUN_WORKER_CALLS = 2
MAX_FEATURE_RUN_TOTAL_MODEL_CALLS = 3
MAX_FEATURE_RUN_PARALLEL_WORKERS = 2


class FeatureRunModelBudgetError(Exception):
    """Model call budget exceeded (fail closed; no retry)."""


def assert_feature_run_model_call_budget(
    *,
    planner_attempts: int,
    worker_attempts: int,
) -> None:
    total = planner_attempts + worker_attempts
    if planner_attempts > MAX_FEATURE_RUN_PLANNER_CALLS:
        raise FeatureRunModelBudgetError(
            f"planner model attempts {planner_attempts} exceeds "
            f"{MAX_FEATURE_RUN_PLANNER_CALLS}"
        )
    if worker_attempts > MAX_FEATURE_RUN_WORKER_CALLS:
        raise FeatureRunModelBudgetError(
            f"worker model attempts {worker_attempts} exceeds "
            f"{MAX_FEATURE_RUN_WORKER_CALLS}"
        )
    if total > MAX_FEATURE_RUN_TOTAL_MODEL_CALLS:
        raise FeatureRunModelBudgetError(
            f"total model attempts {total} exceeds {MAX_FEATURE_RUN_TOTAL_MODEL_CALLS}"
        )
