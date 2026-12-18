# How we work (v2, owner instruction 2026-11-27, live)

This page is the working procedure. It overrides docs/operations/routines.md and older QUEUE.md
rules where they differ. The Laws and hard stops in CLAUDE.md are unchanged.

1. **What to work on.** Run `python tools/next_tasks.py`. It lists the uncertified tasks whose
   dependencies are all certified, ordered by how many tasks wait on each. Take the first one with
   no open PR. Work outside that list (UX polish, items outside the 304) only when nothing on it
   is free.
2. **One task, one PR, one worker.** A worker stays on its task until the PR is ready. A PR with no
   push for 3 hours is continued on the same PR by the next worker; nobody opens a second PR for
   the same item. Split a task only when it cannot fit one PR, into at most three slices named in
   the first PR.
   When a PR adds a gate step or a `ci-verdict` needs entry to ci.yml, it goes in SORTED position
   (by task id for gate steps, by job name for needs entries and job blocks), never at the end of
   the list. Appending at one shared line made any two PRs conflict: on 2026-11-28 the PR for
   FTF-0701 went green and lost the merge to a ci.yml append twice.
   A gate proof step is written `run: python3 "$RUNNER_TEMP/ci_gate_step.py" uv run python3
   tests/tasks/test_x.py`: on a pull request the proof then runs only when the change touches its
   inputs (its test file, a file or module the test names, a suite-wide input, or `ci-full` in the PR
   body); the nightly run on main runs every proof (scripts/ci_gate_step.py).
   The gate job runs as seven legs under the one job id `gate` (GOV-F16): `core` runs every step
   that does not go through ci_gate_step, and p1..p6 share the proof steps by ci/gate-shards.json
   (a new proof lands in p(1 + sha256(path) mod 6) until the next `scripts/ci_gate_shard.py
   --rebalance`); each proof runs in exactly one leg, checked by the coverage step.
   A proof that scans the whole repository (for example the compose isolation check) carries the
   line `# ci-gate: every-change` and runs on every pull request: no changed file can select it.
3. **Before every push.** Run lint, format and type checks, the proving tests the way CI runs
   them, and the mutation gate on the changed modules, locally. CI confirms; it is not the first
   run.
   A draft PR runs the `gate` job only and its `ci-verdict` is red by design: judge a draft by
   `gate`. Mark the PR ready to start the full run; only that run gives a merge verdict.
   **A held PR is a draft.** Only the Control plane holds a PR, by converting it to a draft, and
   only the Control plane marks it ready again. A line in the description is not a hold
   (2026-12-02: a PR with a HOLD line was merged out of order). Read the description before every
   merge, and never push to a branch whose last commits carry another session's trailer.
   **One push per round.** The account runs 20 CI jobs at a time and every push to a PR branch,
   draft or not, starts a run of about 90 job-minutes and cancels the one before it (2026-12-02:
   eleven PRs started about forty runs in four hours and a run waited up to an hour to start).
   Commit locally as often as needed; push when the round is finished: local checks green, the
   independent review done and its fixes applied. No work-in-progress pushes to a draft, no push
   while a run is queued or running unless it is known red for a reason already fixed locally, and
   no push, main merge or reopen to restart a queued run. A red run is reproduced locally first.
   A credential-shaped literal in a test (token, key, password) is generated at run time, never
   quoted: the secret scan reads the branch history too, and the baseline is not for new code.
   A PR that adds a migration is merged by the Control plane only, which assigns its number.
   **Work in progress goes to `wip/<item-id>`.** Worker environments push unpushed commits when a
   turn ends. A branch with no pull request starts no CI run, so commit and push work in progress
   to `wip/<item-id>` and move the PR branch once per finished round
   (`git push origin wip/<item-id>:relay/<item-id>`). Delete the wip branch after the merge.
   **Proofs are wired in the same PR.** A slice that adds a file under tests/tasks,
   tests/integration or tests/security also adds its ci.yml gate step or job (rule 2); a session
   that cannot edit ci.yml sends the lines to the Control plane before the PR opens. A slice whose
   proofs never ran in CI is not merged (2026-12-02: one was, and its integration proof was red
   on the pinned stand-in).
   **A new route is registered in the same PR.** The FTF-1504 suite fails when the app has a
   route-verb its registry does not drive; add the row and its cells with the route.
   **A wiring change updates the page.** When an entry point starts to reach a control, update
   docs/operations/security_architecture.md in the same PR; its test runs on every source change.
   **The mutation gate judges a mutant by the tests that reference its module**
   (scripts/mutation_gate.py): import the module you prove by name in its task test. CI passes the
   task tests the PR changes (`--test`) and every unchanged tests/tasks and tests/reference
   file that references a changed module (`--also-test`). Run it locally with the same two
   lists; a mutant only an integration suite kills needs a task test. An `--also-test` that
   is red before any mutation fails the gate: your change broke a proof you did not edit, so
   fix it. `--drop-red-also-tests` is only for a machine that cannot run that proof; say so
   in the PR (2026-12-02: a dropped red proof reached CI as a red gate).
   **A slow proof may stop early against a mutant, and only then.** The gate sets
   `MUTATION_GATE_MUTANT=1` for a run against a mutant and never for a baseline run. A task test
   may read it to exit non-zero at its first failed check; it must not change a passing run. Use
   it before asking for a longer job limit: the mutation job stops at 120 minutes (90 until
   2026-12-09; three pull requests lost a full run to the old limit with every mutant so far
   killed, the last at 198 of 200, because the same selection ran 17% slower on another runner).
   A proof that waits on a mutant carries its own bound, so a hung mutant dies in seconds and
   not at the gate's 300-second timeout. A diff that generates more mutants than the job's cap
   runs the job's own selection, or the gate uncapped, locally before it is submitted.
   **The gate runs a function's last killer first.** The command that last failed on a mutant
   of the same function runs before the others for that function's next mutants. Which mutants
   survive does not change while each test command's result does not depend on the commands run
   before it (CI's task tests are separate processes that build their own fixtures; for
   commands coupled through a shared file pass `--fixed-order`). So never edit or reorder a
   certified proof only to make the gate faster. Under `MUTATION_GATE_MUTANT=1` a task test may
   also skip its own in-file fault matrix (that matrix proves the proof, not the mutant). Rule 3
   stands: run the gate locally before a push. Only when a full local run would take over an
   hour, a sample of about 20 mutants with the extrapolated time is enough, stated in the PR;
   the job's own run (at most 200 mutants) then judges, and the uncapped run stays with the
   pre-review (2026-12-08: two gates were measured at 98 and 145 minutes with every mutant
   killed, and a two-hour local full run only repeated what the job does).
   **A proof calls the real control.** A proof on the product path never replaces an admission
   or access control with a double. When the certified control refuses the thing being built,
   stop and ask: a control is not widened inside a slice that only needs to pass it
   (2026-12-08: a serving pod and a worker template each met a control written for another
   kind of workload; one got a strict, separately reviewed allowance, the other was held to
   the cluster's own admission instead).
   **A relay PR does not edit docs/certifications/gpu-owed.md, QUEUE.md or PROGRESS.md.** The
   owed-evidence row goes in the PR description; the Control plane writes it at certification
   (2026-12-02: two record PRs conflicted with open slices on those files).
   **A new surface updates the data-flow map.** A PR that adds a route group, a worker entry
   point or sub-command, or an outbound call site updates docs/operations/data_flow_diagrams.md
   in the same PR; its test runs on every source change.
   After merging main, run tests/documentation/test_ftf_1804.py: every imported module under the
   source roots is classified (network, local with a true reason, or runtime with a control) and
   an unclassified import is RED; the derived rows of the page are a generated block, rewritten
   only with `--write` and never by hand. On a conflict in that page take main's block, then
   `--write`.
   **Run what you quote.** A command quoted in a PR description or an owed-evidence row is run
   as written before the push, and its exit code is pasted (2026-12-03: an owed real-GPU command
   had lost its entry point and exited 0 on any host). For a web change the gate is vitest, the
   live suites and every `*-ui-real-api-integration` proof, not the first two alone.
   **No secret on a command line.** A start script, a test or a hook never passes a secret as a
   command argument (`--password`, `--pw`, `-p "$(...)"`, `python -c ... "$secret"`): a command
   line is readable by every process in the container and by users on the node. Use the tool's
   environment or file form (2026-12-03: six start scripts in both placements did this).
   **A proof does not change the environment it runs in.** A test that starts `uv run` passes
   `--no-sync` (2026-12-03: a proof re-synced the shared environment under another proof's extra
   and failed the mutation gate on unmutated code).
   **Run the fast checks before every push.** `mypy .`, `ruff check`, `ruff format --check`, and
   every task and PostgreSQL integration proof the change can reach, on the tree with main merged
   (2026-12-03: one pull request lost two full CI rounds to a pinned migration head and a type
   error that a one-minute local run shows).
   **A migration proof never pins itself as the head.** Assert one head and your revision on its
   chain, plus your own parent; the next migration must not redden your proof.
   **In-place fault runs set `PYTHONDONTWRITEBYTECODE=1`.** A mutant's bytecode with the size and
   modification second of the restored file is otherwise loaded for the next run (2026-12-03: a
   restored tree gave a false local result).
   **A test fixture never adds a compose-shaped file.** The placement proof refuses any it has not
   pinned, and its allow-list is not widened for a test. Start a stand-in from the test with
   `docker run`, or the shipped service with `docker compose run` and a read-only mount; assert it
   is in no shipped file and that nothing is left after teardown.
4. **Review, then merge, then certify.** The worker runs ONE bounded review by a fresh subagent
   that wrote none of the code (docs/operations/l2-review-brief.md), fixes only its numbered
   blocking items, and merges on a green `ci-verdict` as PROVISIONAL. The Control plane then
   certifies with one independent reviewer session. A RETURN is returned work and goes first.
   Only the Control plane assigns a certifier; a certifier takes no request from a producer and
   reports to the Control plane only (Law 4). Before a task is recorded CERTIFIED, its own
   tests/tasks files are run on the record branch.
   Work on a task may start as soon as its dependencies are merged PROVISIONAL; it does not wait
   for their certification (`next_tasks.py` marks those dependencies).
5. **Records.** The PR description is the submission: each clause, its test, and the fault shown
   RED. On certification the Control plane updates docs/spec-matrix.yaml, adds one ledger line and
   runs `sync_certified_status`. Nothing else is written: no shift logs, no progress notes, no
   PROGRESS.md narrative (one status line).
6. **Blocked.** The Control plane decides technical questions the same day under the
   default-resolution rule. Only a CLAUDE.md hard stop goes to the owner, as one dated line in
   QUEUE.md "Owner actions — current".
7. **Fresh base, only when it matters.** A green `ci-verdict` on the PR's head is enough to merge
   unless main has gained, since that head: (a) a change to a file the PR also changes (excepted:
   ci.yml, apps/api/app/main.py and packages/contracts/openapi/*.yaml, where PRs add separate
   blocks and a textual conflict refuses the merge anyway); (b) an
   Alembic migration while the PR adds one too (two heads); or (c) a suite-wide input
   (pyproject.toml, uv.lock, package.json, pnpm-lock.yaml, pnpm-workspace.yaml,
   scripts/ci_policy.py). Only then merge main, push once and wait for the new run. Tracker files
   never count. Unrelated code landing on main does not invalidate a green verdict (2026-11-27: one
   PR went green eight times and could not merge under the old wording); the nightly full run on
   main covers cross-effects.
   An overlap under (a) is checked, not assumed: when the two changes merge cleanly and the
   merged tree's proofs pass locally, the green head merges as it is. A PR that must land after
   another open PR waits for that PR on main, merges main, pushes once, and is merged in order.
   It never merges an open PR's branch: when that PR lands by a merge commit the histories cross
   and GitHub refuses the second merge although git merges cleanly (2026-12-03).
   The Control plane makes that check at merge time. A worker does not merge main into a pull
   request that is green and ready: each push costs a full round. Where the overlap reaches a
   live proof the Control plane cannot run, the worker runs it on a local merge without pushing
   and reports the merged tree's hash, which the Control plane compares with its own.
8. **Capacity.** About five workers at once, on tasks with different parents.
