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
