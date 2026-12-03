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
{{- printf "%s:%s" $img.repository (required (printf "images.%s.tag must name the build" .image) $img.tag) -}}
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
sovra.declaredUrl: fail unless `url` is on exactly the declared endpoint: same scheme and exactly
`host:port`, the port written out (the boundary classifies only explicit ports). Renders nothing.
*/ -}}
{{- define "sovra.declaredUrl" -}}
{{- $e := .endpoint -}}
{{- if not $e.host }}{{ fail (printf "%s.host is required (it is declared on the private boundary)" .on) }}{{ end -}}
{{- $u := urlParse (required .what .url) -}}
{{- $hostport := printf "%s:%d" $e.host (int $e.port) -}}
{{- if not (and (eq $u.scheme $e.scheme) (eq $u.host $hostport)) -}}
{{- fail (printf "%s is not on %s (the private boundary declares only that endpoint)" .what .on) -}}
{{- end -}}
{{- end -}}
