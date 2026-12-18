{{/* FTF-R008-P2a -- shared helpers. */}}

{{- define "sovra.labels" -}}
app.kubernetes.io/part-of: sovra
app.kubernetes.io/instance: {{ .root.Release.Name }}
app.kubernetes.io/name: {{ .name }}
{{- end -}}

{{- define "sovra.selector" -}}
app.kubernetes.io/instance: {{ .root.Release.Name }}
app.kubernetes.io/name: {{ .name }}
{{- end -}}

{{/* A Factory image built from this repository: repository:tag, the tag is required. */}}
{{- define "sovra.factoryImage" -}}
{{- $img := index .Values.images .image -}}
{{- if $img.digest -}}
{{- /* FTF-R008-P2c-QW: by digest (the provisioning admission requires it for worker pods). */ -}}
{{- if not (regexMatch "^sha256:[0-9a-f]{64}$" $img.digest) -}}
{{- fail (printf "images.%s.digest must be sha256:<64 hex>" .image) -}}
{{- end -}}
{{- printf "%s@%s" $img.repository $img.digest -}}
{{- else -}}
{{- printf "%s:%s" $img.repository (required (printf "images.%s.tag must name the build" .image) $img.tag) -}}
{{- end -}}
{{- end -}}

{{/* FTF-R008-P2c-QW: the PriorityClass of a workload class (serving, control, evaluation, training). */}}
{{- define "sovra.priorityClass" -}}
{{- if not (has .class (list "serving" "control" "evaluation" "training")) -}}
{{- fail (printf "unknown workload class %s" .class) -}}
{{- end -}}
{{- printf "%s-%s" .root.Release.Name .class -}}
{{- end -}}

{{/* FTF-H027-P3c-3a: every pod of the release resolves names only through the resolver the
organisation provides (clusterDns.nameservers): the kubelet's default resolver configuration is
not used, so nothing is forwarded unless that resolver forwards it. Required. */}}
{{- define "sovra.podDns" -}}
{{- $servers := .Values.clusterDns.nameservers -}}
{{- if not $servers }}{{ fail "clusterDns.nameservers is required: the address of the resolver the release's pods use (it must answer the cluster's own names and forward no public name)" }}{{ end -}}
{{- /* FTF-H027-P3c-3c: one anchor around both alternatives; an IPv4 octet is 0-255, an IPv6
address has at least two colons. */ -}}
{{- $octet := "(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])" -}}
{{- $ip := printf "^(%s(\\.%s){3}|[0-9a-fA-F]{0,4}(:[0-9a-fA-F]{0,4}){2,7})$" $octet $octet -}}
{{- range $servers }}{{ if not (regexMatch $ip (toString .)) }}{{ fail (printf "clusterDns.nameservers must be IP addresses, not %s" (toString .)) }}{{ end }}{{ end -}}
{{- /* FTF-H027-J2: never the unspecified (wildcard) address, in any spelling: 0.0.0.0, or an IPv6
address of zeros and colons only (::, ::0, 0::, 0:0:0:0:0:0:0:0). */ -}}
{{- range $servers }}{{ if regexMatch "^([0:]+|0\\.0\\.0\\.0)$" (toString .) }}{{ fail (printf "clusterDns.nameservers must not be an unspecified address (%s): a resolver needs a real address" (toString .)) }}{{ end }}{{ end -}}
{{- /* FTF-H027-J2-F1: never an IPv4-mapped address (a zeros-and-colons prefix, then ffff:), in any
spelling: ::ffff:0:0 reaches the local host on a dual-stack node. Every mapped resolver is refused,
not a list of spellings; write the plain IPv4 address. (A dotted form fails the shape check.) */ -}}
{{- range $servers }}{{ if regexMatch "^[0:]*:[fF]{4}:" (toString .) }}{{ fail (printf "clusterDns.nameservers must not be an IPv4-mapped address (%s): give the plain IPv4 address" (toString .)) }}{{ end }}{{ end -}}
dnsPolicy: None
dnsConfig:
  nameservers: {{ toJson $servers }}
  searches:
    - {{ printf "%s.svc.%s" .Release.Namespace .Values.clusterDomain }}
    - {{ printf "svc.%s" .Values.clusterDomain }}
    - {{ .Values.clusterDomain }}
  options:
    - {name: ndots, value: "5"}
{{- end -}}

{{/* The pod security context every workload runs with: non-root, no privilege escalation. */}}
{{- define "sovra.containerSecurity" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities:
  drop: [ALL]
{{- end -}}

{{/* The CA bundle every client verifies a placement service against. */}}
{{- define "sovra.caVolume" -}}
- name: placement-ca
  secret:
    secretName: {{ include "sovra.tls.caSecret" . }}
    items: [{key: ca.crt, path: ca.crt}]
{{- end -}}

{{/* The CA bundle a client verifies a provided store against (the stand-ins: the placement CA). */}}
{{- define "sovra.providedCaVolume" -}}
- name: provided-ca
  secret:
    secretName: {{ .Values.provided.caSecret | default (include "sovra.tls.caSecret" .) }}
    items: [{key: ca.crt, path: ca.crt}]
{{- end -}}

{{/* FTF-R008-P2c-U: the CA a client verifies the upload store against (its own caSecret, else the
provided stores' CA). */}}
{{- define "sovra.uploadCaVolume" -}}
- name: upload-ca
  secret:
    secretName: {{ .Values.provided.objectStore.upload.caSecret | default (.Values.provided.caSecret | default (include "sovra.tls.caSecret" .)) }}
    items: [{key: ca.crt, path: ca.crt}]
{{- end -}}

{{/* A service's own certificate and key, mounted read-only. */}}
{{- define "sovra.tlsVolume" -}}
- name: tls
  secret:
    secretName: {{ include "sovra.tls.mountSecret" (dict "root" .root "service" .service) }}
    defaultMode: 0440
    items: [{key: tls.crt, path: tls.crt}, {key: tls.key, path: tls.key}]
{{- end -}}

{{/* Database settings for a libpq client: verify-full against the provided-store CA. */}}
{{- define "sovra.pgEnv" -}}
- name: PGSSLMODE
  value: verify-full
- name: PGSSLROOTCERT
  value: /etc/sovra/provided-ca/ca.crt
- name: SOVRA_DB_HOST
  value: {{ .Values.provided.postgres.host | quote }}
- name: SOVRA_DB_PORT
  value: {{ .Values.provided.postgres.port | int | toString | quote }}
{{- end -}}

{{/* Object store settings for the Factory's S3 clients: HTTPS verified against the provided CA. */}}
{{- define "sovra.s3Env" -}}
- name: SOVRA_STORAGE_S3_SCHEME
  value: https
- name: SOVRA_STORAGE_S3_HOST
  value: {{ .Values.provided.objectStore.factory.host | quote }}
- name: SOVRA_STORAGE_S3_PORT
  value: {{ .Values.provided.objectStore.factory.port | quote }}
- name: SOVRA_STORAGE_S3_REGION
  value: us-east-1
- name: AWS_CA_BUNDLE
  value: /etc/sovra/provided-ca/ca.crt
- name: SSL_CERT_FILE
  value: /etc/sovra/provided-ca/ca.crt
{{- end -}}

{{/* The private boundary the Factory processes run under. */}}
{{- define "sovra.boundaryEnv" -}}
- name: SOVRA_PRIVATE_BOUNDARY
  value: /etc/sovra/boundary/private_data_plane.yaml
{{- end -}}

{{- define "sovra.boundaryVolume" -}}
- name: boundary
  configMap:
    name: {{ .Release.Name }}-private-boundary
{{- end -}}

{{/* Projects named Secret keys to /run/secrets/<file>, the layout the compact scripts read. */}}
{{- define "sovra.secretFiles" -}}
- name: run-secrets
  projected:
    defaultMode: 0440
    sources:
{{- range .items }}
      - secret:
          name: {{ index $.root.Values.secrets .secret }}
          items: [{key: {{ .key }}, path: {{ .file }}}]
{{- end }}
{{- end -}}

{{- /*
sovra.declaredUrl: fail unless `url` is on exactly the declared endpoint, as the runtime classifier
(packages/security/privacy_boundary.py) reads it: scheme https, no user info, the host exactly as
declared (a lower-case DNS name) and the port written out. Renders nothing.
*/ -}}
{{- define "sovra.declaredUrl" -}}
{{- $e := .endpoint -}}
{{- if not $e.host }}{{ fail (printf "%s.host is required (it is declared on the private boundary)" .on) }}{{ end -}}
{{- if ne $e.scheme "https" }}{{ fail (printf "%s.scheme must be https (TLS on every link)" .on) }}{{ end -}}
{{- if not (regexMatch "^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*$" $e.host) }}{{ fail (printf "%s.host must be a lower-case DNS name" .on) }}{{ end -}}
{{- $u := urlParse (required .what .url) -}}
{{- $hostport := printf "%s:%d" $e.host (int $e.port) -}}
{{- if not (and (eq $u.scheme "https") (eq $u.userinfo "") (eq $u.host $hostport)) -}}
{{- fail (printf "%s is not on %s (the private boundary declares only that endpoint)" .what .on) -}}
{{- end -}}
{{- end -}}

{{- /*
sovra.network: a declared network (CIDR) for the boundary and an egress ipBlock. Required, and never
the whole address space.
*/ -}}
{{- define "sovra.network" -}}
{{- $c := required (printf "%s is required (the network the private boundary admits)" .what) .cidr -}}
{{- $octet := "(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])" -}}
{{- if not (regexMatch (printf "^%s(\\.%s){3}/(8|9|[12][0-9]|3[0-2])$" $octet $octet) $c) -}}
{{- fail (printf "%s must be an IPv4 CIDR narrower than /0 (a prefix of 8 to 32 bits)" .what) -}}
{{- end -}}
{{- /* FTF-H027-F7: never a network that overlaps link-local (169.254.0.0/16: the cloud metadata
service's 169.254.169.254, and also ECS task credentials 169.254.170.2 and EKS Pod Identity
169.254.170.23) or another cloud metadata address (100.100.100.200; FTF-H027-F7-F1: Azure WireServer
168.63.129.16). Every egress ipBlock
is built from these networks, so the default-deny keeps metadata unreachable only while none of
them contains it. Two CIDRs overlap when their addresses agree on the shorter prefix. */ -}}
{{- $parts := splitList "/" $c -}}
{{- $o := splitList "." (index $parts 0) -}}
{{- $ip := add (mul (atoi (index $o 0)) 16777216) (mul (atoi (index $o 1)) 65536) (mul (atoi (index $o 2)) 256) (atoi (index $o 3)) -}}
{{- $p := atoi (index $parts 1) -}}
{{- /* FTF-H027-J2 / J2-F1: never a network inside 0.0.0.0/8 ("this network": the unspecified
address 0.0.0.0 and the rest of the block, never a destination), as the boundary parser refuses it.
Every prefix is /8 or longer, so a network overlaps 0.0.0.0/8 exactly when its address is below
1.0.0.0. */ -}}
{{- if lt $ip 16777216 -}}
{{- fail (printf "%s must not overlap 0.0.0.0/8 (this network, never a destination)" .what) -}}
{{- end -}}
{{- range $meta := list (list 2851995648 16 "169.254.0.0/16 (link-local, cloud metadata)" "169.254.0.0/16") (list 1684301000 32 "100.100.100.200 (cloud metadata)" "100.100.100.200") (list 2822734096 32 "168.63.129.16 (Azure WireServer)" "168.63.129.16") -}}
{{- $m := min $p (index $meta 1) -}}
{{- $unit := 1 -}}
{{- range until (int (sub 32 $m)) }}{{ $unit = mul $unit 2 }}{{ end -}}
{{- if eq (div $ip $unit) (div (index $meta 0) $unit) -}}
{{- fail (printf "%s must not overlap %s: declare a narrower range that excludes %s (the default-deny keeps cloud metadata unreachable only while no admitted network contains it)" $.what (index $meta 2) (index $meta 3)) -}}
{{- end -}}
{{- end -}}
{{- $c -}}
{{- end -}}

{{- /*
sovra.standInGuard: the stand-ins are single instances with no replication; a production install
refuses them.
*/ -}}
{{- define "sovra.standInGuard" -}}
{{- if and .Values.providedStandIn.enabled (eq .Values.settings.environment "production") -}}
{{- fail "providedStandIn.enabled is refused when settings.environment is production (the stand-ins make no replication claim)" -}}
{{- end -}}
{{- if and .Values.providedStandIn.enabled (or (ne (int .Values.provided.postgres.port) 5432) (ne (int .Values.provided.objectStore.factory.port) 8333) (ne (int .Values.provided.objectStore.mlflow.port) 8333)) -}}
{{- fail "with providedStandIn.enabled the store ports are the stand-ins' own (postgres 5432, object store 8333)" -}}
{{- end -}}
{{- end -}}

{{- /*
sovra.cidrBounds: "<first address as an integer> <size>" of an IPv4 CIDR already checked by
sovra.network.
*/ -}}
{{- define "sovra.cidrBounds" -}}
{{- $parts := splitList "/" . -}}
{{- $o := splitList "." (first $parts) -}}
{{- $addr := add (mul (atoi (index $o 0)) 16777216) (mul (atoi (index $o 1)) 65536) (mul (atoi (index $o 2)) 256) (atoi (index $o 3)) -}}
{{- $size := 1 -}}
{{- range until (sub 32 (atoi (last $parts)) | int) }}{{ $size = mul $size 2 }}{{ end -}}
{{- printf "%d %d" (sub $addr (mod $addr $size)) $size -}}
{{- end -}}

{{- /*
sovra.productionGuards: what the static proof checks on the CI values, enforced for any values.
- the API and the web run at least two replicas (Section 71.1);
- every third-party image is pinned by digest;
- Temporal's history shard count is a whole number of at least 1 (it is fixed at first start);
- without the stand-ins, none of the provided networks (stores, upload store, identity provider, gateway)
  overlaps the cluster's Service or pod network (an ipBlock egress there would reach in-cluster
  pods).
*/ -}}
{{- define "sovra.productionGuards" -}}
{{- if or (lt (int .Values.replicas.api) 2) (lt (int .Values.replicas.web) 2) -}}
{{- fail "replicas.api and replicas.web must each be at least 2" -}}
{{- end -}}
{{- range $name := list "postgres" "seaweedfs" "argilla" "redis" "opensearch" "temporal" "temporalAdminTools" -}}
{{- if not (regexMatch "^[a-z0-9./_-]+@sha256:[0-9a-f]{64}$" (index $.Values.images $name)) -}}
{{- fail (printf "images.%s must be pinned by digest (name@sha256:...)" $name) -}}
{{- end -}}
{{- end -}}
{{- $shards := .Values.temporal.numHistoryShards -}}
{{- if not (and (regexMatch "^[0-9]+$" (toString $shards)) (ge (int $shards) 1)) -}}
{{- fail "temporal.numHistoryShards must be a whole number of at least 1 (it is fixed when the cluster first starts)" -}}
{{- end -}}
{{- if not .Values.providedStandIn.enabled -}}
{{- $outside := list (dict "cidr" .Values.provided.network "what" "provided.network") (dict "cidr" .Values.provided.identityProvider.network "what" "provided.identityProvider.network") (dict "cidr" .Values.provided.modelGateway.network "what" "provided.modelGateway.network") (dict "cidr" .Values.provided.objectStore.upload.network "what" "provided.objectStore.upload.network") -}}
{{- $inside := list (dict "cidr" .Values.clusterServiceNetwork "what" "clusterServiceNetwork") (dict "cidr" .Values.clusterPodNetwork "what" "clusterPodNetwork") -}}
{{- range $out := $outside -}}
{{- $a := include "sovra.cidrBounds" (include "sovra.network" $out) | splitList " " -}}
{{- range $net := $inside -}}
{{- $b := include "sovra.cidrBounds" (include "sovra.network" $net) | splitList " " -}}
{{- $s1 := atoi (index $a 0) -}}{{- $e1 := add $s1 (atoi (index $a 1)) -}}
{{- $s2 := atoi (index $b 0) -}}{{- $e2 := add $s2 (atoi (index $b 1)) -}}
{{- if and (lt $s1 $e2) (lt $s2 $e1) -}}
{{- fail (printf "%s overlaps %s: the API's egress there would reach in-cluster addresses" $out.what $net.what) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- /*
sovra.secretChecksum (FTF-R008-P2b): a checksum of an operator Secret's current data (`lookup`), so a
changed Secret rolls the pods that read it at start. Empty data (render-only tools, or the Secret
not created yet) gives the checksum of nothing; never the data itself.
*/ -}}
{{- define "sovra.secretChecksum" -}}
{{- $s := lookup "v1" "Secret" .root.Release.Namespace (index .root.Values.secrets .secret) -}}
{{- /* Identity and version of the Secret, never its data: a hash of a password on the pod
template would be an offline-guessable verifier for anyone who can read pods. */ -}}
{{- $m := ($s | default dict).metadata | default dict -}}
{{- printf "%s/%s" ($m.uid | default "") ($m.resourceVersion | default "") | sha256sum -}}
{{- end -}}
