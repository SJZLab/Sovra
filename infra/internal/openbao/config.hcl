# FTF-R008 -- OpenBao server configuration for the internal compact placement.
# Starts sealed and uninitialized: an operator initializes and unseals it (`bao operator init`,
# `bao operator unseal`) and keeps the unseal keys outside this deployment. Every read needs a
# token; there is no anonymous access. The listener is on the private `secrets` network only and is
# not published; TLS on this listener is an INTERNAL_PRODUCTION requirement (P2), recorded in the
# dependency inventory.
# Integrated storage (single node in the compact placement); the pinned commit has no file backend.
storage "raft" {
  path    = "/openbao/data"
  node_id = "openbao-1"
}
listener "tcp" {
  address     = "0.0.0.0:8200"
  tls_disable = true
}
api_addr     = "http://openbao:8200"
cluster_addr = "http://openbao:8201"
ui           = false
