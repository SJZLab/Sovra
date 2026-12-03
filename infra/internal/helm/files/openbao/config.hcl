# FTF-R008-P2a2a -- OpenBao in INTERNAL_PRODUCTION: the compact placement's server mode
# (infra/internal/openbao/config.hcl), with TLS on its listener from the placement CA.
# Starts sealed and uninitialised; the chart never initialises or unseals it and stores no unseal
# key or root token anywhere. The operator does both from inside the pod (README.md, "OpenBao").
storage "raft" {
  path    = "/openbao/data"
  node_id = "openbao-0"
}
listener "tcp" {
  address         = "0.0.0.0:8200"
  tls_cert_file   = "/etc/sovra/tls/tls.crt"
  tls_key_file    = "/etc/sovra/tls/tls.key"
  tls_min_version = "tls12"
}
api_addr     = "https://openbao:8200"
cluster_addr = "https://127.0.0.1:8201"
ui           = false
