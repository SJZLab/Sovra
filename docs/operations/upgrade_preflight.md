# Upgrade preflight queries

Run these before `alembic upgrade` on a database that already holds data, as a role that is a
superuser or has BYPASSRLS (the Factory's tables force row-level security, so any other role,
even the table owner, sees only the rows of the organization its session names, or none).

Run each block whole, in ONE session, stopping at the first error:
`psql -v ON_ERROR_STOP=1 -f <block.sql>` (or paste the block into one `psql` session with
`\set ON_ERROR_STOP on`). A client that sends each statement on a separate connection drops the
session setting below. Every block guards itself twice:

1. it starts with a `DO` block that raises "upgrade preflight: run as a superuser or a BYPASSRLS
   role" unless the current role is one; this checks the role, not the session, so it holds on
   any connection;
2. then `SET row_security = off;`: in the same session, a role that cannot bypass row-level
   security gets "query would be affected by row-level security policy" from the query itself,
   never a misleading empty result.

Each query only reads. A migration that only adds a CHECK
constraint fails the whole upgrade, changing nothing, if any stored row already breaks the check;
its query lists those rows first, so they can be dealt with on purpose instead of by a failed
release. An empty result means the upgrade can add the constraint.

Each query below is pinned by a proof: if the migration's rule and the query here ever disagree,
the proof fails.

## 0063_case_status_reason_pair (FTF-0615-F1)

Adds `ck_evaluation_case_results_status_reason`: a case's `termination_reason` must be one its
`status` admits (`pass` only `completed`; `model_fail` only the agent's own scored failures; any
other status any reason but a runaway). A row with no termination (recorded before 0060) is not
affected.

The query lists every stored case the check would refuse: exactly the rows for which the check's
condition is false. The condition never evaluates to NULL, so no refused row is missed.

<!-- preflight: 0063_case_status_reason_pair -->
```sql
DO $$
BEGIN
  IF NOT COALESCE((SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user), false) THEN
    RAISE EXCEPTION 'upgrade preflight: run as a superuser or a BYPASSRLS role';
  END IF;
END
$$;
SET row_security = off;
SELECT id, organization_id, project_id, evaluation_run_id, case_id, status, termination_reason
FROM evaluation_case_results
WHERE NOT (
  termination_reason IS NULL
  OR COALESCE(
    (status = 'pass' AND termination_reason IN ('completed'))
    OR (status = 'model_fail' AND termination_reason IN ('error', 'tool_policy_violation', 'loop_detected', 'max_steps_exceeded'))
    OR (status = 'tool_fail' AND termination_reason IN ('completed', 'error', 'preflight_refused', 'tool_policy_denied', 'tool_policy_violation', 'unreported_tool_call', 'reported_call_not_observed', 'case_deadline_exceeded', 'run_deadline_exceeded', 'cancelled', 'adapter_exception', 'adapter_contract_violation', 'halted_after_hung_case', 'halted_after_policy_violation', 'model_request_failed'))
    OR (status = 'infra_error' AND termination_reason IN ('completed', 'error', 'preflight_refused', 'tool_policy_denied', 'tool_policy_violation', 'unreported_tool_call', 'reported_call_not_observed', 'case_deadline_exceeded', 'run_deadline_exceeded', 'cancelled', 'adapter_exception', 'adapter_contract_violation', 'halted_after_hung_case', 'halted_after_policy_violation', 'model_request_failed'))
    OR (status = 'timeout' AND termination_reason IN ('completed', 'error', 'preflight_refused', 'tool_policy_denied', 'tool_policy_violation', 'unreported_tool_call', 'reported_call_not_observed', 'case_deadline_exceeded', 'run_deadline_exceeded', 'cancelled', 'adapter_exception', 'adapter_contract_violation', 'halted_after_hung_case', 'halted_after_policy_violation', 'model_request_failed'))
    OR (status = 'cancelled' AND termination_reason IN ('completed', 'error', 'preflight_refused', 'tool_policy_denied', 'tool_policy_violation', 'unreported_tool_call', 'reported_call_not_observed', 'case_deadline_exceeded', 'run_deadline_exceeded', 'cancelled', 'adapter_exception', 'adapter_contract_violation', 'halted_after_hung_case', 'halted_after_policy_violation', 'model_request_failed'))
    OR (status = 'not_run' AND termination_reason IN ('completed', 'error', 'preflight_refused', 'tool_policy_denied', 'tool_policy_violation', 'unreported_tool_call', 'reported_call_not_observed', 'case_deadline_exceeded', 'run_deadline_exceeded', 'cancelled', 'adapter_exception', 'adapter_contract_violation', 'halted_after_hung_case', 'halted_after_policy_violation', 'model_request_failed')),
    false
  )
)
ORDER BY organization_id, evaluation_run_id, case_id;
```

What to do with a listed row is a decision, not a fix-up: such a row is a recorded result whose
status and reason disagree, which the store already refuses on read since FTF-0615-F1
(`evaluation_run_integrity_failed`). Find out how it was written before changing or removing
anything; never rewrite a status to make the upgrade pass.

Proof: `tests/tasks/test_ftf_0615_f1.py` (PREFLIGHT: the query returns exactly the rows the check
refuses, over every status and reason) and `tests/integration/test_ftf_0615_f1_status_reason.py`
(on PostgreSQL 16: nothing listed where the check holds; the stored row it refuses listed in a
copy without the check).
