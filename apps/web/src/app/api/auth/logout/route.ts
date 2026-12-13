import { NextResponse, type NextRequest } from "next/server";
import { baseUrl, sameOrigin } from "@/lib/base-url";
import { configFor, discover, revokeRefreshToken } from "@/lib/oidc";
import { SESSION_COOKIE, unseal, type Session } from "@/lib/session";

export const dynamic = "force-dynamic";

// Ends the local session and, when the provider supports it, the provider's session too
// (RP-initiated logout through its end_session_endpoint), so the next sign-in asks again.
export async function POST(req: NextRequest): Promise<Response> {
  const home = `${baseUrl(req)}/`;
  if (!sameOrigin(req)) return Response.json({ detail: "Cross-site request refused" }, { status: 403 });
  const session = await unseal<Session>(req.cookies.get(SESSION_COOKIE)?.value);
  let target = home;
  if (session?.issuer && session.clientId) {
    const cfg = configFor(session.issuer, session.clientId);
    try {
      if (session.refreshToken) await revokeRefreshToken(cfg, session.refreshToken);
      const doc = await discover(cfg);
      if (doc.end_session_endpoint) {
        const url = new URL(doc.end_session_endpoint);
        url.searchParams.set("id_token_hint", session.idToken);
        url.searchParams.set("client_id", cfg.clientId);
        url.searchParams.set("post_logout_redirect_uri", home);
        target = url.toString();
      }
    } catch {
      // The provider is unreachable: the local session still ends.
    }
  }
  const res = NextResponse.redirect(target, { status: 303 });
  res.cookies.delete(SESSION_COOKIE);
  return res;
}
