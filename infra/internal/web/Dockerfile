# FTF-R008-P1b -- the Factory web UI (Next.js), the browser's front door. Built from the repository
# root (compose: context ../.., this file): the pinned Node 22 base (CI's version), pnpm at the
# version package.json pins, `pnpm install --frozen-lockfile` from the committed pnpm-lock.yaml,
# then `next build`. The API's public URL is a build argument because Next inlines NEXT_PUBLIC_*
# values into the client bundle; it is a URL, never a credential.
FROM node@sha256:25b3eb23a00590b7499f2a2ce939322727fcce1b15fdd69754fcd09536a3ae2c
ENV NEXT_TELEMETRY_DISABLED=1 COREPACK_ENABLE_DOWNLOAD_PROMPT=0 CI=true
WORKDIR /srv/sovra
COPY package.json pnpm-lock.yaml pnpm-workspace.yaml tsconfig.base.json ./
COPY apps/web apps/web
COPY packages/shared packages/shared
# `build_ca` is an optional build secret for a builder behind a TLS-intercepting proxy; it is never
# written to the image. The lockfile's integrity hashes still pin every package installed.
RUN --mount=type=secret,id=build_ca,required=false \
    if [ -s /run/secrets/build_ca ]; then export NODE_EXTRA_CA_CERTS=/run/secrets/build_ca; fi \
    && corepack enable \
    && pnpm install --frozen-lockfile --filter @sovra/web... --prod=false
ARG NEXT_PUBLIC_API_BASE_URL
# FTF-H027-P3c-1b: the one origin dataset parts are uploaded to (the object store the API signs
# part URLs for), for the Content-Security-Policy's connect-src. Empty: not in the policy.
ARG NEXT_PUBLIC_UPLOAD_ORIGIN=""
RUN test -n "$NEXT_PUBLIC_API_BASE_URL" \
    && cd apps/web && NEXT_PUBLIC_API_BASE_URL="$NEXT_PUBLIC_API_BASE_URL" \
       NEXT_PUBLIC_UPLOAD_ORIGIN="$NEXT_PUBLIC_UPLOAD_ORIGIN" pnpm exec next build
# Unprivileged: the node user, no writable image layer needed (the UI keeps no state).
USER 1000:1000
ENV HOME=/tmp NODE_ENV=production
WORKDIR /srv/sovra/apps/web
ENTRYPOINT ["/srv/sovra/apps/web/node_modules/.bin/next", "start", "--hostname", "0.0.0.0", "--port", "3000"]
