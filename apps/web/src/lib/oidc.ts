// OpenID Connect sign-in (authorization code flow with PKCE) for Google, Microsoft
// Entra ID, Keycloak or any compliant provider. The verified ID token is what the
// UI presents to the control plane, so the provider's client ID must be the
// audience the control plane expects.
//
// Two kinds of provider: the deployment's own (OIDC_ISSUER, OIDC_CLIENT_ID and an
// optional OIDC_CLIENT_SECRET), and, in a multi-tenant deployment, each
// organisation's own provider, looked up from the control plane's public
// /v1/public/tenants/{id}/sign-in. Those are public clients: PKCE, no secret.
import { createRemoteJWKSet, jwtVerify, type JWTPayload } from "jose";
import { checkPublicUrl, fetchNoRedirect } from "./url-policy";

export interface OidcConfig {
  issuer: string;
  clientId: string;
  clientSecret: string;
  scopes: string;
}

interface Discovery {
  issuer: string;
  authorization_endpoint: string;
  token_endpoint: string;
  jwks_uri: string;
  end_session_endpoint?: string;
  revocation_endpoint?: string;
}

export interface Tokens {
  idToken: string;
  refreshToken?: string;
}

export function oidcConfig(): OidcConfig | null {
  const issuer = process.env.OIDC_ISSUER?.replace(/\/$/, "");
  const clientId = process.env.OIDC_CLIENT_ID;
  if (!issuer || !clientId) return null;
  return {
    issuer,
    clientId,
    clientSecret: process.env.OIDC_CLIENT_SECRET ?? "",
    scopes: process.env.OIDC_SCOPES ?? "openid email profile",
  };
}

const CONTROL_PLANE_URL = process.env.CONTROL_PLANE_INTERNAL_URL ?? "http://localhost:8090";
const ORG_ID = /^[a-z0-9][a-z0-9-]{2,62}$/;

/** The sign-in provider of one organisation, or null if it has none. */
export async function tenantOidcConfig(tenantId: string): Promise<OidcConfig | null> {
  if (!ORG_ID.test(tenantId)) return null;
  const resp = await fetch(`${CONTROL_PLANE_URL}/v1/public/tenants/${tenantId}/sign-in`, { cache: "no-store" });
  if (!resp.ok) return null;
  const body = (await resp.json()) as { issuer: string; client_id: string };
  return { issuer: body.issuer.replace(/\/$/, ""), clientId: body.client_id, clientSecret: "", scopes: "openid email profile" };
}

/** Rebuild the provider used at login (kept in the sealed login cookie). The
 * deployment's client secret is only ever used with the deployment's own client. */
/** True for the deployment's own provider (set by the operator), whose endpoints are
 * trusted; false for an organisation's provider, whose endpoints are vetted. */
function isDeploymentProvider(cfg: OidcConfig): boolean {
  const own = oidcConfig();
  return own !== null && own.issuer === cfg.issuer && own.clientId === cfg.clientId;
}

/** Hosts besides the issuer's own that an organisation's provider may name for its
 * endpoints (Google, for one, serves keys and tokens from googleapis.com hosts). */
function endpointHosts(): Set<string> {
  const raw = process.env.OIDC_ENDPOINT_HOSTS ?? "oauth2.googleapis.com,www.googleapis.com,openidconnect.googleapis.com";
  return new Set(
    raw
      .split(",")
      .map((h) => h.trim().toLowerCase())
      .filter(Boolean),
  );
}

/** For an organisation's provider: every endpoint in its discovery document must be
 * https, public and on the issuer's host (or OIDC_ENDPOINT_HOSTS). */
async function vetEndpoints(cfg: OidcConfig, doc: Discovery): Promise<void> {
  const issuerHost = new URL(cfg.issuer).hostname.toLowerCase();
  const allowed = endpointHosts();
  const named = [doc.authorization_endpoint, doc.token_endpoint, doc.jwks_uri, doc.end_session_endpoint, doc.revocation_endpoint];
  for (const url of named) {
    if (url === undefined) continue;
    if (typeof url !== "string") throw new Error("OIDC discovery has a malformed endpoint");
    const parsed = await checkPublicUrl(url);
    const host = parsed.hostname.toLowerCase();
    if (host !== issuerHost && !allowed.has(host)) {
      throw new Error(`OIDC endpoint host ${host} is not the issuer's (${issuerHost}); allow it with OIDC_ENDPOINT_HOSTS`);
    }
  }
}

export function configFor(issuer: string, clientId: string): OidcConfig {
  const own = oidcConfig();
  if (own && own.issuer === issuer && own.clientId === clientId) return own;
  return { issuer, clientId, clientSecret: "", scopes: "openid email profile" };
}

const discoveryCache = new Map<string, { at: number; doc: Discovery; jwks: ReturnType<typeof createRemoteJWKSet> }>();

async function discovered(cfg: OidcConfig) {
  // The cache is keyed by issuer and client, so an organisation's provider is never
  // served the trusted (unvetted) entry of the deployment's provider, or vice versa.
  const hit = discoveryCache.get(`${cfg.issuer} ${cfg.clientId}`);
  if (hit && Date.now() - hit.at < 3600_000) return hit;
  const trusted = isDeploymentProvider(cfg);
  const url = `${cfg.issuer}/.well-known/openid-configuration`;
  if (!trusted) await checkPublicUrl(url);
  const resp = await fetchNoRedirect(url, { cache: "no-store" });
  if (!resp.ok) throw new Error(`OIDC discovery failed: HTTP ${resp.status}`);
  const doc = (await resp.json()) as Discovery;
  // OpenID Connect Discovery §4.3: the document must name the issuer it was fetched for.
  if (doc.issuer?.replace(/\/$/, "") !== cfg.issuer) throw new Error("OIDC discovery names a different issuer");
  if (!trusted) await vetEndpoints(cfg, doc);
  const entry = { at: Date.now(), doc, jwks: createRemoteJWKSet(new URL(doc.jwks_uri)) };
  discoveryCache.set(`${cfg.issuer} ${cfg.clientId}`, entry);
  return entry;
}

export async function discover(cfg: OidcConfig): Promise<Discovery> {
  return (await discovered(cfg)).doc;
}

function b64url(bytes: Uint8Array): string {
  let s = "";
  bytes.forEach((b) => (s += String.fromCharCode(b)));
  return btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

export function randomToken(): string {
  return b64url(crypto.getRandomValues(new Uint8Array(32)));
}

export async function pkceChallenge(verifier: string): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier));
  return b64url(new Uint8Array(digest));
}

async function tokenRequest(cfg: OidcConfig, body: URLSearchParams): Promise<Tokens> {
  const doc = await discover(cfg);
  body.set("client_id", cfg.clientId);
  if (cfg.clientSecret) body.set("client_secret", cfg.clientSecret);
  const resp = await fetchNoRedirect(doc.token_endpoint, {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body,
    cache: "no-store",
  });
  if (!resp.ok) throw new Error(`Token request failed: HTTP ${resp.status}`);
  const tokens = (await resp.json()) as { id_token?: string; refresh_token?: string };
  if (!tokens.id_token) throw new Error("The provider returned no ID token");
  return { idToken: tokens.id_token, refreshToken: tokens.refresh_token };
}

export async function exchangeCode(
  cfg: OidcConfig,
  code: string,
  verifier: string,
  redirectUri: string,
): Promise<Tokens> {
  return tokenRequest(
    cfg,
    new URLSearchParams({ grant_type: "authorization_code", code, redirect_uri: redirectUri, code_verifier: verifier }),
  );
}

/** A fresh ID token from a refresh token. Providers that rotate refresh tokens return
 * a new one, which replaces the old; otherwise the old one is kept. */
export async function refreshTokens(cfg: OidcConfig, refreshToken: string): Promise<Tokens> {
  const tokens = await tokenRequest(cfg, new URLSearchParams({ grant_type: "refresh_token", refresh_token: refreshToken }));
  return { idToken: tokens.idToken, refreshToken: tokens.refreshToken ?? refreshToken };
}

/** Verify an ID token. ``nonce`` is checked on sign-in; a refreshed token need not carry one. */
export async function verifyIdToken(cfg: OidcConfig, idToken: string, nonce: string | null): Promise<JWTPayload> {
  const { doc, jwks } = await discovered(cfg);
  const { payload } = await jwtVerify(idToken, jwks, { issuer: doc.issuer, audience: cfg.clientId });
  if (nonce !== null && payload.nonce !== nonce) throw new Error("Nonce mismatch");
  return payload;
}

/** Best effort: tell the provider a refresh token is no longer needed. */
export async function revokeRefreshToken(cfg: OidcConfig, refreshToken: string): Promise<void> {
  const doc = await discover(cfg);
  if (!doc.revocation_endpoint) return;
  const body = new URLSearchParams({ token: refreshToken, token_type_hint: "refresh_token", client_id: cfg.clientId });
  if (cfg.clientSecret) body.set("client_secret", cfg.clientSecret);
  await fetchNoRedirect(doc.revocation_endpoint, {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body,
    cache: "no-store",
  }).catch(() => undefined);
}
