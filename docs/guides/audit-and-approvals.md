# Approvals and audit

## Maker-checker

With maker-checker on (`require_approval`, on by default for onboarded tenants), these
changes are recorded as **change requests** and take effect only when a different
person approves them:

| Change | Proposed with | Approved by |
|---|---|---|
| Publish a price book | `POST /v1/price-books` | `pricebook:approve` |
| Replace the allocation rules | `PUT /v1/config/allocation-rules` | `allocation:approve` |
| Validate a realised saving | `POST /v1/optimisations/{id}/transition` to `validated` | `savings:approve` |
| Change tenant settings, including turning maker-checker off | `PUT /v1/admin/settings` | `settings:manage` |

The proposing call answers `202` with a `request_id`. Then:

```
GET  /v1/change-requests?status=pending
POST /v1/change-requests/{id}/approve    {"reason": "..."}   (optional reason)
POST /v1/change-requests/{id}/reject     {"reason": "..."}   (reason required)
POST /v1/change-requests/{id}/withdraw                        (the requester only)
```

The requester can never approve or reject their own request; the database enforces
this as well as the API. People are compared, not credentials: an API key belongs to
the person who created it (or, for keys a platform operator issues with
`POST /v1/platform/tenants/{id}/api-keys`, to the named `owner`), and an SSO user is
their sign-in name. So an administrator's second key cannot approve the first one's
request. A decision first claims the request (`pending` -> `approving`) in one
statement, so if two people approve at once only one applies the change. Requests expire after 14 days. A request that no longer applies when
approved (a price book version published meanwhile, allocation rules changed since the
proposal) is marked `failed` instead of overwriting the newer state. The web UI shows
pending requests under **Approvals**.

With maker-checker off, the same calls apply directly, and need the approving
permission.

## The audit log

Every change made through the API, the CLI, the worker or the platform operator is
appended to the tenant's audit log: who, what, when and the details. The log is:

- **append-only**: the database refuses `UPDATE`, `DELETE` and `TRUNCATE` on it, for
  every role including the owner;
- **hash-chained**: each entry stores the SHA-256 of its content and of the previous
  entry (`seq`, `prev_hash`, `entry_hash`), and a per-tenant head records the latest.
  Changing, removing or reordering an entry, or cutting off the end, breaks the chain.

The hash covers the canonical JSON (sorted keys, no spaces, UTF-8) of `seq`,
`tenant_id`, `created_at` (UTC ISO 8601 with microseconds), `actor`, `action`,
`resource_type`, `resource_id`, `details` and `prev_hash`; the first entry's
`prev_hash` is 64 zeros. Anyone with an export can recompute it.

| Call | Permission |
|---|---|
| `GET /v1/admin/audit-log?limit=` | `audit:read` |
| `GET /v1/audit/verify` (recomputes the whole chain) | `audit:read` |
| `GET /v1/audit/evidence?start=YYYY-MM-DD&end=YYYY-MM-DD` | `audit:read` |

Give internal and external auditors the `auditor` role: they can read and export
everything above and change nothing.

## Evidence pack

`/v1/audit/evidence` returns one JSON file for an audit period (up to 400 days):

- the chain verification result and the chain head;
- the audit entries in the period;
- an access review: built-in and custom roles, API keys (no secrets), the SSO
  provider and role map, SCIM users with their groups and roles;
- the change requests requested or decided in the period, with maker and checker;
- the price books with their approvers;
- `manifest.sha256`: the SHA-256 of the canonical JSON of everything else in the pack.

Keep the chain head from each pack: a later verification that includes the same
`seq` with the same hash proves nothing before it was changed since.
