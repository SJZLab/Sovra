# FTF-R008 -- the self-hosted MLflow tracking/registry server (REFERENCE_REPOSITORIES.md: "Self-hosted
# tracking/registry service"), built in-repo per the Control-plane ruling (GAP A, 2026-12-02): the
# already pinned Python base, mlflow==3.18.0 (the version CI pins; 3.1.1 served other experiments' artifacts to a
# non-admin user, FTF-R008-P1-F1) and its whole dependency closure
# installed from a hash-locked requirements file, nothing resolved at build time.
FROM python@sha256:d1053354624536b044162aaab1e418bd000ea35184fb1ae098ab3166b1072e72
COPY requirements.txt /opt/mlflow/requirements.txt
# `build_ca` is an optional build secret for a builder behind a TLS-intercepting proxy; it is
# never written to the image. Hashes still pin every byte installed.
RUN --mount=type=secret,id=build_ca,required=false \
    if [ -s /run/secrets/build_ca ]; then export PIP_CERT=/run/secrets/build_ca; fi \
    && pip install --no-cache-dir --no-deps --require-hashes -r /opt/mlflow/requirements.txt \
    && pip check
COPY entrypoint.sh bucket.py /opt/mlflow/
# FTF-R008-P1-F2: the deployment's default-deny gate in front of every MLflow route, registered as
# the `sovra-gate` MLflow app through its own entry-point metadata (no package installed).
COPY gate /opt/mlflow/gate
# Unprivileged: no root, no writable image layer needed (state lives in Postgres and object storage).
USER 65534:65534
ENV HOME=/tmp MLFLOW_DISABLE_TELEMETRY=true DO_NOT_TRACK=true PYTHONPATH=/opt/mlflow/gate
ENTRYPOINT ["/bin/sh", "/opt/mlflow/entrypoint.sh"]
