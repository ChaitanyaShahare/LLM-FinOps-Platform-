import type { JWTPayload } from "jose";
import { NextResponse, type NextRequest } from "next/server";
import { baseUrl } from "@/lib/base-url";
import { configFor, exchangeCode, verifyIdToken } from "@/lib/oidc";
import { LOGIN_COOKIE, SESSION_COOKIE, cookieOptions, sessionCookie, unseal } from "@/lib/session";

export const dynamic = "force-dynamic";

interface LoginState extends JWTPayload {
  state: string;
  nonce: string;
  verifier: string;
  issuer: string;
  clientId: string;
}

export async function GET(req: NextRequest): Promise<Response> {
  const home = `${baseUrl(req)}/`;
  const params = new URL(req.url).searchParams;
  const login = await unseal<LoginState>(req.cookies.get(LOGIN_COOKIE)?.value);
  const code = params.get("code");
  if (!login || !code || params.get("state") !== login.state) {
    return NextResponse.redirect(`${home}?auth_error=invalid_state`);
  }
  const cfg = configFor(login.issuer, login.clientId);
  try {
    const tokens = await exchangeCode(cfg, code, login.verifier, `${baseUrl(req)}/api/auth/callback`);
    const claims = await verifyIdToken(cfg, tokens.idToken, login.nonce);
    const cookie = await sessionCookie(
      {
        idToken: tokens.idToken,
        idTokenExp: Number(claims.exp ?? Math.floor(Date.now() / 1000) + 3600),
        refreshToken: tokens.refreshToken,
        issuer: cfg.issuer,
        clientId: cfg.clientId,
        sub: claims.sub,
        email: claims.email as string | undefined,
        name: claims.name as string | undefined,
      },
      Math.floor(Date.now() / 1000),
    );
    const res = NextResponse.redirect(home);
    res.cookies.delete(LOGIN_COOKIE);
    res.cookies.set(SESSION_COOKIE, cookie.value, { ...cookieOptions, expires: cookie.expires });
    return res;
  } catch {
    return NextResponse.redirect(`${home}?auth_error=sign_in_failed`);
  }
}
