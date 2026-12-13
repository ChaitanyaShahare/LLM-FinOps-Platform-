# Sign-in, roles and API keys

Every control-plane endpoint except `/health` needs a credential. The tenant always
comes from the credential, never from the request.

## Roles and permissions

Every route checks one permission. Roles are sets of permissions; `GET /v1/permissions`
lists them all and `GET /v1/me` shows yours.

| Role | Permissions |
|---|---|
| `viewer` | `read`: dashboards, reports, the savings register, exports, prices, change requests |
| `finance` | `read`, `savings:manage`, `savings:approve`, `invoice:upload`, `rating:run`, `pricebook:propose`, `pricebook:approve`, `fx:write`, `allocation:propose`, `allocation:approve`, `budget:write` |
| `admin` | Every permission except `ingest` and `scim`: adds `config:write`, `credentials:manage`, `keys:manage`, `roles:manage`, `identity:manage`, `settings:manage`, `audit:read` |
| `auditor` | `read`, `audit:read`: the audit log, chain verification and evidence export; changes nothing |
| `ingest` | Send usage events and outcomes, read the gateway credential feed (the gateway's role) |
| `scim` | The SCIM provisioning endpoints only (the identity provider's role) |

**Custom roles.** An administrator can define roles for the tenant, such as a price
approver who can do nothing else:

```bash
curl -X PUT $CP/v1/admin/roles/price-approver -H "X-API-Key: $ADMIN" \
  -d '{"permissions": ["read", "pricebook:approve"], "description": "Approves price books"}'
```

Custom roles cannot hold `ingest` or `scim`, and cannot be deleted while an API key or
the SSO role map uses them. A person mapped to several roles gets every permission
of each.

Some changes need a second person when the tenant has maker-checker on; see
[Approvals and audit](audit-and-approvals.md).

## API keys (services and scripts)

Create with `POST /v1/admin/api-keys` (`{"name": "...", "role": "viewer"}`) or
`llm-finops create-api-key --name ci --role viewer`. Any built-in or custom role can
be given, except `platform_admin`. The key is shown once and stored
as a SHA-256 digest. Send it as `X-API-Key` or `Authorization: Bearer`. Revoke with
`DELETE /v1/admin/api-keys/{key_id}`.

## OpenID Connect (people)

The web UI signs people in with the authorization code flow and PKCE, then presents
their **ID token** to the control plane. Register the UI as a confidential client with
redirect URI `<PUBLIC_BASE_URL>/api/auth/callback`, and configure:

```
OIDC_ISSUER=<issuer URL>
OIDC_CLIENT_ID=<client id>       # also the control plane's expected audience
OIDC_CLIENT_SECRET=<secret>
SESSION_SECRET=<openssl rand -hex 32>
OIDC_ROLE_CLAIM=groups
OIDC_ROLE_MAP=<group>=admin,<group>=finance,<group>=viewer
```

A user in several mapped groups gets the permissions of every mapped role. Users in no
mapped group are refused unless `OIDC_DEFAULT_ROLE` is set.

| Provider | Issuer | Groups |
|---|---|---|
| Microsoft Entra ID | `https://login.microsoftonline.com/<tenant-id>/v2.0` | Add the `groups` claim to the ID token (Token configuration); values are group object IDs |
| Keycloak | `https://<host>/realms/<realm>` | Add a "Group Membership" mapper to the client, claim name `groups`, "Full group path" off |
| Google | `https://accounts.google.com` | Google ID tokens carry no groups: use `OIDC_DEFAULT_ROLE=viewer` and grant finance or admin through API keys, or put Keycloak in front |

Sessions last as long as the ID token (typically one hour); then the user signs in again.

## Each organisation's own sign-in (multi-tenant)

In a multi-tenant deployment each organisation signs in with its own identity
provider. The tenant's administrator registers it:

```bash
curl -X PUT $CP/v1/admin/identity-provider -H "X-API-Key: $ADMIN" -d '{
  "issuer": "https://login.microsoftonline.com/<directory-id>/v2.0",
  "client_id": "<application id>",
  "role_claim": "groups",
  "role_map": {"<FinOps admins group>": "admin", "<Finance group>": "finance", "<All staff group>": "viewer"},
  "default_role": null
}'
```

Register the web UI as a **public client** (single-page or native, PKCE, no secret)
with redirect URI `<PUBLIC_BASE_URL>/api/auth/callback`. People then sign in from the
UI with their organisation ID, which looks up the provider through the public
`GET /v1/public/tenants/{id}/sign-in` (it reveals only the issuer and client ID).

A token is routed to its organisation by its issuer and audience; each pair can belong
to one organisation only. Tokens signed by any other issuer are refused, and so are
tokens of an organisation that is suspended or offboarded.

**SAML.** The control plane speaks OpenID Connect. For a SAML-only identity provider,
put a broker in between, such as Keycloak (identity brokering, SAML to OIDC) or the
SAML-to-OIDC bridge of your identity platform, and register the broker as the issuer.

## SCIM provisioning

With SCIM the identity provider decides who may sign in and which groups they are in.
Create a key with the `scim` role and give the identity provider:

- SCIM base URL: `<control plane URL>/scim/v2`
- Bearer token: the `scim` key

Supported: Users and Groups with create, read, replace, PATCH (add, replace, remove,
including Entra ID's capitalised operations and `"True"`/`"False"` strings) and
delete; `filter` with `eq` on `userName`, `externalId`, `id`, `emails.value` and
`displayName`; `startIndex` and `count`; `excludedAttributes=members`. Bulk, sorting
and ETags are not supported.

Once the tenant has at least one provisioned user, **SCIM is authoritative**:

- a person signs in only if they are a provisioned, active user, matched on email,
  `preferred_username` or `upn` against `userName` or emails, or on `oid`/`sub`
  against `externalId`;
- their roles come from their SCIM groups through the SSO role map (group display
  names), not from the token's claims;
- deactivating or deleting the user blocks them within 30 seconds, even with a token
  that has not expired.

| Provider | Setup |
|---|---|
| Microsoft Entra ID | Enterprise application → Provisioning → Automatic; Tenant URL as above, Secret Token the `scim` key. Map `userPrincipalName` to `userName` and `objectId` to `externalId`. |
| Okta | Application → General → enable SCIM; SCIM connector base URL as above, unique identifier `userName`, authentication "HTTP Header" with the `scim` key; enable Push New Users, Push Profile Updates, Push Groups. |
| Keycloak | A SCIM client extension (for example the community `keycloak-scim` plugin), configured with the same URL and key. |

Every SCIM change is written to the tenant's audit log.
