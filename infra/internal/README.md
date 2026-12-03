# Internal compact placement (FTF-R008): operator runbook

`compose.yaml` runs the Factory and its components on one host (`INTERNAL_COMPACT`). What it
deploys, what the organization provides, and what is stated but not yet closed are in
`dependency-inventory.yaml`. `tests/integration/test_internal_placement.py` checks both files
statically and then live.

## Host requirements

- **Docker Engine 28.0 or later.** The `data`, `control`, `review` and `secrets` networks are
  internal *and* gateway-isolated (`com.docker.network.bridge.gateway_mode_ipv4: isolated`), so the
  host has no address on them and cannot reach a store directly. An older engine refuses or
  silently ignores the option (the `isolated` mode shipped in 28.0.0, moby/moby#49262). Check with
  `docker version --format '{{.Server.Version}}'` before the first start; the placement test's P09
  fails if the host can reach any container port.
- **Upgrading a running placement.** Compose refuses to reuse a network whose options changed
  ("network ... has incorrect option"). Run `docker compose -f infra/internal/compose.yaml down`
  (without `-v`, so volumes are kept) before the first `up` with the isolated networks.
- IPv6 is not enabled on any network, so there is no IPv6 gateway to isolate.
- Only the two front doors publish ports: the API on 8080 and the web UI on 3000, both bound to
  `SOVRA_FRONT_DOOR_ADDRESS` (default `127.0.0.1`).

## Building the images

The images install only hash-pinned packages, but a build still downloads them. Behind a proxy that
intercepts TLS, give the build your organization's CA bundle as a build secret; it is never written
into an image:

```sh
export SOVRA_BUILD_CA=/path/to/organization-ca-bundle.crt
docker build --secret id=build_ca,src="$SOVRA_BUILD_CA" -t sovra-internal-mlflow infra/internal/mlflow
```

The placement test reads `SOVRA_BUILD_CA` and passes the same secret to every image it builds.
Without a proxy, leave it unset.

## OpenBao initialisation

OpenBao starts sealed and uninitialised. Before initialisation, `/v1/sys/init` is reachable only from
the `secrets` network, whose one member is OpenBao itself, and the host has no address on that
network. Anyone with access to the host's Docker API can still attach a container to that network,
so Docker API access is the operator boundary here. Initialise it from inside its own container:

```sh
docker compose -f infra/internal/compose.yaml exec -e BAO_ADDR=http://127.0.0.1:8200 openbao bao operator init
```

Keep the unseal keys and the raft snapshots outside the deployment.
