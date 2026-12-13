{{- define "llmfo.fullname" -}}
{{- printf "%s" .Release.Name | trunc 40 | trimSuffix "-" -}}
{{- end -}}

{{- define "llmfo.labels" -}}
app.kubernetes.io/part-of: llm-finops
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" }}
{{- end -}}

{{- define "llmfo.selector" -}}
app.kubernetes.io/instance: {{ .root.Release.Name }}
app.kubernetes.io/component: {{ .component }}
{{- end -}}

{{- define "llmfo.image" -}}
{{- $registry := required "image.registry is required, e.g. ghcr.io/chaitanyashahare/llm-finops" .root.Values.image.registry -}}
{{- printf "%s/%s:%s" $registry .name (default .root.Chart.AppVersion .root.Values.image.tag) -}}
{{- end -}}

{{- define "llmfo.secret" -}}
- name: {{ .env }}
  valueFrom:
    secretKeyRef:
      name: {{ .root.Values.secrets.existingSecret }}
      key: {{ .key }}
      {{- if .optional }}
      optional: true
      {{- end }}
{{- end -}}

{{- define "llmfo.controlPlaneUrl" -}}
{{- if .Values.edgeGuard.controlPlaneUrl -}}
{{ .Values.edgeGuard.controlPlaneUrl }}
{{- else -}}
http://{{ include "llmfo.fullname" . }}-control-plane:{{ .Values.controlPlane.service.port }}
{{- end -}}
{{- end -}}

{{- define "llmfo.tenantEnv" -}}
- name: DEFAULT_TENANT_ID
  value: {{ .Values.tenant.id | quote }}
- name: DEFAULT_TENANT_NAME
  value: {{ .Values.tenant.name | quote }}
- name: REPORTING_CURRENCY
  value: {{ .Values.tenant.reportingCurrency | quote }}
{{- end -}}

{{- define "llmfo.podSecurity" -}}
securityContext:
  {{- toYaml .Values.podSecurityContext | nindent 2 }}
{{- with .Values.imagePullSecrets }}
imagePullSecrets:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- end -}}

{{/* Tenant key service settings (control plane and worker). */}}
{{- define "llmfo.tenantKeys" -}}
{{ include "llmfo.secret" (dict "root" . "env" "LOCAL_MASTER_KEY" "key" "local-master-key" "optional" true) }}
{{ include "llmfo.secret" (dict "root" . "env" "VAULT_TOKEN" "key" "vault-token" "optional" true) }}
{{- with .Values.tenantKeys }}
- name: TENANT_KEY_PROVIDER
  value: {{ .provider | quote }}
- name: VAULT_ADDR
  value: {{ if eq .provider "vault" }}{{ required "tenantKeys.vault.address is required with the vault provider" .vault.address | quote }}{{ else }}""{{ end }}
- name: VAULT_TRANSIT_MOUNT
  value: {{ .vault.transitMount | quote }}
- name: VAULT_KEY_PREFIX
  value: {{ .vault.keyPrefix | quote }}
- name: KMS_DELETION_WINDOW_DAYS
  value: {{ .kmsDeletionWindowDays | quote }}
{{- end }}
{{- end -}}
