# packages/litellm_client — the Factory's client for the organization's LiteLLM gateway

The organization's LiteLLM gateway is an existing component: the Factory neither deploys nor
pins it. Every call goes through `gateway_transport` (the private-boundary `gateway` surface)
and resolves keys from secret references (`secret_manager_integration`, OpenBao), never from
inline values.

## Registration capability (FTF-1201, FTF-1201-F1)

`detect_registration_capability` tells whether a connection's key may register models in the
gateway (a management identity) or is an inference key only. Only a key whose user has the
role `proxy_admin` is `management_capable`. Every other role is `inference_only`, including
LiteLLM's read-only `proxy_admin_viewer`.

How the role is read. A real LiteLLM (1.81) answers a self-lookup (`GET /user/info`) by an
admin user's key with `user_info: null`. The detection then reads the calling key's own user
(`GET /key/info` gives `info.user_id`, then `GET /user/info?user_id=<that id>`) and accepts
only that user's record. Before FTF-1201-F1 the detection stopped at the self-lookup, so it
answered `malformed_response` for every real management key.

**The management key must be a `proxy_admin` user's key** (create the user with
`POST /user/new {"user_role": "proxy_admin"}` and use the key it returns). **Never use the
gateway's master key:** it belongs to no user, and the detection answers `malformed_response`
for it, which never counts as capable.

Proven against a real LiteLLM proxy (the published image pinned by digest, as a CI test
service): `tests/integration/test_ftf_1201_f1_real_litellm.py`, CI job
`litellm-real-proxy-integration`.

## Model registration (FTF-1006-P3a)

`python -m workers.deploy serving register --organization-id O --project-id P --deployment-id D
--connection-id C --alias A` makes a READY local deployment a candidate alias in the gateway
(`gateway_model_registration`, `workers/deploy/gateway_registration.py`). It is a separate step
after `serving start` reports ready. The rollout flow will call it (follow-up FTF-1006-F3).

- **Management binding.** Set the connection's `management_secret_ref` (a proxy_admin user's
  key, above) with `PATCH /api/v1/organizations/{org}/connections/litellm/{id}`
  (organization_admin, audited, never echoed). Without it registration is
  `management_binding_missing`. The capability check runs before any write: an inference-only
  key is `management_key_not_capable` and nothing is registered.
- **Per-deployment engine key.** `serving start` mints a fresh key for each local deployment
  and stores it in OpenBao at `<SOVRA_SERVING_API_KEY_REF path>/deployments/<deployment id>`,
  same mount and field. The deployment records only that reference. If minting fails, start
  ends BLOCKED `secret_unavailable` before launch, with no fallback to the host key. The key is
  deleted when the deployment ends. Registration resolves it from OpenBao and hands it to the
  gateway (`litellm_params.api_key`) and to nothing else: it is never printed, logged, stored on
  a Factory row or returned.
- **OpenBao policy change.** The serving controller's token now also needs `create`, `update`,
  `read` and `delete` on `<mount>/data/<host path>/deployments/*` and `delete` on
  `<mount>/metadata/<host path>/deployments/*`, besides `read` on the host reference. The
  registration command's token needs `read` on those paths and on each connection's management
  reference.
- **BYOC.** A BYOC deployment's key lives in the operator's cluster Secret, which the
  controller cannot read: `engine_key_not_readable_by_controller` (follow-up FTF-1006-F2).
- **Outcomes.** Each attempt is a `gateway_alias_bindings` row (migration 0068). It is
  `registered` only after `GET /model/info` reads back this alias, id, model and api base;
  otherwise `blocked` or `failed` with a typed code, never success. A gateway outage never
  affects serving. `serving unregister`, and `serving stop` best effort, delete the gateway's
  model and record `unregistered` or `unregister_failed`.
- **Tool calls through the gateway (FTF-1006-P3b).** When the deployment's model version serves
  tool calls, registration then makes one tool-call round trip THROUGH the gateway, addressed to
  the gateway model id it has just registered (not the alias: the gateway balances an alias over
  every model that shares it, so only the id is sure to reach this deployment): a `tool_choice`
  auto call, a forced call and the tool result, judged on the structured
  `tool_calls` only (text JSON or markup in content, a truncated call, another name or arguments
  off the schema all fail). The alias is `registered` (`tool_calls: verified`) only when it
  passes. Otherwise the gateway model is deleted and the deletion verified against the gateway's
  own model list (`GET /model/info`): `failed` `gateway_tool_call_unverified` with the probe's
  code as `cause`, or, when the model cannot be shown gone, `failed` `gateway_model_residue` with
  the gateway model id kept on the row (delete it in the gateway by that id). A version without
  tool calls is registered without the probe (`tool_calls: not_served`).
- **An alias the gateway already serves is refused (FTF-1006-P3b).** Before any write,
  registration reads the gateway's model list. If any model already carries the alias (an
  operator's model, or another connection's registration), registration is `blocked`
  `gateway_alias_in_use` and the gateway is left untouched: the gateway balances an alias over
  every model that shares it, so a second model would take a share of the other's traffic. A list
  that cannot be read is `failed` `gateway_alias_unverified`, never taken as free. Two
  registrations of one alias racing between that read and the write are not excluded (the binding
  table's live-alias index excludes them per connection only).
- **Recovery (FTF-1006-P3a-F1).** `python -m workers.deploy serving reconcile --organization-id O
  --project-id P --deployment-id D --binding-id B` finishes one binding:
  - a binding left `registering` (its process ended mid-registration) more than 15 minutes ago:
    the binding is first claimed `failed` `gateway_registration_interrupted` (FTF-1006-P3a-F2: a
    registration that finished meanwhile wins, and nothing of it is removed; one still running
    loses its own final write and removes its model itself), then its gateway model
    `sovra-<binding>` is removed, verified against the gateway's model list. When the model cannot
    be shown gone, the answer is FAILED `gateway_model_residue` and a `residue_remains` audit row
    keeps it pending;
  - a younger one is refused (`binding_within_grace`), so a registration still running is never
    touched. The 15 minutes stay at least 5 minutes above the longest a registration can run
    (three probe requests of 120 s and eight other gateway calls of 15 s: 8 minutes), pinned by a
    test against the client's own timeouts;
  - a pending residue (a `gateway_model_residue` or interrupted binding without a
    `residue_cleared` audit: a reconcile that failed after its claim is retried, never taken as
    done) has its model removed again while the gateway still lists it (CLEARED
    once gone, with a `residue_cleared` audit; the row stays `failed`). Once cleared it is never
    re-checked by unregister, stop or reconcile.
  - a registration that loses its final write to a reconcile and cannot remove its own model
    writes `residue_remains`, so the binding is pending again even when that reconcile had already
    listed the gateway (before the model was written) and recorded `residue_cleared`. The two are
    ordered by the binding row's lock (`SELECT ... FOR UPDATE`): the reconcile holds it from its
    gateway list to its audit, and the registration's audit takes it first. The hold is bounded by
    the server (`idle_in_transaction_session_timeout`: three gateway calls of 15 s plus 15 s), a
    writer waits longer than any hold (`lock_timeout` 90 s, with a transaction-local
    `statement_timeout` above it that overrides the engine's own), and a lock not granted or a hold
    ended by the server commits no audit: the binding stays pending and is retried.

  A second run on a finished binding changes nothing and gives the same answer. `serving start`
  ending its own deployment (the engine exited, the startup timed out, a signal stopped it) now
  unregisters it best effort, as `serving stop` does. When a stop and the ending start both
  unregister (FTF-1006-P3a-F2), a delete the gateway does not confirm still counts as unregistered
  once the gateway's model list, read and parsed, no longer holds the model; a list that cannot be
  read leaves the binding `unregister_failed`.
- **Probe traffic is tagged.** Every probe request carries `user` and `metadata.tags` set to
  `sovra-registration-probe`, so the gateway's spend and usage logs show it as the Factory's
  registration probe, not as a tenant's traffic (the gateway strips both before the engine). It
  is sent with the management key; it carries no `max_tokens`, so the deployment's serving front
  applies its own output cap. Exclude that tag from tenant usage reports in the gateway.

**Threat notes (gateway to engine).** The gateway reaches the engine over plain http at the
deployment's RECORDED endpoint (`http://<endpoint>/v1`; no other endpoint is ever registered,
and an unspecified bind address such as `0.0.0.0` is refused, `engine_endpoint_not_routable`).
On that hop the engine key and the prompts travel unencrypted, so:

- keep the gateway and the serving host on one private network segment, and restrict ingress
  to the serving address to the gateway (a network policy or firewall rule);
- the key is per deployment, so a key read off the wire opens only that deployment, and it
  dies with it;
- the gateway stores the key encrypted at rest under its own salt key; rotate by stopping the
  deployment (the key is deleted) and starting a new one.

Proven against the real proxy: `tests/integration/test_ftf_1006_p3a_real_litellm.py` and, with
real OpenBao and the real `serving start` entry, `tests/integration/test_ftf_1006_p3b_tool_call_litellm.py`
(CI job `litellm-real-proxy-integration`).
