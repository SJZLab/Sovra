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

Temporal (FTF-R008-P2a2b) has its own CA, in the same all-or-nothing set: it issues Temporal's server
certificate and the Factory API's client certificate, and nothing else. Temporal's frontend accepts a
client certificate from that CA only, so no other workload's certificate (all issued by the placement
CA) is ever accepted there.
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
{{- range $part := list "server" "client" -}}
{{- $_ := required (printf "tls.existingSecrets.temporal.%s must name a TLS Secret issued by Temporal's own CA (keys tls.crt, tls.key, ca.crt)" $part) (index $root.Values.tls.existingSecrets.temporal $part) -}}
{{- end -}}
{{- else -}}
{{- $caSecret := lookup "v1" "Secret" $ns (include "sovra.tls.caSecretName" .) -}}
{{- $complete := and $caSecret (not .Values.tls.rotate) -}}
{{- $temporalKept := dict -}}
{{- range $part := list "server" "client" -}}
{{- $s := lookup "v1" "Secret" $ns (include "sovra.temporalTls.secretName" (dict "root" $root "part" $part)) -}}
{{- if and $s $s.data (index $s.data "tls.crt") (index $s.data "tls.key") (index $s.data "ca.crt") -}}
{{- $_ := set $temporalKept $part (dict "crt" (index $s.data "tls.crt" | b64dec) "key" (index $s.data "tls.key" | b64dec) "ca" (index $s.data "ca.crt" | b64dec)) -}}
{{- else -}}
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
{{- $_ := set $material "temporal" (dict "ca" $temporalKept.server.ca "server" (dict "crt" $temporalKept.server.crt "key" $temporalKept.server.key) "client" (dict "crt" $temporalKept.client.crt "key" $temporalKept.client.key)) -}}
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
{{- $tclient := genSignedCert "factory-api" nil nil (int .Values.tls.days) $tca -}}
{{- $_ := set $material "temporal" (dict "ca" $tca.Cert "server" (dict "crt" $tserver.Cert "key" $tserver.Key) "client" (dict "crt" $tclient.Cert "key" $tclient.Key)) -}}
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
{{- printf "%s%s%s" $m.temporal.ca $s.crt $s.key | sha256sum -}}
{{- end -}}
{{- end -}}

{{/* Temporal's TLS Secret, mounted read-only with its CA. */}}
{{- define "sovra.temporalTls.volume" -}}
- name: temporal-tls
  secret:
    secretName: {{ include "sovra.temporalTls.mountSecret" . }}
    defaultMode: 0440
    items: [{key: tls.crt, path: tls.crt}, {key: tls.key, path: tls.key}, {key: ca.crt, path: ca.crt}]
{{- end -}}
