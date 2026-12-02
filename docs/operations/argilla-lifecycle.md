# Argilla lifecycle: support, pinned version, vulnerabilities, export / restore / index rebuild

FTF-R006-P5b, Section 78.4 ("Before release record a support owner, pinned version,
vulnerability/remediation policy and tested canonical export/restore") and Section 80.4. The
machine-checked record is the `argilla` entry of `spec/component-maintenance.yaml`; this page is
its runbook. The three `sh` blocks below are executed literally, in this order of need, by the
real-stack proof `tests/integration/test_argilla_review_export_routes.py` (Y11) against the pinned
compose stack. Changing a block changes what that proof runs.

## Support owner

The **Factory platform operator** role operates the internal Argilla deployment: patching,
backup, restore and search-index rebuild, using this page. Escalation for a defect in the Factory
adapter (`packages/integrations/argilla/`, `apps/api/app/reviews/`) goes to the Factory
implementation owner (relay / control plane per QUEUE.md). Argilla upstream support is
community-only (`support_model: community_oss_self_hosted`); no vendor support contract is assumed.

## Pinned version

Every image is pinned by digest in `infra/docker/argilla/docker-compose.yml`; the record repeats
the digests and `tests/tasks/test_ftf_r006_p5b.py` fails if the two disagree.

| Service | Image | Version | Licence |
|---|---|---|---|
| argilla-server, argilla-worker | `argilla/argilla-server@sha256:f1adc9cad9db5b01aa4e0cf413dca68e8b611565d51aead267fd165b4d01f3d0` | v2.8.0 | Apache-2.0 |
| argilla-postgres | `postgres@sha256:075f7ba66bc9b3ce7d6b8b635208ff61cd7cf1a67d71ec530eec5d7ae0cbe571` | 16-alpine | PostgreSQL |
| opensearch | `opensearchproject/opensearch@sha256:72fe2fc84be8295906b8efca020b46c58ed45c8da60cd9b8b49e1991e38e89a4` | 2.19.1 | Apache-2.0 |
| redis | `redis@sha256:9907ac0c435717b4d95697cb4d0ce77d100b1d21269a01a0ce66f27335184c38` | 7.2.13-alpine | BSD-3-Clause |

OpenSearch (not Elasticsearch) and Redis 7.2.x (not 7.4+) are the owner's licence ruling of
2026-10-14 (compose header). The customer-facing supported-version profile of Section 64.3 is still
`NOT_YET_RESOLVED` (spec/release-scope.yaml); this pin is the Factory's own deployment.

## Maintenance-mode risk

Upstream states that new features are no longer planned while bug fixes and patches continue
(Section 78.4 [S22]). The Factory therefore depends on Argilla only through its adapter and keeps
everything it must keep outside Argilla: the canonical dataset versions, the export provenance
(`review_export_approvals`) and the queue snapshot live in the Factory database and object store,
and an export never needs Argilla to be read back (below). If Argilla cannot meet an isolation or
maintenance gate, the review export is blocked and an explicit architecture decision is requested;
the product is never swapped silently.

## Vulnerability / remediation policy

- Sources: GitHub Security Advisories for `argilla-io/argilla`, `opensearch-project/OpenSearch`,
  `redis/redis` and `postgres/postgres`, and their release notes. Python lockfile dependencies of
  the adapter are scanned by C-SCAN-02 (FTF-1506) with its dated exception policy. Container-image
  scanning is C-SCAN-03 (FTF-1507, not built): no image is claimed vulnerability-free.
- An advisory that affects a pinned image is remediated by a reviewed PR that changes the digest in
  the compose file and in the record together and re-runs the real-stack suites
  (`argilla-review-export-integration`). A deferral is a dated exception under the C-SCAN-02
  policy, never silence.
- With no upstream fix (maintenance mode), a compensating control is recorded (Argilla is reachable
  only on the internal network through the Factory's outbound guard); if none is adequate, review
  export is blocked and the architecture decision above is requested.

## Canonical export (independent of Argilla)

Every approved export is already a canonical, immutable Factory dataset version: JSONL written
through the certified upload path, re-importable by the FTF-0502 importer with
`EXPORT_MAPPING_DOCUMENT` to the queued normalized hashes, with one provenance row per approving
response. Recovering reviewed data never requires Argilla to be up.

## Backup of the Argilla database

The dump holds Argilla users and their API keys: store it as a secret-class artifact (encrypted,
access-controlled), never in the repository.

<!-- runbook:argilla-backup -->
```sh
set -eu
F="${ARGILLA_COMPOSE:-infra/docker/argilla/docker-compose.yml}"
docker compose -f "$F" exec -T argilla-postgres pg_dump -U argilla -d argilla -Fc > "$ARGILLA_BACKUP_FILE"
test -s "$ARGILLA_BACKUP_FILE"
```

## Restore of the Argilla database

Stops the server and worker, replaces the database with the dump, starts them and rebuilds the
search index from the restored database (the index is derived state).

<!-- runbook:argilla-restore -->
```sh
set -eu
F="${ARGILLA_COMPOSE:-infra/docker/argilla/docker-compose.yml}"
docker compose -f "$F" stop argilla-worker argilla-server
docker compose -f "$F" exec -T argilla-postgres dropdb -U argilla --if-exists --force argilla
docker compose -f "$F" exec -T argilla-postgres createdb -U argilla -O argilla argilla
docker compose -f "$F" exec -T argilla-postgres pg_restore -U argilla -d argilla --no-owner --exit-on-error < "$ARGILLA_BACKUP_FILE"
docker compose -f "$F" up -d --wait --wait-timeout 300 argilla-server argilla-worker
docker compose -f "$F" exec -T argilla-server python -m argilla_server search-engine reindex
```

After a restore run the queue reconcile (`POST .../reviews/{queue_id}/reconcile`): it must report
no drift; any finding is investigated before an export.

## Search-index rebuild

Rebuilds every dataset's OpenSearch index from the Argilla database only. The database never holds
sealed final-suite content (sealed purposes are refused at queue creation), so a rebuild cannot put
sealed data into a normal index.

<!-- runbook:argilla-reindex -->
```sh
set -eu
F="${ARGILLA_COMPOSE:-infra/docker/argilla/docker-compose.yml}"
docker compose -f "$F" exec -T argilla-server python -m argilla_server search-engine reindex
```
