{{/*
FTF-R008-P2a -- TLS material for every link (Control-plane ruling, 2026-12-02).

"sovra.tls.material" returns, as YAML, one CA certificate and one certificate + key per service in
.Values.tls.services. It is computed once per render and cached on .Values (each template that needs
it calls it; Helm renders all templates against the same .Values), so every Secret and every pod's
checksum annotation see the same set.

All-or-nothing: the CA key is never stored, so a later render cannot sign one new certificate
under the old CA. If every expected Secret already exists (`lookup`) and `tls.rotate` is false,
the existing set is kept whole; otherwise the whole set is regenerated under a new CA. `lookup`
returns nothing under `helm template`, `--dry-run` and render-only tools, so those regenerate on
every render (README.md, "Limits").

With tls.existingSecrets.enabled the chart generates nothing: it references the operator's Secrets
and fails the render if any name is missing.

Temporal (FTF-R008-P2a2b, P2b) has two CAs of its own, in the same all-or-nothing set: Temporal's CA
issues only Temporal's server certificate (its frontend, its internal frontend and its own services),
and Temporal's client CA issues only the Factory API's client certificate. The frontend accepts a
client certificate from the client CA only, so no other certificate is ever accepted there.

OpenSearch (FTF-R008-P2b) has its own CA, in the same all-or-nothing set: it issues only the
node's certificate (CN=opensearch, its own names) and the admin client certificate (subject
CN=sovra-opensearch-admin, no name, the only admin DN OpenSearch accepts), which is mounted only in
OpenSearch's security-admin container. The node trusts that CA alone, never the placement CA.
*/}}

{{/* Every service that terminates TLS: tls.services, plus the provided stand-ins when enabled. */}}
{{- define "sovra.tls.serviceList" -}}
{{- $list := .Values.tls.services -}}
{{- if .Values.providedStandIn.enabled -}}
{{- $list = concat $list (list "postgres" "seaweedfs-factory" "seaweedfs-mlflow") -}}
{{- end -}}
{{- $list | uniq | toJson -}}
{{- end -}}

{{- define "sovra.tls.secretName" -}}
{{- printf "%s-tls-%s" .root.Release.Name .service -}}
{{- end -}}

{{- define "sovra.tls.caSecretName" -}}
{{- printf "%s-tls-ca" .Release.Name -}}
{{- end -}}

{{/* The in-cluster DNS names a service's certificate carries: no wildcard, no external name. */}}
{{- define "sovra.tls.dnsNames" -}}
{{- $svc := .service -}}
{{- $ns := .root.Release.Namespace -}}
{{- $domain := .root.Values.clusterDomain -}}
{{- list $svc (printf "%s.%s" $svc $ns) (printf "%s.%s.svc" $svc $ns) (printf "%s.%s.svc.%s" $svc $ns $domain) | toJson -}}
{{- end -}}

{{- define "sovra.tls.material" -}}
{{- if not (hasKey .Values "_sovraTlsMaterial") -}}
{{- $root := . -}}
{{- $ns := .Release.Namespace -}}
{{- $material := dict "mode" "generated" "ca" "" "services" (dict) -}}
{{- if .Values.tls.existingSecrets.enabled -}}
{{- $_ := set $material "mode" "existing" -}}
{{- $_ := required "tls.existingSecrets.caBundle must name the CA bundle Secret" .Values.tls.existingSecrets.caBundle -}}
{{- $services := include "sovra.tls.serviceList" . | fromJsonArray -}}
{{- range $svc := $services -}}
{{- $_ := required (printf "tls.existingSecrets.services.%s must name that service's TLS Secret" $svc) (index $root.Values.tls.existingSecrets.services $svc) -}}
{{- end -}}
{{- $_ := required "tls.existingSecrets.temporal.server must name Temporal's TLS Secret (keys tls.crt, tls.key, ca.crt: Temporal's CA, client-ca.crt: the CA of the API's client certificate)" .Values.tls.existingSecrets.temporal.server -}}
{{- $_ := required "tls.existingSecrets.temporal.client must name the API's Temporal client TLS Secret (keys tls.crt, tls.key, ca.crt: Temporal's CA)" .Values.tls.existingSecrets.temporal.client -}}
{{- $_ := required "tls.existingSecrets.opensearch.node must name OpenSearch's node TLS Secret (keys tls.crt, tls.key, ca.crt: OpenSearch's own CA)" .Values.tls.existingSecrets.opensearch.node -}}
{{- $_ := required "tls.existingSecrets.opensearch.admin must name OpenSearch's admin TLS Secret (subject CN=sovra-opensearch-admin, issued by OpenSearch's own CA)" .Values.tls.existingSecrets.opensearch.admin -}}
{{- else -}}
{{- $caSecret := lookup "v1" "Secret" $ns (include "sovra.tls.caSecretName" .) -}}
{{- $complete := and $caSecret (not .Values.tls.rotate) -}}
{{- $temporalKept := dict -}}
{{- range $part := list "server" "client" -}}
{{- $s := lookup "v1" "Secret" $ns (include "sovra.temporalTls.secretName" (dict "root" $root "part" $part)) -}}
{{- if and $s $s.data (index $s.data "tls.crt") (index $s.data "tls.key") (index $s.data "ca.crt") (or (eq $part "client") (index $s.data "client-ca.crt")) -}}
{{- $_ := set $temporalKept $part (dict "crt" (index $s.data "tls.crt" | b64dec) "key" (index $s.data "tls.key" | b64dec) "ca" (index $s.data "ca.crt" | b64dec) "clientCa" (index $s.data "client-ca.crt" | default "" | b64dec)) -}}
{{- else -}}
{{- $complete = false -}}
{{- end -}}
{{- end -}}
{{- $osKept := dict -}}
{{- range $part := list "node" "admin" -}}
{{- $s := lookup "v1" "Secret" $ns (include "sovra.opensearchTls.secretName" (dict "root" $root "part" $part)) -}}
{{- if and $s $s.data (index $s.data "tls.crt") (index $s.data "tls.key") (index $s.data "ca.crt") -}}
{{- $_ := set $osKept $part (dict "crt" (index $s.data "tls.crt" | b64dec) "key" (index $s.data "tls.key" | b64dec) "ca" (index $s.data "ca.crt" | b64dec)) -}}
{{- else -}}
{{- $complete = false -}}
{{- end -}}
{{- end -}}
{{- if and $osKept.node $osKept.admin -}}
{{- if ne $osKept.node.ca $osKept.admin.ca -}}
{{- $complete = false -}}
{{- end -}}
{{- end -}}
{{- $existing := dict -}}
{{- $services := include "sovra.tls.serviceList" . | fromJsonArray -}}
{{- range $svc := $services -}}
{{- $s := lookup "v1" "Secret" $ns (include "sovra.tls.secretName" (dict "root" $root "service" $svc)) -}}
{{- if and $s $s.data (index $s.data "tls.crt") (index $s.data "tls.key") -}}
{{- $_ := set $existing $svc (dict "crt" (index $s.data "tls.crt" | b64dec) "key" (index $s.data "tls.key" | b64dec)) -}}
{{- else -}}
{{- $complete = false -}}
{{- end -}}
{{- end -}}
{{- if $complete -}}
{{- $_ := set $material "mode" "kept" -}}
{{- $_ := set $material "ca" (index $caSecret.data "ca.crt" | b64dec) -}}
{{- $_ := set $material "services" $existing -}}
{{- $_ := set $material "temporal" (dict "ca" $temporalKept.server.ca "clientCa" $temporalKept.server.clientCa "server" (dict "crt" $temporalKept.server.crt "key" $temporalKept.server.key) "client" (dict "crt" $temporalKept.client.crt "key" $temporalKept.client.key)) -}}
{{- $_ := set $material "opensearch" (dict "ca" $osKept.node.ca "node" (dict "crt" $osKept.node.crt "key" $osKept.node.key) "admin" (dict "crt" $osKept.admin.crt "key" $osKept.admin.key)) -}}
{{- else -}}
{{- $ca := genCA (printf "%s-placement-ca" .Release.Name) (int .Values.tls.days) -}}
{{- $_ := set $material "ca" $ca.Cert -}}
{{- $issued := dict -}}
{{- range $svc := $services -}}
{{- $names := include "sovra.tls.dnsNames" (dict "root" $root "service" $svc) | fromJsonArray -}}
{{- $ips := list -}}
{{- if hasPrefix "seaweedfs-" $svc -}}
{{- /* SeaweedFS's master, volume server and filer talk gRPC to each other on the pod's own
       loopback with this same certificate: loopback only, never an external name. */ -}}
{{- $names = append $names "localhost" -}}
{{- $ips = list "127.0.0.1" -}}
{{- end -}}
{{- $cert := genSignedCert $svc $ips $names (int $root.Values.tls.days) $ca -}}
{{- $_ := set $issued $svc (dict "crt" $cert.Cert "key" $cert.Key) -}}
{{- end -}}
{{- $_ := set $material "services" $issued -}}
{{- $tca := genCA (printf "%s-temporal-ca" .Release.Name) (int .Values.tls.days) -}}
{{- $tnames := include "sovra.tls.dnsNames" (dict "root" $root "service" "temporal") | fromJsonArray -}}
{{- $tserver := genSignedCert "temporal" nil $tnames (int .Values.tls.days) $tca -}}
{{- $tclientCa := genCA (printf "%s-temporal-client-ca" .Release.Name) (int .Values.tls.days) -}}
{{- $tclient := genSignedCert "factory-api" nil nil (int .Values.tls.days) $tclientCa -}}
{{- $_ := set $material "temporal" (dict "ca" $tca.Cert "clientCa" $tclientCa.Cert "server" (dict "crt" $tserver.Cert "key" $tserver.Key) "client" (dict "crt" $tclient.Cert "key" $tclient.Key)) -}}
{{- $osca := genCA (printf "%s-opensearch-ca" .Release.Name) (int .Values.tls.days) -}}
{{- $osnames := include "sovra.tls.dnsNames" (dict "root" $root "service" "opensearch") | fromJsonArray -}}
{{- $osnode := genSignedCert "opensearch" nil $osnames (int .Values.tls.days) $osca -}}
{{- $osadmin := genSignedCert "sovra-opensearch-admin" nil nil (int .Values.tls.days) $osca -}}
{{- $_ := set $material "opensearch" (dict "ca" $osca.Cert "node" (dict "crt" $osnode.Cert "key" $osnode.Key) "admin" (dict "crt" $osadmin.Cert "key" $osadmin.Key)) -}}
{{- end -}}
{{- end -}}
{{- $_ := set .Values "_sovraTlsMaterial" $material -}}
{{- end -}}
{{- index .Values "_sovraTlsMaterial" | toYaml -}}
{{- end -}}

{{/*
A pod template's checksum annotation for its service's TLS material: when the set changes the
pod spec changes, so the workload rolls. Never the material itself, only its hash.
*/}}
{{- define "sovra.tls.checksum" -}}
{{- $m := include "sovra.tls.material" .root | fromYaml -}}
{{- if eq $m.mode "existing" -}}
{{- printf "existing:%s" (index .root.Values.tls.existingSecrets.services .service) | sha256sum -}}
{{- else -}}
{{- $s := index $m.services .service -}}
{{- printf "%s%s%s" $m.ca $s.crt $s.key | sha256sum -}}
{{- end -}}
{{- end -}}

{{/* The Secret a service mounts its certificate from. */}}
{{- define "sovra.tls.mountSecret" -}}
{{- if .root.Values.tls.existingSecrets.enabled -}}
{{- index .root.Values.tls.existingSecrets.services .service -}}
{{- else -}}
{{- include "sovra.tls.secretName" . -}}
{{- end -}}
{{- end -}}

{{/* The Secret holding the CA bundle (key ca.crt) every client trusts. */}}
{{- define "sovra.tls.caSecret" -}}
{{- if .Values.tls.existingSecrets.enabled -}}
{{- .Values.tls.existingSecrets.caBundle -}}
{{- else -}}
{{- include "sovra.tls.caSecretName" . -}}
{{- end -}}
{{- end -}}

{{/*
Temporal's own TLS set (FTF-R008-P2a2b): `part` is "server" (Temporal's certificate, its frontend and
internode listeners) or "client" (the Factory API's client certificate). Each Secret holds tls.crt,
tls.key and ca.crt (Temporal's CA), and is mounted only by its one workload.
*/}}
{{- define "sovra.temporalTls.secretName" -}}
{{- printf "%s-temporal-tls-%s" .root.Release.Name (eq .part "client" | ternary "factory-api" "server") -}}
{{- end -}}

{{- define "sovra.temporalTls.mountSecret" -}}
{{- if .root.Values.tls.existingSecrets.enabled -}}
{{- index .root.Values.tls.existingSecrets.temporal .part -}}
{{- else -}}
{{- include "sovra.temporalTls.secretName" . -}}
{{- end -}}
{{- end -}}

{{- define "sovra.temporalTls.checksum" -}}
{{- $m := include "sovra.tls.material" .root | fromYaml -}}
{{- if eq $m.mode "existing" -}}
{{- printf "existing:%s" (index .root.Values.tls.existingSecrets.temporal .part) | sha256sum -}}
{{- else -}}
{{- $s := index $m.temporal .part -}}
{{- printf "%s%s%s%s" $m.temporal.ca $m.temporal.clientCa $s.crt $s.key | sha256sum -}}
{{- end -}}
{{- end -}}

{{/* Temporal's TLS Secret, mounted read-only with its CA (and, for the server, the client CA). */}}
{{- define "sovra.temporalTls.volume" -}}
- name: temporal-tls
  secret:
    secretName: {{ include "sovra.temporalTls.mountSecret" . }}
    defaultMode: 0440
    items:
      - {key: tls.crt, path: tls.crt}
      - {key: tls.key, path: tls.key}
      - {key: ca.crt, path: ca.crt}
      {{- if eq .part "server" }}
      - {key: client-ca.crt, path: client-ca.crt}
      {{- end }}
{{- end -}}

{{/*
OpenSearch's own TLS set (FTF-R008-P2b): its own CA issued exactly the node certificate (`opensearch`,
its own names) and the admin certificate (subject CN=sovra-opensearch-admin, no name), and nothing
else, so no placement certificate is trusted on OpenSearch's ports. `part` is "node" or "admin";
each Secret holds tls.crt, tls.key and ca.crt (OpenSearch's CA). The admin Secret is mounted only in
the security-admin container.
*/}}
{{- define "sovra.opensearchTls.secretName" -}}
{{- printf "%s-opensearch-tls-%s" .root.Release.Name .part -}}
{{- end -}}

{{- define "sovra.opensearchTls.mountSecret" -}}
{{- if .root.Values.tls.existingSecrets.enabled -}}
{{- index .root.Values.tls.existingSecrets.opensearch .part -}}
{{- else -}}
{{- include "sovra.opensearchTls.secretName" . -}}
{{- end -}}
{{- end -}}

{{- define "sovra.opensearchTls.checksum" -}}
{{- $m := include "sovra.tls.material" .root | fromYaml -}}
{{- if eq $m.mode "existing" -}}
{{- printf "existing:%s" (index .root.Values.tls.existingSecrets.opensearch .part) | sha256sum -}}
{{- else -}}
{{- $s := index $m.opensearch .part -}}
{{- printf "%s%s%s" $m.opensearch.ca $s.crt $s.key | sha256sum -}}
{{- end -}}
{{- end -}}

{{/* A part's certificate and key (volume `name`), and OpenSearch's CA alone (volume opensearch-ca). */}}
{{- define "sovra.opensearchTls.volume" -}}
- name: {{ .name }}
  secret:
    secretName: {{ include "sovra.opensearchTls.mountSecret" . }}
    defaultMode: 0440
    items: [{key: tls.crt, path: tls.crt}, {key: tls.key, path: tls.key}]
{{- end -}}

{{- define "sovra.opensearchTls.caVolume" -}}
- name: opensearch-ca
  secret:
    secretName: {{ include "sovra.opensearchTls.mountSecret" (dict "root" .root "part" "node") }}
    items: [{key: ca.crt, path: ca.crt}]
{{- end -}}
