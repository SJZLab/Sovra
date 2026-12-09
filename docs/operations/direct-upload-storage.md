# Direct upload storage (FTF-0501)

The dataset upload routes (`build_direct_upload_router`, mounted in `apps/api/app/main.py`)
talk to a private S3-compatible bucket. They are inert (503 `storage_not_configured`) until
this environment is set on the API service:

| Variable | Meaning |
| --- | --- |
| `SOVRA_UPLOAD_S3_ENDPOINT` | `http(s)://host[:port]` of the S3 API |
| `SOVRA_UPLOAD_S3_BUCKET` | the private upload bucket |
| `SOVRA_UPLOAD_S3_ACCESS_KEY` / `SOVRA_UPLOAD_S3_SECRET_KEY` | credentials able to create, list, abort and read multipart uploads in that bucket |
| `SOVRA_UPLOAD_S3_REGION` | optional, default `us-east-1` |

The bucket must allow browser `PUT` of presigned parts (CORS) and must be private.

## In the shipped placements (FTF-R008-P2c-U)

Both placements set these settings from one declaration of the upload store, separate from the
Factory's own store (publishing that one to browsers is refused):

- **Compact** (`infra/internal/compose.yaml`): the SeaweedFS instance `seaweedfs-upload`, the
  third front door, at `https://seaweedfs-upload:8333`, bucket `sovra-uploads`. The API's keys
  are its `upload-api` identity, read by `infra/internal/factory/api.sh` from secret files. See
  `infra/internal/README.md`, "The dataset upload store".
- **Chart** (`infra/internal/helm`): `provided.objectStore.upload` (`host`, `port`, `network`,
  `caSecret`), the organisation's S3 service; the API's keys are the Secret
  `secrets.objectStoreUpload` (`api_access_key`, `api_secret_key`).

In both, the endpoint is declared on the private boundary's `data` surface. Under an enforced
boundary an undeclared `SOVRA_UPLOAD_S3_ENDPOINT` stops the API at start
(`upload_endpoint_not_permitted_by_private_boundary`), and `presign_part_urls` refuses to sign a
URL for an undeclared host. A part URL lives at most 300 seconds (`PRESIGN_MAX_EXPIRES_SECONDS`)
and never past the session's expiry; it binds one object key, PUT, one part and its length.
The bucket's CORS rule (PUT from the web front door's origin only) is written and read back by
the `upload-bucket` job (`infra/internal/factory/upload_bucket.py`) on every start.

**Who reads uploaded bytes.** Every reader today is the API process, with the API's own identity
(`upload-api`, the single writer): finalize and its verification, ingestion
(`dataset_source_ingestion_service.py`), the mapping preview, the review queue and the review
export (which also writes its exported objects). The training mount (FTF-R003-P5a,
`workers/training/training_data_mount.py`) reads dataset versions through the same reader with
the storage it is given; no worker command wires it yet (FTF-R003-P5b/P5c). The upload store
declares `upload-reader` (read and list on `sovra-uploads` only; a write is refused, shown live)
for it. No reader takes dataset bytes from the Factory's own store (`SOVRA_STORAGE_*`): those
settings serve the training worker's artifact bucket and its storage probe.

## Abandoned uploads (Section 67.5, 24 h)

An upload that is never finalized keeps its parts in the bucket. No bucket lifecycle rule is
configured by this repository. `app.datasets.upload_sweeper` aborts every Factory-owned multipart
upload past its deadline. Run it at least hourly with the same `SOVRA_UPLOAD_S3_*` environment
**and** `SOVRA_DATABASE_URL` set to the restricted application role (`sovra_app`):

    python -m app.datasets.upload_sweeper

SeaweedFS 3.99 returns no `Initiated` time in its multipart listing, so the sweeper dates an
upload by its upload session's own `expires_at` (read under the tenant named by the key, so row-level
security applies). Without `SOVRA_DATABASE_URL` it can only use a listing's `Initiated`; an upload
with neither is never aborted and makes the run fail. The listing is paged with key/upload-id
markers under a per-run budget of 100 pages (100,000 uploads).

Exit code 0 = swept completely, 1 = storage or database failure, or at least one upload whose age
could not be determined (visible to the scheduler), 2 = not configured, 3 = the page budget ended
before the listing did (run it again).

Status: the sweeper is implemented and tested, but no scheduler is configured in any deployment
from this repository (FTF-H013). Until one is, abandoned uploads are not aborted (UNWIRED in
deployment). In the compact placement their size is bounded by the upload store's capacity
(32 volumes of 512 MiB, 16 GiB, shared with finished uploads); an operator can abort stale ones
with SeaweedFS's own `s3.clean.uploads` (`infra/internal/README.md`). In the chart the bound is
the organisation's store's own quota and lifecycle rule.
