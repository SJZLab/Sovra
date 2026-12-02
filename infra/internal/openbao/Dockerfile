# FTF-R008 -- OpenBao, the owner-selected secret backend, built per the Control-plane ruling (GAP C,
# 2026-12-02): the SAME source build CI already uses (openbao commit e98dc184), now in an
# image with a recorded digest. No second source of trust. Server mode only: the image has no dev
# mode entry point, and tests/integration/test_internal_placement.py refuses `-dev` anywhere in the
# compose file.
# Toolchain: the commit's go.mod says `go 1.27.0`. CI installs Go 1.23 and Go's automatic toolchain
# switch then builds with go1.27.0; here that exact toolchain is the pinned base, and
# GOTOOLCHAIN=local forbids any download.
FROM golang@sha256:ded31c68586d2e49e760acc2e65a884b23d032e9bbbed0ae0c55abd3fcaf4452 AS build
ENV GOTOOLCHAIN=local
ARG OPENBAO_COMMIT=e98dc184344fe84ee4e69965ac3f4217d5b6a45d
# `build_ca` is an optional build secret for a builder behind a TLS-intercepting proxy; it is
# never written to the image. The commit pins the source; go.sum pins every module.
RUN --mount=type=secret,id=build_ca,required=false \
    if [ -s /run/secrets/build_ca ]; then export SSL_CERT_FILE=/run/secrets/build_ca GIT_SSL_CAINFO=/run/secrets/build_ca; fi \
    && git clone --filter=blob:none https://github.com/openbao/openbao.git /src \
    && cd /src && git checkout "$OPENBAO_COMMIT" \
    && test "$(git rev-parse HEAD)" = "$OPENBAO_COMMIT" \
    && go build -o /out/bao . \
    && /out/bao version

FROM python@sha256:d1053354624536b044162aaab1e418bd000ea35184fb1ae098ab3166b1072e72
COPY --from=build /out/bao /usr/local/bin/bao
COPY config.hcl /etc/openbao/config.hcl
RUN mkdir -p /openbao/data && chown 65534:65534 /openbao/data
USER 65534:65534
ENTRYPOINT ["/usr/local/bin/bao", "server", "-config=/etc/openbao/config.hcl"]
