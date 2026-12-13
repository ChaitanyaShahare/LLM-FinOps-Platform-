# Kubernetes (Helm)

The chart is in `deploy/helm/llm-finops`; releases publish it to
`oci://ghcr.io/chaitanyashahare/charts/llm-finops`. PostgreSQL 16 and Valkey are external (a
managed service or an operator such as CloudNativePG).

## Profiles

| File | Use |
|---|---|
| `values-small-org.yaml` | Everything in one cluster, one replica each |
| `values-full-vpc.yaml` | Everything inside your network, highly available, ingress, residency |
| `values-hybrid-data-plane.yaml` | Only the edge guard and Bifrost, reporting to a control plane elsewhere |

## Install

1. Create the database and an admin login. Create one Secret with the keys listed in
   `values.yaml` (`secrets.existingSecret`), for example with External Secrets.
2. Install:

```bash
helm install finops oci://ghcr.io/chaitanyashahare/charts/llm-finops --version <version> \
  -f values-small-org.yaml \
  --set image.registry=ghcr.io/chaitanyashahare/llm-finops \
  --set oidc.issuer=https://login.microsoftonline.com/<tenant>/v2.0 \
  --set oidc.clientId=<client id> \
  --set web.publicUrl=https://finops.example.com
```

Migrations run as a pre-install/pre-upgrade hook Job with the admin URL; the
application connects as the non-superuser role. Each edge guard replica keeps its
event spool on its own persistent volume. A NetworkPolicy lets only the edge guard
reach Bifrost.

Verify images before deploying:

```bash
cosign verify ghcr.io/chaitanyashahare/llm-finops/control-plane:<version> \
  --certificate-identity-regexp '^https://github.com/ChaitanyaShahare/LLM-FinOps-Platform-/' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```
