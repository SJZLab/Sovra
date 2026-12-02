"""Reads the stored inputs of a compute estimate (FTF-0806) for the worker entry.

One call opens one `tenant_scoped_session_for` unit of work for the organization, so row-level
security decides what the ids can see, and reads:

- the training experiment (FTF-0701), whose stored config must still hash to its `config_sha256`
  (`get_training_experiment` refuses it otherwise; a refusal is a `ValueError` naming its code);
- the project's budget policy (FTF-0403) as `BudgetFacts`; no policy is `None` (the estimate then
  reports the budget as `unknown`, never as within budget);
- the dated cost profile (FTF-1301) as a `RateProfile`; no such profile is `None` (the estimate is
  then BLOCKED `rate_profile_unavailable`, never free).

Importing this module needs `apps/api` on `sys.path`; `workers.training.__main__` adds it for the
`compute-estimate` command only, the same way it does for the lease commands.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from packages.security.boundary_database import create_platform_engine
from sqlalchemy.orm import Session, sessionmaker

from app.auth.tenant_isolation_query_guards import install_tenant_pool_reset_guard
from app.budget.budget_policy_crud import BudgetPolicyNotFoundError, get_budget_policy
from app.costs.cost_profile_crud import CostProfileNotFoundError, get_cost_profile
from app.db.tenant_context import TenantContext, tenant_scoped_session_for
from app.training.training_experiment_store import (
    TrainingExperimentError,
    get_training_experiment,
)
from workers.training.compute_estimation import RateProfile
from workers.training.training_config_schema import BudgetFacts, ResolvedTrainingConfig

__all__ = [
    "DATABASE_URL_ENV",
    "StoredEstimateInputs",
    "load_estimate_inputs",
    "session_factory_from_environment",
]

DATABASE_URL_ENV = "SOVRA_DATABASE_URL"


@dataclass(frozen=True)
class StoredEstimateInputs:
    config: ResolvedTrainingConfig
    budget: BudgetFacts | None
    rate_profile: RateProfile | None


def session_factory_from_environment(env: Mapping[str, str]) -> Callable[[], Session]:
    url = env.get(DATABASE_URL_ENV, "")
    if not url:
        raise ValueError(f"{DATABASE_URL_ENV} is not set")
    engine = create_platform_engine(url)
    install_tenant_pool_reset_guard(engine)
    return sessionmaker(bind=engine)


def load_estimate_inputs(
    session_factory: Callable[[], Session],
    organization_id: uuid.UUID,
    *,
    project_id: uuid.UUID,
    experiment_id: uuid.UUID,
    cost_profile_id: uuid.UUID,
) -> StoredEstimateInputs:
    context = TenantContext(organization_id=organization_id)
    with tenant_scoped_session_for(session_factory, context) as session:
        try:
            experiment = get_training_experiment(session, context, project_id, experiment_id)
        except TrainingExperimentError as refused:
            raise ValueError(f"training experiment refused: {refused.code}") from None
        config = ResolvedTrainingConfig(
            doc=experiment.config_json, config_sha256=experiment.config_sha256
        )
        try:
            policy = get_budget_policy(session, context, project_id)
        except BudgetPolicyNotFoundError:
            budget = None
        else:
            budget = BudgetFacts(
                policy_id=str(policy.id),
                row_version=policy.row_version,
                currency=policy.currency,
                scopes=tuple(policy.scopes_json),
                total=policy.total_amount,
                reserved=policy.reserved_amount,
            )
        try:
            rate = RateProfile.from_record(get_cost_profile(session, context, cost_profile_id))
        except CostProfileNotFoundError:
            rate = None
    return StoredEstimateInputs(config=config, budget=budget, rate_profile=rate)
