import { NextResponse } from "next/server";
import { baseUrl } from "@/lib/base-url";
import { discover, oidcConfig, pkceChallenge, randomToken, tenantOidcConfig } from "@/lib/oidc";
import { LOGIN_COOKIE, cookieOptions, seal } from "@/lib/session";

export const dynamic = "force-dynamic";

// GET /api/auth/login            -> the deployment's provider (OIDC_ISSUER)
// GET /api/auth/login?org=<id>   -> that organisation's own provider
export async function GET(req: Request): Promise<Response> {
  const org = new URL(req.url).searchParams.get("org")?.trim().toLowerCase();
  const cfg = org ? await tenantOidcConfig(org) : oidcConfig();
  if (!cfg) {
    const reason = org ? "unknown_organisation" : "not_configured";
    return NextResponse.redirect(`${baseUrl(req)}/?auth_error=${reason}`);
  }
  const doc = await discover(cfg);
  const state = randomToken();
  const nonce = randomToken();
  const verifier = randomToken();
  const url = new URL(doc.authorization_endpoint);
  url.search = new URLSearchParams({
    response_type: "code",
    client_id: cfg.clientId,
    redirect_uri: `${baseUrl(req)}/api/auth/callback`,
    scope: cfg.scopes,
    state,
    nonce,
    code_challenge: await pkceChallenge(verifier),
    code_challenge_method: "S256",
  }).toString();
  const res = NextResponse.redirect(url.toString());
  const expires = Math.floor(Date.now() / 1000) + 600;
  const login = { state, nonce, verifier, issuer: cfg.issuer, clientId: cfg.clientId };
  res.cookies.set(LOGIN_COOKIE, await seal(login, expires), { ...cookieOptions, maxAge: 600 });
  return res;
}
