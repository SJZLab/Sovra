# Async route handlers: inventory (FTF-H012-P4-F1)

The API serves every request from one uvicorn process with one event loop
(`infra/internal/factory/api.sh`). An `async def` handler runs on that loop. Any synchronous
database query, network read or secret fetch inside it stalls every other request in the
process until it returns, for every tenant. A plain `def` handler runs in FastAPI's threadpool.

`tests/security/async_handler_check.py` keeps this list honest; it runs in the FTF-H012-P4 task
proof (`tests/tasks/test_ftf_h012_p4.py`, part F). It lists every `async def` handler with a
class, and `classify` checks that class against the handler's own body. A new async handler is
RED, and so is a listed handler whose body no longer matches its class, or one that no longer
exists. The route count it walks is pinned at 151. A handler leaves this list when it is fixed.

Classes:
- `no_await_net`: awaits nothing; makes a synchronous network, secret-manager or object-store
  call on the loop.
- `no_await_db`: awaits nothing; makes synchronous database calls on the loop.
- `awaits_then_blocks`: awaits (the request body), then makes a blocking call on the loop.
- `truly_async`: every blocking step is awaited.

The control plane slices the fixes in this order: NET first, then body-then-block, then plain
database.

Counts on main 707b6f471 after FTF-H012-P4-F1: 150 routes, 141 `async def` handlers:
- 10 `no_await_net`
- 60 `awaits_then_blocks` (18 of them reach the network or storage, see their rows)
- 70 `no_await_db`
- 1 `truly_async` (ingestion `create`)

FTF-H012-P4-F1 made the four other ingestion handlers plain `def`.

## FTF-LOOP1A: the ten `no_await_net` handlers are plain `def`

The ten `no_await_net` rows below are now plain `def` handlers: FastAPI runs them in its
threadpool, and their bodies are unchanged. They are `validate` (component binding), `read_parts`,
the three LiteLLM connection handlers, `read_capabilities`, `catalog` and the three review-queue
handlers. `tests/security/async_handler_check.py` pins them in `DEF_HANDLERS`. Counts are now
150 routes and 131 `async def` handlers: 0 `no_await_net`, 60 `awaits_then_blocks`, 70
`no_await_db`, 1 `truly_async`. The rows stay below as the record of what each one blocked on.

FTF-0711-P3 added the training run metrics read route as a plain `def` handler (`run_metrics`,
synchronous database reads, run in the threadpool), so it is not listed: 151 routes, still 131
`async def` handlers.

## Shared mutable state: a standing step for every LOOP slice (control-plane ruling, 2026-12-09)

When a slice moves a handler or a dependency onto a worker thread, it sweeps for the shared mutable
state that handler can reach. Requests that ran one at a time on the loop can now run at once.
The slice's pull request lists what it found and how each item is guarded.

The sweep covers at least the reviewer's list:
- module-level and router-level mutable objects (dicts, lists, sets, caches built in a
  `build_*_router` closure);
- `app.state`;
- `functools` caches;
- `ContextVar`, `threading.local` and `asyncio` use;
- `request.state`;
- clients with internal state.

FTF-LOOP1A's sweep, over the ten handlers and what they call:
- **`model_catalog_routes.catalog`: shared, now guarded.** The router keeps a per-connection
  `LastKnownGoodCatalog` and `CatalogAnomalyDetector` for its whole life (`_registry`).
  - The guards: a router lock for get-or-create; a per-connection lock around every in-memory
    read and write of the pair (`snapshot`, `record`, `current`); and `probe`'s
    `is_call_authorized` read under the same lock.
  - Neither lock is ever held across a network or database call (`tests/tasks/test_ftf_loop1a.py`
    part L).
  - Concurrent requests never update one catalog at once (`tests/integration/test_ftf_loop1a_off_loop.py`
    C1).
  - A held gateway stalls neither the same connection nor another one (C2).
- **The private boundary (`packages/security/privacy_boundary.runtime_private_boundary`):
  set once, then read-only.** `create_app()` loads it at process start, and requests only read it.
- **The session principal resolver and its revocation set:** already behind a `threading.Lock`
  (FTF-0101).
- **Everything else is per request:** the database sessions (`tenant_scoped_session_for`, a fresh
  session from a thread-safe `sessionmaker`), the S3, Argilla, OpenBao and gateway clients, and the
  policies built by their factories.
- **Absent:** no `ContextVar`, `threading.local`, `request.state`, `app.state` or `functools` cache
  is reachable from the ten.

## FTF-LOOP1B1: the storage and mapping `awaits_then_blocks` handlers hand their work to the threadpool

Nine of the 18 network-reaching `awaits_then_blocks` rows below now read the request body on the
loop and then make one call, `await run_in_threadpool(_<name>_off_loop, ...)`. That function holds
the rest of the old body, unchanged. The nine are:
- the mapping handlers `probe`, `worksheets`, `preview`, `propose` and `approve`;
- the upload handlers `create`, `part_urls` and `finalize`;
- the dataset source `create`.

They are listed `truly_async`. Counts are now 150 routes and 131 `async def` handlers: 0
`no_await_net`, 51 `awaits_then_blocks`, 70 `no_await_db` and 10 `truly_async`. LOOP-1B2
(LiteLLM and Argilla) and LOOP-1B3 (GitHub and target connections) take the other nine.

The check now follows a handler's unawaited calls into its router's own closure functions
(`_blocking_calls`). Before, a handler that called its off-loop function directly, without
`run_in_threadpool`, still read as `truly_async`: the classifier skipped nested bodies and saw only
a call to an unknown name. That change reclassified no other handler.

FTF-LOOP1B1's shared-state sweep, over the nine handlers and what they call:
- **Router closures** (`session_factory`, `storage_factory`, `secret_manager_config_factory`,
  `clock`, the upload routes' `load` / `reject_in_new_transaction` / `expire_in_new_transaction`):
  functions and factories only, with no mutable state. Each request builds its own session,
  storage settings and OpenBao configuration.
- **Clients:** `UploadStorageSettings.client()` builds a new `S3Client` on each call.
  `DatasetObjectStorage` is built per request. The OpenBao calls take the per-request
  configuration.
- **Module-level tables** (`_DECISION_ACTION`, `_PROBE_SLOTS`, `_IMPORTER_VERSIONS`, the upload
  content-type tables, the preview's event and type tables): constants, never mutated.
- **`workers/data/normalized_duplicate_detector.py`:** two `functools.lru_cache` memos of pure
  per-character Unicode properties. They are thread-safe in CPython and the same for every caller.
- **The private boundary** (`packages/security/privacy_boundary`), reached by the S3 and OpenBao
  calls: `_RUNTIME` is set once at start and then read-only, and `_REFUSALS` is a bounded `deque`
  whose appends are thread-safe. Both are the same as in FTF-LOOP1A's sweep.
- **Absent:** no `ContextVar`, `threading.local`, `request.state` or `app.state` is reachable from
  the nine.

Found by the certified suite `tests/integration/test_ftf_h011_routes_postgres_s3.py` (I8) once
`approve` ran on threads, and fixed here: the mapping store's locked read
(`dataset_mapping_store._fetch(for_update=True)`) now refreshes the columns a decision writes
(`_DECISION_COLUMNS`, sovra_app's UPDATE grant) once the lock is held. `approve` reads the
mapping unlocked and then again `FOR UPDATE`. On the loop no other decision could commit in
between. On threads one can, and the session's identity map kept the stale `proposed` status, so
every request waiting on the row lock tried to approve again and the database refused it
(`approval_refused`, 409) instead of replaying the winner. Proven by
`tests/integration/test_ftf_loop1b1_off_loop.py` X2 (RED without the refresh) and pinned by
`tests/tasks/test_ftf_loop1b1.py` part L. A first version reloaded the whole row
(`populate_existing`). That broke the certified SQLite proof `tests/tasks/test_ftf_h011_p2.py`
ACC-APPROVE-3: SQLite drops the timezone of `created_at` on reload. Refreshing only the decision
columns keeps the rest of the row as first read. The other locked reads the nine reach (the upload store's)
are each the first read in a fresh session.

Found while proving, not changed here: when the secret manager is unreachable, dataset source
`create` fails with an untyped 500. The route does not map `SecretBackendError`. It is still a
failure, never a success, and typing it as 503 is a separate fix.

## FTF-LOOP1B2: the LiteLLM and Argilla `awaits_then_blocks` handlers hand their work to the threadpool

Four more of the 18 network-reaching `awaits_then_blocks` rows below now read the request body on
the loop and then make one call, `await run_in_threadpool(_<name>_off_loop, ...)`. That function
holds the rest of the old body, unchanged. The four are:
- catalog mapping `write_mapping` and model `probe` (LiteLLM);
- review `create_queue` and `create_export` (Argilla).

They are listed `truly_async`. With FTF-LOOP1B1 also merged, 14 handlers are `truly_async` and
47 are `awaits_then_blocks`. `tests/tasks/test_ftf_loop1b2.py` also refuses a handler that calls
its off-loop function itself.

FTF-LOOP1B2's shared-state sweep, over the four handlers and what they call:
- **The model catalog's per-connection registry** (`_registry`, `_pair_locks`): `probe` now runs
  `_catalog_for` and its locked catalog read on a worker thread. These were guarded by FTF-LOOP1A
  for exactly this (the router lock and the per-connection lock), and no lock is held across a
  database or network call (`tests/tasks/test_ftf_loop1a.py` part L, re-run on this change).
- **Router closures** (`session_factory`, `secret_manager_config_factory`,
  `validation_policy_factory`, `discovery_function`, `openbao_factory`, `storage_factory`,
  `argilla_policy_factory`): factories only. Each request builds its own session, OpenBao
  configuration, policy, storage settings, Argilla transport and owner API.
- **Module-level tables** in the four modules (error-code maps, field sets, regexes): constants,
  never mutated.
- **The private boundary** (`_RUNTIME`, `_REFUSALS`): as in FTF-LOOP1A and FTF-LOOP1B1.
- **Absent:** no `ContextVar`, `threading.local`, `request.state`, `app.state` or `functools`
  cache in `apps/api/app/reviews`, `apps/api/app/litellm` or `packages/litellm_client`.

Locked reads the four reach (a Control-plane DoD clause since FTF-LOOP1B1's stale-row finding):
- **`model_catalog_mapping_store.get_entry(for_update=True)`** (`write_mapping`): the first read
  of the entry in its session, so no stale row. When the alias has no entry yet there is nothing to
  lock, and racing first mappings collide on the insert. The store already maps that collision to
  409 `catalog_version_conflict`, so no database error or second entry results. Proven through the
  route by `tests/integration/test_ftf_loop1b2_off_loop.py` W: 8 identical mappings at once, one
  changed, the rest unchanged or 409, one entry and one change row.
- **`artifact_crud`'s locked read:** already `populate_existing`, and not on these handlers' write
  path (`write_mapping` reads the artifact unlocked).
- **`dataset_quality_store.load_resolved_quality_report`** (`create_queue`, `create_export`): the
  first read of the report in its session.
- **The review stores' own locks** (`FOR UPDATE` / `FOR UPDATE NOWAIT`): raw SQL, which bypasses
  the ORM identity map.
- **`dataset_mapping_store`:** these handlers call only `resolve_approved_mapping`, which takes no
  lock.

## FTF-LOOP1B3: the GitHub and target-connection `awaits_then_blocks` handlers, and the GitHub threads

The last five network-reaching `awaits_then_blocks` rows below now read the request body on the
loop and then make one awaited call holding the rest of the old body, unchanged:
- GitHub `list_branches_endpoint`, `resolve_ref_endpoint`, `list_repositories` and `capture`, through
  `run_github_off_loop` (app/target_connectors/github_threads.py);
- target connection `create`, through `run_in_threadpool`.

All five are listed `truly_async`. Counts are now 150 routes and 131 `async def` handlers: 0
`no_await_net`, 42 `awaits_then_blocks`, 70 `no_await_db` and 19 `truly_async`. The 42 left in
`awaits_then_blocks` make only database calls; none reaches the network or storage.

**The GitHub threads (Control-plane bound, 2026-12-17).**
- **Why:** a held GitHub request keeps its worker thread until the GitHub client gives up. Each
  request is bounded by a 30 s per-read timeout, a 60 s header deadline and its body budget (120 s
  per GitHub GET in the bounds below), and a capture makes up to four. With 40 captures held,
  anyio's shared default limiter (40 workers) was exhausted: the other organization's
  dataset-source `create`, an off-loop handler of another family, timed out (measured on a real
  server).
- **The fix:** the four GitHub handlers run on their own `GITHUB_THREAD_LIMIT` = 8 threads.
  - A request past the bound waits on the loop, holding no thread, for at most
    `GITHUB_CAPACITY_WAIT_S` = 30 s. It then answers a typed 503 `github_capacity_exhausted`.
  - Two limiters: a gate acquired under the deadline, and the limiter the thread call runs under,
    which only a gate holder reaches.
- **Proven by:**
  - `tests/integration/test_ftf_loop1b3_off_loop.py` B/B2/B3: 40 captures in flight, 8 at GitHub,
    32 waiting, the other family answered in 0.01 s; after 30 s the 32 answer the typed 503 and
    the 8 held ones are unaffected;
  - `tests/tasks/test_ftf_loop1b3.py` part K, which pins both constants.
- The bound is per API process. With several uvicorn workers, each has its own 8 GitHub threads.
- Target connection `create` (OpenBao, a 5 s client timeout) stays on the default pool.

FTF-LOOP1B3's shared-state sweep, over the five handlers and what they call:
- **`github_threads._GATE` / `_THREADS`:** the only new shared state, by design. They are anyio
  capacity limiters, safe for concurrent use.
- **Router closures** (`session_factory`, `github_api_base_url_factory`,
  `github_connection_policy_factory`, `secret_manager_config_factory`): factories only. Each
  request builds its own session, GitHub client, policy and OpenBao configuration.
- **Module-level tables:** constants.
- **The private boundary** (`_RUNTIME`, `_REFUSALS`): as in FTF-LOOP1A.
- **Absent:** no `ContextVar`, `threading.local`, `request.state`, `app.state` or `functools` cache
  in `apps/api/app/target_connectors`, the GitHub connector or what they import.

Locked reads and check-then-insert (Control-plane DoD):
- No module these handlers import uses an ORM `with_for_update`.
- **`capture`:** not check-then-insert. It appends an immutable snapshot row, and `supersedes`
  only references an existing one, with no uniqueness on it.
- **Target `create`:** not check-then-insert. It does no pre-check; the database's unique constraint
  on (project, display name) refuses a duplicate.

Found while proving, not changed here (follow-ups the Control plane logged):
- **FTF-LOOP-F1:** the four GitHub handlers do not map a dropped GitHub connection
  (`http.client.RemoteDisconnected`) and answer an untyped 500. It should be a typed 502
  `github_unavailable`.
- **FTF-LOOP-F2:** target `create` maps neither `SecretBackendError` (500, should be 503) nor the
  display-name unique violation (500, should be 409). Both happen sequentially and concurrently
  alike.

## Dependencies (LOOP-0)

A dependency runs before the handler it guards, on the loop when it is `async def`. The check now
walks every dependency reachable from a route (`route.dependant`, recursively), lists each async
one in `ASYNC_DEPENDENCIES` with its class, and pins the number of distinct dependencies (3). A
dependency may only be `truly_async` or `inert` (awaits nothing, calls nothing but reading a
header and refusing): none may block. The role lookup (`role_lookup` / `lookup_org_role`, a
PostgreSQL query) is a `DB_CALLS` entry.

| dependency | routes | before LOOP-0 | after |
|---|---|---|---|
| `rbac_middleware.require_role` | 144 | awaits the body, then the role lookup on the loop | `truly_async`: the lookup in the threadpool |
| `my_role_routes._member_of_path_organization` | 1 | awaits nothing, the role lookup on the loop | plain `def` (threadpool) |
| `evaluation_case_routes._reject_oversized_body` | 2 | awaits nothing, reads `Content-Length` | `inert`, unchanged |

The principal resolver called inside the guards (`SessionPrincipalResolver`) is CPU only: a
signature check and an in-memory revocation set.

Thread pool after LOOP-0 (measured in tests/integration/test_loop_0_role_lookup_off_loop.py, H3):
a held role lookup occupies one worker thread for as long as PostgreSQL holds it (no statement or
lock timeout yet: LOOP-2). With 40 held at once (anyio's default limiter), 15 wait inside
PostgreSQL on the API's 15 connections (measured: pg_locks and pg_stat_activity; the SQLAlchemy
pool is 5 + 10 overflow). Inferred, not measured: the other 25 hold a worker thread while waiting
for a pool connection, and would fail after pool_timeout (30 s); the proof releases the lock
sooner, so that failure is not exercised. A request the guard settles on the loop
(401, 400, 403 tenant_mismatch) is still answered at once; any request that needs a worker thread
(another role lookup, a plain `def` handler such as `/auth/session`) waits until one frees. The
pool and limiter sizing is LOOP-5.

## Bounds used in the worst-case column

Each value was traced in the code (read-only research, FTF-H012-P4-F1).

- **Database:** no `statement_timeout`, `lock_timeout` or `idle_in_transaction_session_timeout`
  is set on the app's sessions (`app/main.py:238`, `packages/security/boundary_database.py`).
  The only wait that is bounded is SQLAlchemy's pool checkout, 30 s. So a database-only
  handler has **no app-level bound**.
- **OpenBao (S):** `packages/litellm_client/secret_manager_integration.py`:
  - 3 attempts × (60 s header deadline + 60 s fetch body) = 360 s.
  - Under a private boundary the body budget is the 300 s stream budget, so 1,080 s.
  - A 429/5xx `Retry-After` is slept **uncapped** (`:406`), so strictly unbounded.
- **LiteLLM gateway:** 60 s + 60 s = 120 s per call; a streamed call has a 600 s body budget.
- **S3 / SeaweedFS:** 30 s per socket operation. Hard cap per request is 60 s + 21,600 s
  (`STORAGE_BODY`).
- **Argilla:** 30 s total per call, no retry. `list_records` reads up to 10,001 pages of 10.
- **GitHub REST:** 120 s per GET.
- **DNS:** `getaddrinfo` runs before any watchdog, so no app timeout covers it.

## Beyond the handlers (seen while classifying; not fixed here)

- The `require_role` dependency (`app/auth/rbac_middleware.py:217`) is `async def`. It awaits
  the body on mutating methods, then runs the synchronous `role_lookup` database query on the
  event loop. This happens for every guarded request, including the now-`def` ingestion
  handlers. The check above covers handlers, not dependencies.
- Two other async dependencies await nothing: `my_role_routes._dependency` and
  `evaluation_case_routes._reject_oversized_body`.
- `run` and `create` steps (up to 240 s each) now share anyio's default threadpool of 40 with
  every other `def` handler. About 40 concurrent `/run` calls would starve the rest; a dedicated
  limiter is worth slicing.

## The list

| file (apps/api/) | handler | class | what it blocks on | worst case it can block the loop |
|---|---|---|---|---|
| `app/component_bindings/component_binding_routes.py` | `validate` | `no_await_net` | one component health GET inside the DB transaction | 120 s (60 s headers + 60 s body) |
| `app/datasets/direct_object_storage_upload_routes.py` | `read_parts` | `no_await_net` | S3 ListMultipartUploads + ListParts pages (no client page cap) | (1 + pages) x one S3 request (30 s per socket op when silent; 21,660 s hard cap each); no overall cap |
| `app/litellm/connection_routes.py` | `models` | `no_await_net` | OpenBao secret + /v1/models + /model/info (discover_models) | ~600 s (1,320 s with a boundary); unbounded via Retry-After |
| `app/litellm/connection_routes.py` | `registration_capability` | `no_await_net` | OpenBao secret + GET /user/info | S + 120 s = ~480 s (1,200 s); unbounded via Retry-After |
| `app/litellm/connection_routes.py` | `validate` | `no_await_net` | OpenBao secret + GET /v1/models + GET /model/info (gateway) | S + 2 x 120 s = ~600 s (1,320 s with a boundary); unbounded via Retry-After |
| `app/litellm/model_capability_routes.py` | `read_capabilities` | `no_await_net` | discover_models (OpenBao + 2 gateway calls) | ~600 s (1,320 s); unbounded via Retry-After |
| `app/litellm/model_catalog_routes.py` | `catalog` | `no_await_net` | discover_models + two enrichment calls (3 OpenBao reads, 4 gateway calls) | 3S + 4 x 120 s = ~1,561 s (3,721 s with a boundary); unbounded via Retry-After |
| `app/reviews/review_queue_routes.py` | `list_items` | `no_await_net` | scope_endpoint (DNS + OpenBao), then one Argilla get_record per item | S + items x 30 s; unbounded via DNS and Retry-After |
| `app/reviews/review_queue_routes.py` | `reconcile` | `no_await_net` | DNS + OpenBao, then list_records (<= 10,001 Argilla pages) + get_record per candidate | <= (10,001 + candidates) x 30 s + S; unbounded via DNS and Retry-After |
| `app/reviews/review_queue_routes.py` | `sync_reviewers` | `no_await_net` | DNS + OpenBao, then per reviewer Argilla calls and store_secret_ref | no overall cap; grows with the reviewer count |
| `app/artifacts/artifact_routes.py` | `create` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/artifacts/artifact_routes.py` | `update` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/budget/budget_policy_routes.py` | `create` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/budget/budget_policy_routes.py` | `release` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/budget/budget_policy_routes.py` | `reserve` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/budget/budget_policy_routes.py` | `revise` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/component_bindings/component_binding_routes.py` | `create` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/component_bindings/component_binding_routes.py` | `update` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/costs/cost_profile_routes.py` | `create` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/datasets/dataset_mapping_routes.py` | `approve` | `awaits_then_blocks` | body, then a preview read of the stored object (S3, 30 s deadline) inside the DB transaction | 30 s + one in-flight S3 request (~90 s in practice; 21,690 s hard) |
| `app/datasets/dataset_mapping_routes.py` | `preview` | `awaits_then_blocks` | body, then a preview read of the stored object (S3, 30 s deadline) inside the DB transaction | 30 s + one in-flight S3 request (~90 s in practice; 21,690 s hard) |
| `app/datasets/dataset_mapping_routes.py` | `probe` | `awaits_then_blocks` | body, then a preview read of the stored object (S3, 30 s deadline) inside the DB transaction | 30 s + one in-flight S3 request (~90 s in practice; 21,690 s hard) |
| `app/datasets/dataset_mapping_routes.py` | `propose` | `awaits_then_blocks` | body, then a preview read of the stored object (S3, 30 s deadline) inside the DB transaction | 30 s + one in-flight S3 request (~90 s in practice; 21,690 s hard) |
| `app/datasets/dataset_mapping_routes.py` | `reject` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/datasets/dataset_mapping_routes.py` | `worksheets` | `awaits_then_blocks` | body, then a preview read of the stored object (S3, 30 s deadline) inside the DB transaction | 30 s + one in-flight S3 request (~90 s in practice; 21,690 s hard) |
| `app/datasets/dataset_quality_routes.py` | `resolve` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/datasets/dataset_source_connection_routes.py` | `authorize` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/datasets/dataset_source_connection_routes.py` | `create` | `awaits_then_blocks` | body, then up to 2 store_secret_ref (4 OpenBao requests) inside the DB transaction | 4S = ~1,441 s (4,321 s with a boundary); unbounded via Retry-After |
| `app/datasets/dataset_source_connection_routes.py` | `update` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/datasets/dataset_split_manifest_routes.py` | `approve` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/datasets/dataset_split_manifest_routes.py` | `reject` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/datasets/direct_object_storage_upload_routes.py` | `create` | `awaits_then_blocks` | body, then CreateMultipartUpload inside the DB transaction | one S3 request (21,660 s hard cap); DB unbounded |
| `app/datasets/direct_object_storage_upload_routes.py` | `finalize` | `awaits_then_blocks` | body, then verify_and_complete: list, ListParts, Complete, HEAD, a full GET of up to 10 GiB | dominated by the full GET: 60 + 21,600 s; no overall cap |
| `app/datasets/direct_object_storage_upload_routes.py` | `part_urls` | `awaits_then_blocks` | body, then find_upload_id (S3); 3 more S3 requests when expired | 1-4 S3 requests |
| `app/evaluation/evaluation_case_routes.py` | `import_batch` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/evaluation/evaluation_case_routes.py` | `patch_one` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/evaluation/evaluation_suite_routes.py` | `create` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/evaluation/evaluation_suite_routes.py` | `lock_endpoint` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/evaluation/evaluation_suite_routes.py` | `update` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/litellm/connection_routes.py` | `create` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/litellm/connection_routes.py` | `update` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/litellm/model_catalog_mapping_routes.py` | `write_mapping` | `awaits_then_blocks` | body, then a fresh discover_models before the write | ~600 s (1,320 s); unbounded via Retry-After |
| `app/litellm/model_catalog_routes.py` | `probe` | `awaits_then_blocks` | body, then OpenBao secret + one POST /v1/chat/completions (streaming: 600 s body budget) | ~480 s; streaming ~1,020 s (1,200 / 1,740 s with a boundary); unbounded via Retry-After |
| `app/model_versions/model_import_routes.py` | `enqueue` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/model_versions/model_role_routes.py` | `assign` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/model_versions/model_role_routes.py` | `revoke` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/model_versions/model_version_routes.py` | `create` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/projects/project_routes.py` | `create` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/projects/project_routes.py` | `ui_state` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/projects/project_routes.py` | `update` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/reviews/review_export_routes.py` | `create_export` | `awaits_then_blocks` | body, then DNS + OpenBao, two Argilla reads (<= 10,001 pages each), an S3 dataset read (3,600 s) and a put_object | no overall cap; grows with the record count |
| `app/reviews/review_queue_routes.py` | `create_queue` | `awaits_then_blocks` | body, then DNS + OpenBao + S3 dataset read (3,600 s deadline) + Argilla push (3 attempts; up to 10,001 list pages + create batches) | no overall cap; grows with the record count (each Argilla call <= 30 s) |
| `app/reviews/review_queue_routes.py` | `respond` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/target_connectors/agent_manifest_routes.py` | `create` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/target_connectors/agent_manifest_routes.py` | `lock_endpoint` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/target_connectors/agent_manifest_routes.py` | `submit_for_review_endpoint` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/target_connectors/agent_manifest_routes.py` | `update_content` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/target_connectors/discovered_agent_candidate_routes.py` | `create` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/target_connectors/github_branch_ref_routes.py` | `list_branches_endpoint` | `awaits_then_blocks` | body, then 1 GitHub GET inside the DB transaction | 120 s |
| `app/target_connectors/github_branch_ref_routes.py` | `resolve_ref_endpoint` | `awaits_then_blocks` | body, then 1 GitHub GET inside the DB transaction | 120 s |
| `app/target_connectors/github_repository_listing_routes.py` | `list_repositories` | `awaits_then_blocks` | body, then 1 GitHub GET inside the DB transaction | 120 s |
| `app/target_connectors/github_source_snapshot_routes.py` | `capture` | `awaits_then_blocks` | body, then up to 4 GitHub REST GETs inside the DB transaction | 4 x 120 s = 480 s |
| `app/target_connectors/manifest_evidence_routes.py` | `create` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/target_connectors/target_application_connection_routes.py` | `create` | `awaits_then_blocks` | body, then store_secret_ref (2 OpenBao requests) inside the DB transaction | 2S = ~720 s (2,160 s); unbounded via Retry-After |
| `app/target_connectors/target_application_connection_routes.py` | `update` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/target_connectors/target_source_snapshot_routes.py` | `create` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/tools/tool_definition_routes.py` | `create` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/tools/tool_definition_routes.py` | `edit` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/training/training_estimate_routes.py` | `estimate` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/training/training_experiment_routes.py` | `create_experiment` | `awaits_then_blocks` | body, then synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/artifacts/artifact_routes.py` | `accept` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/artifacts/artifact_routes.py` | `archive` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/artifacts/artifact_routes.py` | `get_one` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/artifacts/artifact_routes.py` | `list_all` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/artifacts/artifact_routes.py` | `ready` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/artifacts/artifact_routes.py` | `revoke` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/auth/my_role_routes.py` | `my_role` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/budget/budget_policy_routes.py` | `get_one` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/budget/budget_policy_routes.py` | `history` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/component_bindings/component_binding_routes.py` | `component_status` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/component_bindings/component_binding_routes.py` | `get_one` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/component_bindings/component_binding_routes.py` | `list_all` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/costs/cost_profile_routes.py` | `get_one` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/costs/cost_profile_routes.py` | `list_one` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/costs/cost_profile_routes.py` | `search` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/costs/cost_profile_routes.py` | `verify` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/datasets/dataset_mapping_routes.py` | `list_mappings` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/datasets/dataset_mapping_routes.py` | `read_mapping` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/datasets/dataset_quality_routes.py` | `read_issue` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/datasets/dataset_quality_routes.py` | `read_issues` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/datasets/dataset_quality_routes.py` | `read_report` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/datasets/dataset_quality_routes.py` | `read_resolutions` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/datasets/dataset_routes.py` | `get_one` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/datasets/dataset_routes.py` | `list_all` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/datasets/dataset_source_connection_routes.py` | `get_one` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/datasets/dataset_source_connection_routes.py` | `list_all` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/datasets/dataset_source_connection_routes.py` | `revoke` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/datasets/dataset_split_manifest_routes.py` | `list_manifests` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/datasets/dataset_split_manifest_routes.py` | `read_manifest` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/datasets/direct_object_storage_upload_routes.py` | `read_one` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/evaluation/evaluation_case_routes.py` | `get_one` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/evaluation/evaluation_case_routes.py` | `list_page` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/evaluation/evaluation_run_routes.py` | `get_engine_evidence` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/evaluation/evaluation_suite_routes.py` | `get_one` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/evaluation/evaluation_suite_routes.py` | `list_all` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/litellm/connection_routes.py` | `get_one` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/litellm/connection_routes.py` | `list_all` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/litellm/connection_routes.py` | `revoke` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/litellm/model_catalog_mapping_routes.py` | `read_changes` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/litellm/model_catalog_mapping_routes.py` | `read_mapping` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/model_versions/model_import_routes.py` | `get_one` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/model_versions/model_import_routes.py` | `list_all` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/model_versions/model_role_routes.py` | `actions` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/model_versions/model_role_routes.py` | `list_assignments` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/model_versions/model_version_routes.py` | `get_one` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/model_versions/model_version_routes.py` | `list_all` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/projects/project_routes.py` | `archive` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/projects/project_routes.py` | `get_one` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/projects/project_routes.py` | `list_all` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/reviews/review_export_routes.py` | `get_export` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/reviews/review_export_routes.py` | `list_exports` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/reviews/review_queue_routes.py` | `get_queue` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/reviews/review_queue_routes.py` | `list_queues` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/target_connectors/agent_manifest_routes.py` | `get_one` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/target_connectors/agent_manifest_routes.py` | `list_all` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/target_connectors/discovered_agent_candidate_routes.py` | `get_one` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/target_connectors/discovered_agent_candidate_routes.py` | `list_all` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/target_connectors/discovered_agent_candidate_selection_routes.py` | `select` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/target_connectors/manifest_evidence_routes.py` | `get_one` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/target_connectors/manifest_evidence_routes.py` | `list_all` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/target_connectors/target_application_connection_routes.py` | `get_one` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/target_connectors/target_application_connection_routes.py` | `list_all` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/target_connectors/target_application_connection_routes.py` | `revoke` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/target_connectors/target_source_snapshot_routes.py` | `get_one` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/target_connectors/target_source_snapshot_routes.py` | `list_all` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/tools/critical_behavior_requirement_routes.py` | `list_requirements` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/tools/tool_definition_routes.py` | `get_one` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/tools/tool_definition_routes.py` | `list_all` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/training/training_experiment_routes.py` | `get_experiment` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/training/training_experiment_routes.py` | `list_experiments` | `no_await_db` | synchronous database work (SQLAlchemy session) | no app-level bound: no statement_timeout / lock_timeout on the app's sessions (pool checkout waits up to 30 s) |
| `app/datasets/dataset_source_ingestion_routes.py` | `create` | `truly_async` | body only; the snapshot pin runs in the threadpool | n/a: nothing blocks the loop |

## FTF-LOOP-2-T: a bounded lock wait in the API process

**Change.**
- The API process's one engine (`apps/api/app/main.py`) connects with `options=-c lock_timeout=5000` (`app/db/database_busy.py`, `api_engine_connect_args`).
- A lock wait that reaches the bound (SQLSTATE 55P03), or a pool with no free connection within its `pool_timeout` (SQLAlchemy defaults: pool_size 5, max_overflow 10, pool_timeout 30 s), answers 503 `database_busy` with `Retry-After: 5`, through app-level handlers.
- Any other database error is unchanged (a 500).
- Not changed:
  - workers' engines and the shared `create_platform_engine`;
  - the `sovra_app` role (no `ALTER ROLE`): workers' blocking advisory locks keep waiting, on purpose;
  - `statement_timeout`: follow-up **FTF-LOOP-2-T-F1** evaluates it (exports and long reads).

**Why.** Before this, nothing bounded a lock wait on an app session: no lock_timeout or statement_timeout on the engine, role or database, so PostgreSQL's default 0 applied. A request behind a stuck transaction kept its pooled connection, and the event loop or a threadpool token, for as long as that transaction lived. LOOP-2 moves DB handlers onto the shared 40-token limiter, which is safe only if a held lock cannot pin a thread indefinitely.

**Lock-wait sweep, every lock wait reachable in the API process.** The effect of a 55P03 after 5 s:
- Every API path runs inside `tenant_scoped_session_for` (`except BaseException: rollback; raise`), so a timed-out statement rolls back its own transaction.
- Routes catch typed domain errors only, so a 55P03 reaches the 503 handler. In particular, `OperationalError` is not a `ValueError`.
- `model_role_crud.assign_role` (:179) and `training_experiment_store` (:608) catch `DBAPIError` but re-raise anything without the expected constraint name, which includes a 55P03.

| Lock site | Entry point (API process) | 55P03 after 5 s | False FAILED? |
|---|---|---|---|
| evaluation_case_store `_load_suite`/`_fetch_case` FOR UPDATE | evaluation_case import_batch, patch_one | 503, rolled back | no |
| evaluation_suite_lock_gate `lock_suite_row` | evaluation_suite lock_endpoint | 503, suite stays draft (the lock comes before the savepoint) | no |
| training_experiment_store `_locked_project` | create_experiment | 503 | no |
| model_role_crud `revoke_role` FOR UPDATE, `assign_role` unique insert | model_role revoke, assign | 503 | no |
| dataset_source_ingestion_store `_fetch` FOR UPDATE: claim | ingestion run (claim) | 503, no lease taken | no |
| same, `_fenced` (commit_progress / release / complete) | ingestion run (steps) | caught by the service's `except Exception` (dataset_source_ingestion_service.py:879): recorded **blocked**, transient, code `internal_error`, retried by the next run; earlier committed pages kept by design | no: blocked, never failed. Generic label, see below |
| same, `request_cancel` | ingestion cancel | 503 | no |
| dataset_split_manifest_store `_fetch_manifest` FOR UPDATE | split_manifest approve, reject | 503 | no |
| dataset_upload_store `_fetch_session` / `expire_open_sessions` FOR UPDATE | upload finalize / part_urls (also from ingestion completion, review export) | 503. The session stays open and a retry re-verifies idempotently. No rejection or expiry is recorded | no |
| dataset_quality_store `submit_resolutions` | dataset_quality resolve | 503 | no |
| dataset_mapping_store `_fetch` FOR UPDATE | dataset_mapping approve, reject | 503 | no |
| model_catalog_mapping_store `get_entry` FOR UPDATE | write_mapping | 503 | no |
| artifact_crud `_fetch_or_raise(lock=True)` | artifact update, accept, revoke, ready, archive | 503 | no |
| review_export_store `_run` FOR UPDATE NOWAIT | review export create | NOWAIT fails at once; already mapped to `export_in_progress` (lock_timeout does not apply) | no |
| review_export_store `_read` FOR SHARE, upload-session lock, `_record_stop`, `_claim` ON CONFLICT | review export create | `except BaseException` best-effort aborts objects, re-raise → 503; the export stays **pending** (only a non-transient `_Stop` records failed) | no |
| review_queue_store `_existing_queue` FOR UPDATE; `submit_review_response` FOR UPDATE / FOR SHARE (before the Argilla write) | review queue create, respond | 503, nothing written anywhere | no |
| review_queue_store `reconcile_review_queue` FOR UPDATE (one transaction per item) | review queue reconcile | 503; items already marked drift stay (they are real drift); the final reconciled audit is not written | no |
| argilla_identity_store `sync_workspace_membership`: the Argilla add, then INSERT … ON CONFLICT on argilla_workspace_members (the row a `submit_review_response` FOR SHARE can hold across its Argilla call) | review queue sync_reviewers | 503 after 5 s with the Argilla membership added and the row not written; a retried sync converges (the add is idempotent) | no |
| argilla_identity_store revoke: `UPDATE argilla_reviewer_identities` | review queue revoke | 503 before any external call; nothing changed | no |
| model_import_validation (:236, :387 advisory, :466) and model_import_weights_validation (:618, :663 advisory) | **no production caller** (tests only) | `_finish` rolls back, so no FAILED. Dormant: `claim_model_import_job`'s `except DBAPIError` (:301) would map a 55P03 to `job_already_claimed`, a wrong refusal but not a failure. Follow-up **FTF-LOOP-2-T-F2** | no (dormant) |
| dataset_split_manifest_store `_freeze_proposal`; mlflow durable_outbox | no API caller | n/a | no |
| compute/lease_heartbeat_store, workers/training/adapter_package_registration (advisory) | workers only, on their own engines | unaffected (no lock_timeout) | no |

Implicit waits are bounded too: a plain UPDATE on a locked row, a unique-index insert colliding with an uncommitted row, ON CONFLICT. They follow the same rollback → 503 path. No `LOCK TABLE`, session-level advisory lock, `SKIP LOCKED` or SERIALIZABLE retry exists on the API engine. There is no API-process background task. `upload_sweeper` is a separate CLI with its own engine, running SELECTs only.

**Proofs.**
- `tests/tasks/test_ftf_loop2t.py`: options, constants, main.py wiring, the handlers' mapping, and everything else still a 500.
- `tests/integration/test_ftf_loop2t_database_busy.py`:
  - the real `create_app()` engine reports `lock_timeout` 5 s;
  - a held row lock gives 503 at about 5 s, the row unchanged, then 200;
  - with the pool exhausted, another organization gets 503 within the pool bound and the holder 503 at the lock bound.

**Follow-ups.**
- FTF-LOOP-2-T-F1: evaluate `statement_timeout` for the API engine (exports and long reads).
- FTF-LOOP-2-T-F2: the dormant `except DBAPIError` in `model_import_validation.claim_model_import_job` (:301) maps any database error, a 55P03 included, to `job_already_claimed`.
- FTF-LOOP-2-T-F3: a busy-database fallback page for the OIDC login callback. It is a top-level navigation, so a 503 there shows raw JSON.
- FTF-LOOP-2-T-W (the next slice): web screens that show the raw `database_busy` code; the ingestion service's `internal_error` label becomes `database_busy`.
- FTF-LOOP-2-T-W2: the generic >= 500 unification, deliberately not in T-W (Control plane, option A): every 5xx with an unmapped code would show the shared server text. That changes 25 certified expectations in 11 web specs, among them deliberate pins (ux06's raw English code, 0500a's verbatim English detail, 0516/0520's "does not recognise (code)" reference, ux06's "Press Load cases again"). Each needs a Law 15 old/new/why decision.

## FTF-LOOP2-B1: the project, cost-profile and budget handlers off the event loop

**Change.** Eight `awaits_then_blocks` handlers read the request body on the loop, then make one call: `await run_in_threadpool(_<name>_off_loop, ...)`. That plain `def` holds the rest of the old body unchanged. The handlers are:
- project `create`, `update` and `ui_state`;
- cost profile `create`;
- budget policy `create`, `revise`, `reserve` and `release`.

They share the default anyio limiter (40 tokens). The bound on a stuck lock is LOOP-2-T's `lock_timeout` (503 `database_busy`).

Counts are now:
- 151 routes, 131 `async def` handlers;
- 34 `awaits_then_blocks`, 70 `no_await_db`, 0 `no_await_net`, 27 `truly_async`.

**Batch 0 classification.** Each of the 42 handlers that were still `awaits_then_blocks` was traced, through its own calls and the factories `main.py` injects, to decide whether it reaches anything besides the app's PostgreSQL. All eight above are database-only: their stores and the audit writer only use the session. The other 34 are in the table below. A handler that reaches a network peer moves in its own LOOP-2N slice with a bounded gate, as in 1B3, and gets a plan first.

| Module (`app/...`) | Handlers | Class | Evidence | Batch |
|---|---|---|---|---|
| `artifacts/artifact_routes` | create, update | database-only | `create_artifact`, `update_artifact` | B4 |
| `component_bindings/component_binding_routes` | create, update | database-only | `create_component_binding`, `update_component_binding`. The URL check is shape only and the boundary manifest is a file read; the health probe and `socket`/`ssl` use are in the plain-`def` `validate` only | B4 |
| `datasets/dataset_mapping_routes` | reject | database-only | `reject_dataset_mapping`, request replay records; `storage_factory` unused here | B2 |
| `datasets/dataset_quality_routes` | resolve | database-only | `submit_resolutions` and the pure quality engine | B2 |
| `datasets/dataset_source_connection_routes` | authorize, update | database-only | `authorize_dataset_source_purpose`, `update_dataset_source_connection`; the OpenBao write is create-only (already off-loop) | B2 |
| `datasets/dataset_split_manifest_routes` | approve, reject | database-only | `approve_split_manifest`, `reject_split_manifest`, `record_split_request` | B2 |
| `evaluation/evaluation_case_routes` | import_batch, patch_one | database-only | `import_cases`, `update_case` | B3 |
| `evaluation/evaluation_suite_routes` | create, update, lock_endpoint | database-only | `create_evaluation_suite`, `update_evaluation_suite`, `lock_validated_evaluation_suite` | B3 |
| `litellm/connection_routes` | create, update | database-only | `create_connection`, `update_connection` (`validate_base_url` is `urlsplit` only); the secret, validation and capability factories are called only by the plain-`def` routes | B5 |
| `model_versions/model_import_routes` | enqueue | database-only | `create_model_import_job`; no Temporal client in its graph | B5 |
| `model_versions/model_role_routes` | assign, revoke | database-only | `assign_role`, `revoke_role` | B5 |
| `model_versions/model_version_routes` | create | database-only | `create_model_version` | B5 |
| `reviews/review_queue_routes` | respond | **network peer** | DNS through `scope_endpoint` → `resolve_and_validate` → `socket.getaddrinfo` (outbound_guard.py:169); OpenBao reads (`resolve_secret_ref`); Argilla `create_user` and the response write (argilla_identity_store.py:333, review_queue_store.py:933), all inline on the loop | LOOP-2N-1 (own slice, plan first) |
| `target_connectors/agent_manifest_routes` | create, update_content, submit_for_review_endpoint, lock_endpoint | database-only | the agent manifest CRUD | B6 |
| `target_connectors/discovered_agent_candidate_routes` | create | database-only | `create_discovered_agent_candidate` | B6 |
| `target_connectors/manifest_evidence_routes` | create | database-only | `create_manifest_evidence` | B6 |
| `target_connectors/target_application_connection_routes` | update | database-only | `update_target_application_connection`; the OpenBao write is create-only | B6 |
| `target_connectors/target_source_snapshot_routes` | create | database-only | `create_target_source_snapshot` | B6 |
| `tools/tool_definition_routes` | create, edit | database-only | `create_tool_definition`, `edit_tool_definition` | B4 |
| `training/training_estimate_routes` | estimate | database-only | `estimate_training`: stored inputs are database reads, the estimate is pure; gateway and OpenBao modules are imported for types only | B3 |
| `training/training_experiment_routes` | create_experiment | database-only | `create_training_experiment`; production uses the recorded (database) auto inputs | B3 |

How the table was built: `main.py` passes every router only `session_factory`, `principal_resolver` and `role_lookup`, so every other injected factory is its module default. Each handler's call tree was then followed into its stores. Modules whose import graph reaches no OpenBao, outbound guard, socket, HTTP, S3, Temporal, MLflow, Argilla or gateway code were cleared from the graph alone.

**Finding: `review_queue_routes.respond` reaches network peers on the loop.** `tests/security/async_handler_check.py` lists it as `awaits_then_blocks` like the others, but its `NET_CALLS` names don't see these calls, which sit behind `scope_endpoint`, `_converge_reviewer` and `submit_review_response`. So the earlier note that the remaining `awaits_then_blocks` were "all database-only" was wrong for this one handler. It leaves batch B4 for its own LOOP-2N-1 slice, which gets a bounded gate like 1B3's and a plan to the control plane first.


**Locked reads and check-then-insert.** On the loop, one process ran these handlers one at a time. In the threadpool they run at once, and five races became live. Each was shown RED on a real server before its fix (`tests/integration/test_ftf_loop2b1_off_loop.py`):
- **Budget revise** read the policy, checked `expected_row_version` in Python, then wrote. Six PATCHes with one version all answered 200: a lost update. Revise could also let `reserved_amount` pass `total_amount` against a concurrent reserve.
  - Fix: `revise_budget_policy` reads the policy row FOR UPDATE (`_fetch_policy_or_raise(..., for_update=True)`).
  - Now: one 200 and five 409s. A reserve or release waits for the revise to commit, and the reverse holds too.
- **Project PATCH** had the same read-check-write on `row_version`.
  - Fix: `update_project` reads the project row FOR UPDATE.
  - Now: one 200 and five 409s.
- **Budget create**, two at once for one project: both saw no policy. The unique constraint `uq_budget_policies_project_id` let one in, and the other answered 500.
  - Fix: an IntegrityError on that constraint, raised at the flush, maps to the existing `BudgetPolicyStateError` (409, the same refusal as a create after the fact).
  - Now: one 201 and five 409s, one row.
- **Budget reserve's scope check** read `scopes_json` unlocked, and its conditional `UPDATE` re-checks only the amount. While a revise that drops the scope was in flight, a reserve passed the check against the old row and reserved against a scope the policy no longer authorized (200, found by the pre-review).
  - Fix: `reserve_budget_allocation` reads the policy row FOR UPDATE. Reserves already serialize on that row through their `UPDATE`, and reserve takes no other row lock, so there is no new lock cycle.
  - Now: once the revise commits, the reserve answers 400 and nothing is reserved (C6).
- **Project `ui_state`'s archived refusal** read `status` unlocked. While an archive (still on the loop) was in flight, a save passed the check, then wrote onto the archived row (200, found by the pre-review).
  - Fix: `save_ui_state` reads the project row FOR UPDATE.
  - Now: 409, and the stored ui_state is unchanged (C7).
- **Already safe, now proven:**
  - Budget reserve and release are single conditional `UPDATE`s on the amount, so PostgreSQL re-checks it on the locked row. 25 reserves of 1 against 10 give ten 200s, fifteen 409s and 10 reserved; releases are symmetric. Release checks nothing else on the policy, so it keeps a plain read.
  - Project create maps the workspace-unique name to `project_name_conflict`: one 201 and five 409s, one row.
- **No race:** cost profile create inserts an immutable row with no uniqueness. Two `ui_state` saves are last-write-wins by design, with no version contract.
- **Lock order:** budget create takes the new policy row, then the projects row. Revise, reserve and release take only the policy row; project update, `ui_state` and archive take only the projects row. There is no cycle.
- **Bounded, not fixed here:** archive still runs on the loop (`no_await_db`). It can now wait on an off-loop update's or `ui_state`'s row lock, which stalls the loop for at most `lock_timeout` (5 s, then 503). It goes when archive moves in its batch.

**Shared mutable state sweep.** It covered the three route modules, their CRUD and schema modules, and the audit writer:
- no module-level or router-level mutable object;
- no `app.state`, `functools` cache, `ContextVar`, `threading.local`, `asyncio` or `request.state`;
- `_actor_from` only discards the request.

Everything else is per request: the session (`tenant_scoped_session_for`, a fresh session from a thread-safe `sessionmaker`), the payload, and the `TenantContext`.

**Saturation.** 20 reserves were held behind a row lock, more than the API engine's 15 connections (pool_size 5 + max_overflow 10):
- Held 3 s: a request needing no database was answered within 1 s throughout, and all 20 answered 200 with 20 reserved.
- Held 8 s, past `lock_timeout`: every answer was 200 or 503 `database_busy` with Retry-After 5, never a 500 or a hang, and the amount reserved equals the number of 200s.

**Proofs.**
- `tests/tasks/test_ftf_loop2b1.py`, source level: each handler is `truly_async`, awaits one `run_in_threadpool` of its `_<name>_off_loop`, and that function makes the store call.
- `tests/integration/test_ftf_loop2b1_off_loop.py`, real uvicorn and PostgreSQL 16 as `sovra_app`:
  - H: a held lock per handler, while another organization is answered within 2 s;
  - C1-C7: the races;
  - S1-S2: saturation.

## FTF-LOOP2N-1: review `respond`, a network peer, on its own bounded threads

**Change.**
- Review `respond` reads and type-checks the body on the loop, then makes one call, `await run_argilla_off_loop(_respond_off_loop, ...)`. That plain `def` holds the old tail unchanged.
- `app/reviews/argilla_threads.py` (the same shape as FTF-LOOP1B3's GitHub threads):
  - 8 threads of its own (`ARGILLA_THREAD_LIMIT`), never the shared default limiter's 40 tokens;
  - a request past the bound waits on the loop, holding no thread, for at most `ARGILLA_CAPACITY_WAIT_S` (30 s), then answers a typed 503 `argilla_capacity_exhausted`.
- Why its own bound: one `respond` can hold a worker for a DNS lookup, a 5 s OpenBao read and several 30 s Argilla calls. On the shared limiter, 40 of them would leave no worker for any other off-loop handler.

**The handler check now files a network peer as one.**
- `tests/security/async_handler_check.py` has a fifth class, `awaits_then_net`: an `async def` that awaits, then makes an unawaited `NET_CALLS` call, directly or through a router-closure function it calls.
- `awaits_then_blocks` now means database only. A handler listed `awaits_then_blocks` whose body reaches the network is a reported problem, so the batch-0 miss (a network peer filed with the database-only rows) now reddens.
- `NET_CALLS` also names the helpers that hide a peer behind their own name: `submit_review_response`, `resolve_scope_endpoint`, `resolve_org_endpoint`, `ensure_reviewer_identity`, `resolve_secret_ref`, `store_secret_ref`, `resolve_and_validate`, `getaddrinfo`. Adding them flipped no listed row.
- Counts:
  - 151 routes, 131 `async def` handlers;
  - 33 `awaits_then_blocks` (all database-only), 0 `awaits_then_net`, 70 `no_await_db`, 0 `no_await_net`, 28 `truly_async`.

**Shared mutable state sweep.** `respond` and what it calls:
- the gate's two limiters are process-wide by design;
- the router's factories are called per request (`openbao_factory`, the Argilla policy);
- the Argilla and OpenBao clients and the session are per request;
- the session principal resolver's revocation set is already behind a lock (FTF-0101);
- no module-level mutable object, `app.state`, `functools` cache, `ContextVar`, `threading.local` or `request.state` is reachable.
- beyond Python state: on the loop, one process ran `respond` one at a time. On threads, two responds now run at once, and the stores' own race handling covers them:
  - two responds on the same item queue on `submit_review_response`'s FOR UPDATE, which is held across its Argilla write. The second answers 503 `database_busy` after `lock_timeout` if the first is still writing: typed, never a 500;
  - two first responds by a reviewer not yet provisioned both enter `ensure_reviewer_identity`. The loser's Argilla create conflicts and it polls the database for 1 s (20 × 0.05 s), while the winner writes the key to OpenBao (5 s client timeout) before its INSERT. A slow OpenBao write can make the loser answer 403 `reviewer_not_authorized` to an entitled reviewer: follow-up F3.

**Proofs.**
- `tests/tasks/test_ftf_loop2n1.py`:
  - S: the move and the counts;
  - N: the class split, with a self-test on demo handlers and the reported problem;
  - K: the gate (a ninth past eight answers 503 at the wait, the shared limiter untouched, slots released, including on error);
  - R: the respond contract through TestClient, every typed outcome on a gate thread.
- `tests/integration/test_ftf_loop2n1_off_loop.py`, real uvicorn and PostgreSQL 16:
  - H: OpenBao held, while another organization is answered in about 0.02 s, then the typed 503;
  - K: eight held fill the threads, and the ninth answers 503 `argilla_capacity_exhausted` at the (test-shortened) wait, while a shared-limiter project create still answers 201.

**Follow-ups.**
- FTF-LOOP2N-1-F1: route every Argilla-reaching review handler through the same gate, so one stuck Argilla cannot drain the shared limiter. That covers `create_queue` and `create_export` (FTF-LOOP1B2, shared limiter) and the plain-`def` review handlers (sync_reviewers, reconcile, revoke, and the three from LOOP1A).
- FTF-LOOP2N-1-F3 (found by the pre-review): `ensure_reviewer_identity`'s conflict poll (1 s) is shorter than the winner's OpenBao write (5 s timeout), so a concurrent first respond can be refused 403. Fix: make the poll window cover the write, or answer an exhausted poll with a transient 503. Separately, and not caused by the move: a failed OpenBao write after Argilla's `create_user` leaves an orphan Argilla user, and that reviewer's later responds answer 403.
- FTF-LOOP2N-1-F2: `respond` keeps its database session, and one PostgreSQL connection idle in a transaction (measured in H), open across the scope's DNS lookup and OpenBao read inside `scope_endpoint`. Moving those calls after the session closes changes the read order, so it is a separate decision.

## FTF-LOOP2N-1-F1: every Argilla-reaching review handler on the one Argilla gate

**Change.**
- `create_queue` and `create_export` (off the loop on the shared default limiter since FTF-LOOP1B2) now make their one off-loop call through `run_argilla_off_loop`.
- `list_items`, `reconcile` and `sync_reviewers` (plain `def` since FTF-LOOP1A, so on FastAPI's shared threadpool) are now `async def`. Each parses its query on the loop, then makes one `await run_argilla_off_loop(_<name>_off_loop, ...)` call holding the old body unchanged.
- With `respond` (FTF-LOOP2N-1), all six review handlers that reach Argilla, OpenBao or DNS share the gate's 8 threads and 30 s wait, so one stuck Argilla can never drain the shared limiter. No review route awaits `run_in_threadpool` any more.
- Counts:
  - 151 routes, 134 `async def` handlers: 33 `awaits_then_blocks`, 0 `awaits_then_net`, 70 `no_await_db`, 0 `no_await_net`, 31 `truly_async`;
  - `DEF_HANDLERS` pins 7 network-reaching plain `def` handlers (was 10).

**F3: a concurrent first respond is retryable, never refused.**
- An exhausted conflict poll in `ensure_reviewer_identity` now raises `ReviewerIdentityPendingError`, an `ArgillaIdentityError`, so other callers are unchanged.
- `respond` and `sync_reviewers` answer it as 503 `reviewer_identity_pending` with `Retry-After: 5`, the winner's OpenBao write timeout. Every other identity-store error is still 403 `reviewer_not_authorized`.
- The code, and `argilla_capacity_exhausted` (the gate's 503, unlisted until now), are in the routes' `ERROR_STATUS`, in `x-review-queue-error-status` and `x-review-export-error-status` (05-interface.yaml), and in the review screen's copy (en and ar).

**Proofs.**
- `tests/tasks/test_ftf_loop2n1_f1.py`:
  - S: the six gated handlers, and no `run_in_threadpool` in the review route modules;
  - P: the exhausted poll raises the pending error and never writes OpenBao;
  - R: the 503 mapping for `respond` and `sync_reviewers`, while every other identity error stays 403.
- `tests/integration/test_ftf_loop2n1_f1_off_loop.py`:
  - H: each moved handler with OpenBao held, while another organization is answered in about 0.01 s;
  - K: four held responds and four held queue creates fill the one gate, and an item read answers 503 `argilla_capacity_exhausted` at the wait while a shared-limiter project create answers 201;
  - R: two first responds race against a local Argilla and OpenBao (the winner's key write held 3 s). The loser answers 503 `reviewer_identity_pending` with Retry-After 5 after its 1 s poll, the winner is not refused, and one identity row is written.

**Trade-off, recorded.** The gate's 8 slots are process-wide, across organizations. `create_export` holds a slot through its storage work, and `sync_reviewers` holds one for every member's Argilla calls (30 s client timeout each). So eight concurrent exports or syncs, from one tenant, make every tenant's `list_items` and `respond` answer 503 `argilla_capacity_exhausted` after 30 s. That is visible and bounded (Law 17) and was approved as designed. Follow-up FTF-LOOP2N-1-F5: a sub-limit for the bulk admin handlers, or per-organization fairness, and a `Retry-After` on the gate's 503.

**Follow-ups.**
- FTF-LOOP2N-1-F2: still open (`respond`'s session held across the scope's DNS lookup and OpenBao read).
- FTF-LOOP2N-1-F4: if the winner's OpenBao write fails after Argilla's `create_user`, the Argilla user is left without an identity row. That reviewer's later responds meet a create conflict and an empty poll, and now answer 503 `reviewer_identity_pending` again and again rather than 403. This predates the move; the user needs cleaning up, or adopting.

## FTF-LOOP2N-1-F4: adopt the Argilla user a failed key write left behind

**Change.**
- `ArgillaClient.find_user(username)` lists `/users` and returns the user whose username matches exactly, read back by id; a readback with another id or username is rejected. A listing over the page bound (`MAX_PAGE_ITEMS`) or not a list is rejected, never searched partially.
- `ensure_reviewer_identity` now creates or adopts. On a create conflict it polls for the winner's identity row as before (20 × 0.05 s). If none appears, it looks the user up:
  - found with role `annotator` (what the Factory creates): adopt it, write its key to `argilla-reviewers/{org}/{user id}` and insert the identity row (an insert conflict returns the winner's row);
  - found with any other role: raise `ReviewerIdentityOrphanedError`, never adopt, nothing written;
  - found as an `annotator` that already belongs to a workspace (read with `GET /me/workspaces` under the user's own key): the Factory creates its users with no workspace and adds memberships only after the identity row exists, so this is someone else's user. If a winner's row has appeared meanwhile it is returned; otherwise `ReviewerIdentityOrphanedError`, nothing written;
  - not found: create once more; a second miss raises `ReviewerIdentityOrphanedError`.
- `ReviewerIdentityPendingError` and the 503 `reviewer_identity_pending` (with its `Retry-After`) are removed. `respond` and `sync_reviewers` answer the orphaned error as 409 `reviewer_identity_orphaned`, with no `Retry-After`, because retrying will not help. It is in `ERROR_STATUS`, `x-review-queue-error-status` (05-interface.yaml) and the review screen's copy (en and ar).
- This closes F3's remaining half and F1's F4 follow-up: a reviewer whose first key write failed is no longer stuck answering 403 or 503 forever.

**Proofs.**
- `tests/tasks/test_ftf_loop2n1_f4.py`: C (find_user exact match, near names, page bound over and at the limit, malformed list), A (bind, conflict with a row, adopt, wrong role, recreate, two misses, adoption insert conflict, pending class gone), R (409 mapping with no Retry-After, contract code).
- `tests/integration/test_ftf_loop2n1_f4_off_loop.py`, against a local Argilla and OpenBao:
  - O: the first respond's key write fails (503 `argilla_credential_unavailable`), Argilla keeps the user; the next respond adopts and binds it (one row, one key write to its path), and a third reuses the row;
  - R: two first responds race with the key write held 3 s; both bind, one identity row;
  - G: a user that conflicts but is never listed answers 409 `reviewer_identity_orphaned` after two creates, no row;
  - W: a user with role `admin` under the reviewer's username answers 409 `reviewer_identity_orphaned`, no row, no key write;
  - M: an `annotator` under the reviewer's username that already belongs to a foreign workspace answers 409 `reviewer_identity_orphaned`, no row, no key write.
- F1's pending checks (task proof P and R's pending half, integration part R) are removed under Law 15; R's race is now F4's live part R.

## FTF-LOOP2N-1-F2: the Argilla binding resolved after the session closes, re-read before writing

**Change.**
- `review_export_routes` splits the binding resolution:
  - `read_scope_binding` / `read_org_binding`: the binding row, read in the handler's session (database only), as a frozen `ArgillaBinding` snapshot;
  - `endpoint_of` / `owner_api_of`: the URL shape, real DNS and the OpenBao key, called with no session open;
  - `require_binding_unchanged`: re-reads the row under a share lock (`FOR SHARE OF b`, or `FOR SHARE` for the organization's binding), so an edit in flight is waited for, not missed. Any difference (binding id, mode, endpoint, key reference, a vanished row) answers 409 `argilla_binding_changed`.
  - `resolve_scope_endpoint`, `resolve_org_endpoint` and `resolve_owner_api` keep their behaviour by composing the two halves.
- All six Argilla-reaching review handlers read the snapshot inside their session and resolve it after the session closes:
  - create_queue, respond, reconcile, sync_reviewers and create_export write, so they re-check the binding (`resolve_for_write`) in a short session before their first write;
  - list_items only reads, so it does not re-check (control-plane ruling). A key or endpoint that changes mid-read fails closed through the existing codes.
- Before: each held handler kept one pooled connection idle in a transaction across DNS and the OpenBao read (measured in FTF-LOOP2N-1 H). Now it keeps none.
- The response write is guarded where it is written (control-plane change before ready): `submit_review_response(before_write=...)` runs `require_binding_unchanged` inside its own write transaction, on the session that holds the item `FOR UPDATE`, immediately before the Argilla write. The binding row stays share-locked until the response commits, so no edit can land between that check and the write. `_converge_reviewer` has no transaction spanning its Argilla calls (`ensure_reviewer_identity` creates the user before any transaction; `sync_workspace_membership` closes its check before `add_workspace_user`), so it keeps the separate `resolve_for_write` re-check. create_queue, reconcile, sync_reviewers and create_export do the same. Holding a transaction across those Argilla calls would bring back the idle-in-transaction connection this slice removes.
- Cost of the in-transaction guard: the binding row stays share-locked for the whole Argilla response write, up to the 30 s client timeout. A concurrent edit or health validation of the same organization's Argilla binding waits that long, and under the API's 5 s `lock_timeout` it answers a typed 503 `database_busy` (Law 17).
- The new code is in both routers' `ERROR_STATUS`, `x-review-queue-error-status` and `x-review-export-error-status` (05-interface.yaml, with 409 descriptions on every writing route) and the review screen's copy (en and ar). The copy says retrying uses the new settings.

**Proofs.**
- `tests/tasks/test_ftf_loop2n1_f2.py`:
  - S: from the syntax trees, each handler reads its binding inside a session block and resolves nothing there; each writer re-checks, and the reader does not.
  - B: snapshot, resolve and re-check units, including each changed field and the lock clauses.
  - R: at run time, read at session depth 1, resolve at depth 0, re-check at depth 1. respond, reconcile, sync_reviewers and create_queue answer 409 before any write; list_items never re-checks. A deterministic interleaving (the binding edited after respond's own re-check) is refused by the guard inside the write;
  - W: on the real store (SQLite, the fake Argilla), the guard runs on the write transaction's own session, after the item lock and before the Argilla write. A refusing guard leaves Argilla, the rows and the audit untouched.
- `tests/integration/test_ftf_loop2n1_f2_off_loop.py` (real uvicorn, PostgreSQL 16 as sovra_app, a local OpenBao whose answer is held and a local Argilla that records requests):
  - I: eight responds held at the OpenBao read leave 0 sovra_app connections idle in a transaction, and fifteen concurrent reads by another organization all answer 200 within 2 s;
  - C: a binding edited during a held respond answers 409 `argilla_binding_changed`, with no Argilla request and no response row;
  - E: the same for an export, with no export row.
- `tests/integration/test_argilla_real_server.py` (control-plane A2), against the real argilla-server: a duplicate username is a conflict; `GET /users` lists the user under its exact name and reads it back by id; `/me/workspaces` under the user's own key lists none, then exactly the workspace it was added to.

**Follow-ups.**
- FTF-LOOP2N-1-F7 (control-plane ruling): a tighter converge guard, a conditional binding re-check folded into `sync_workspace_membership`'s final UPSERT that undoes the add the way the revoke race does.
- create_queue and create_export still read the approved mapping from object storage inside their session (`resolve_approved_mapping`). That is a storage peer, not Argilla, and outside this slice.

## FTF-LOOP2N-1-F5: the Argilla gate's slots shared fairly; its 503 says when to retry

**Change.** `run_argilla_off_loop(function, *args, org=..., bulk=...)` (apps/api/app/reviews/argilla_threads.py):
- One organization holds at most `ARGILLA_ORG_LIMIT` (4) of the 8 slots.
- The bulk admin handlers hold at most `ARGILLA_BULK_LIMIT` (3): create_queue, create_export, reconcile and sync_reviewers, each of which makes an Argilla call per item or per member. So list_items and respond always have at least 5.
- One organization's bulk calls hold at most `ARGILLA_ORG_BULK_LIMIT` (2), so another organization always has a bulk slot.
- The limiters are taken in one fixed order: the organization's bulk limiter, the bulk limiter, the organization's limiter, the gate. All are taken under the single `ARGILLA_CAPACITY_WAIT_S` deadline and released on every path (an `AsyncExitStack`). A per-organization limiter exists only while a request of that organization holds or waits on it.
- Every `argilla_capacity_exhausted` 503 carries `Retry-After: 5` (`ARGILLA_RETRY_AFTER_S`). The contract states this on every gated route's 503. The copy's next step already says to wait a few seconds.
- This closes F1's recorded trade-off: eight exports or syncs from one tenant can no longer make every tenant's list_items and respond answer 503.

**Proofs.**
- `tests/tasks/test_ftf_loop2n1_f5.py`:
  - O: the organization cap.
  - B: the bulk and organization-bulk caps, and the fixed order (a bulk call waiting on a full gate already holds its bulk tokens).
  - L: no token leaks after errors or refusals, nor beside a long call that keeps an organization's limiters alive.
  - H: the header.
  - S: each handler's `org=` and `bulk=` arguments.
- `tests/integration/test_ftf_loop2n1_f5_off_loop.py` (real uvicorn, PostgreSQL 16 as sovra_app, OpenBao held):
  - B: organization A's 2 held bulk calls refuse its 3rd, with `Retry-After: 5`, while organization B's bulk call is served;
  - O: organization A's 4 held responds refuse its 5th while organization B is served.
- Law 15: the K cases of FTF-LOOP2N-1 (task and live) and FTF-LOOP2N-1-F1 (live) now fill the 8 slots from two organizations, 4 each, since one organization holds at most 4. F1 live K also asserts the `Retry-After`.
