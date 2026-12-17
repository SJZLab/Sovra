# FTF-R008-P1b -- the Factory image: the API (the front door's backend), the factory-migrate job and
# the training and evaluation workers run from this one image with different commands. Built from
# the repository root (compose: context ../.., this file), so the image holds exactly the Factory's
# Python sources and the dependency closure of the committed uv.lock: the pinned Python 3.12 base
# (CI's version), uv from a hash-locked requirement, then `uv sync --frozen --no-dev`, nothing
# resolved at build time. No optional extra is installed: the training worker's `axolotl` extra
# (torch, CUDA) belongs to a GPU host and is not part of this CPU image.
FROM python@sha256:593bd06efe90efa80dc4eee3948be7c0fde4134606dd40d8dd8dbcade98e669c
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy UV_COMPILE_BYTECODE=0
COPY infra/internal/factory/uv-requirements.txt /opt/sovra/uv-requirements.txt
# `build_ca` is an optional build secret for a builder behind a TLS-intercepting proxy; it is never
# written to the image. The hashes in uv.lock and uv-requirements.txt still pin every byte installed.
RUN --mount=type=secret,id=build_ca,required=false \
    if [ -s /run/secrets/build_ca ]; then export PIP_CERT=/run/secrets/build_ca; fi \
    && pip install --no-cache-dir --no-deps --require-hashes -r /opt/sovra/uv-requirements.txt
WORKDIR /srv/sovra
COPY pyproject.toml uv.lock ./
COPY apps/api apps/api
COPY workers workers
COPY packages packages
# The evaluation worker's reference agent and tool environment (imported by production code).
COPY evals evals
COPY infra/internal/factory/run.sh infra/internal/factory/migrate.py infra/internal/factory/buckets.py \
     infra/internal/factory/upload_bucket.py infra/internal/factory/api.sh infra/internal/factory/worker.sh \
     infra/internal/factory/sweeper.sh infra/internal/factory/sweeper_health.py \
     infra/internal/factory/upload_sweeper.sh infra/internal/factory/
RUN --mount=type=secret,id=build_ca,required=false \
    if [ -s /run/secrets/build_ca ]; then export SSL_CERT_FILE=/run/secrets/build_ca; fi \
    && uv sync --frozen --no-dev --all-packages --no-cache \
    && rm -f /usr/local/bin/uv /usr/local/bin/uvx
# The training worker's scratch directory (SOVRA_TRAINING_WORK_DIR in compose), owned by the worker
# user so a job can stage files there; nothing else in the image is writable (FTF-R008-P1-F1, A7).
RUN mkdir -p /var/lib/sovra/training-work && chown 10001:10001 /var/lib/sovra/training-work \
    && chmod 0700 /var/lib/sovra/training-work
# FTF-H027-P3c-2: the image records the commit it was built from (it carries no git metadata),
# so evidence collected in it is tied to its code version:
#   docker build --build-arg SOVRA_BUILD_COMMIT="$(git rev-parse HEAD)" ...
# A build-time claim, not a signature. Left unset, the record is not a commit id and the
# evidence collector refuses to write anything.
ARG SOVRA_BUILD_COMMIT=unrecorded
RUN printf '%s' "$SOVRA_BUILD_COMMIT" > /srv/sovra/BUILD_COMMIT
# Unprivileged: no root; state lives in Postgres and object storage.
USER 10001:10001
ENV HOME=/tmp PATH=/opt/venv/bin:$PATH PYTHONPATH=/srv/sovra:/srv/sovra/apps/api
# One entry point; the deployment picks the process with SOVRA_FACTORY_ROLE (run.sh).
ENTRYPOINT ["/bin/sh", "/srv/sovra/infra/internal/factory/run.sh"]
