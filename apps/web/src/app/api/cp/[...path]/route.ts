// Server-side proxy to the control plane. The browser calls /api/cp/<path>; this
// handler adds the caller's credential, which never reaches browser JavaScript:
// - signed in with OIDC: the verified ID token from the encrypted session cookie;
// - otherwise, only if UI_ALLOW_ANONYMOUS=true (local evaluation): UI_API_KEY.
// Only the routes the UI needs are forwarded; the control plane enforces roles.
import { type NextRequest } from "next/server";
import { configFor, oidcConfig, refreshTokens, verifyIdToken } from "@/lib/oidc";
import { sameOrigin } from "@/lib/base-url";
import { SESSION_COOKIE, cookieOptions, sessionCookie, unseal, type Session } from "@/lib/session";

export const dynamic = "force-dynamic";

const CONTROL_PLANE_URL = process.env.CONTROL_PLANE_INTERNAL_URL ?? "http://localhost:8090";

const ALLOWED_GET = [
  /^v1\/me$/,
  /^v1\/dashboards\/cfo$/,
  /^v1\/reports\/spend$/,
  /^v1\/optimisations$/,
  /^v1\/exports\/focus-1\.5$/,
  /^v1\/price-books$/,
  /^v1\/config$/,
  /^v1\/change-requests$/,
];
const ALLOWED_POST = [
  /^v1\/optimisations\/[A-Za-z0-9_-]+\/transition$/,
  /^v1\/optimisations\/detect$/,
  /^v1\/invoices\/upload$/,
  /^v1\/change-requests\/[A-Za-z0-9_-]+\/(approve|reject|withdraw)$/,
];
const PASS_HEADERS = ["content-type", "content-disposition"];

type RouteContext = { params: Promise<{ path: string[] }> };

// Refreshes in flight, by refresh token, so parallel requests share one refresh (a
// provider that rotates refresh tokens would refuse the second use of the old one).
const refreshing = new Map<string, Promise<Session | null>>();

async function renew(session: Session): Promise<Session | null> {
  if (!session.refreshToken || !session.issuer || !session.clientId) return null;
  const cfg = configFor(session.issuer, session.clientId);
  try {
    const tokens = await refreshTokens(cfg, session.refreshToken);
    const claims = await verifyIdToken(cfg, tokens.idToken, null);
    if (session.sub && claims.sub !== session.sub) return null; // must be the same user
    return { ...session, idToken: tokens.idToken, refreshToken: tokens.refreshToken, idTokenExp: Number(claims.exp) };
  } catch {
    return null;
  }
}

interface Credential {
  headers: Record<string, string>;
  renewed?: Session; // set when the session cookie must be rewritten
}

async function credential(req: NextRequest): Promise<Credential | null> {
  const session = await unseal<Session>(req.cookies.get(SESSION_COOKIE)?.value);
  if (session?.idToken) {
    const now = Math.floor(Date.now() / 1000);
    if (session.idTokenExp && session.idTokenExp - 60 <= now) {
      // The ID token has (nearly) expired: renew it with the refresh token, if any.
      const key = session.refreshToken ?? "";
      let pending = refreshing.get(key);
      if (!pending) {
        pending = renew(session).finally(() => refreshing.delete(key));
        refreshing.set(key, pending);
      }
      const renewed = await pending;
      if (!renewed) return null;
      return { headers: { Authorization: `Bearer ${renewed.idToken}` }, renewed };
    }
    return { headers: { Authorization: `Bearer ${session.idToken}` } };
  }
  if (!oidcConfig() && process.env.UI_ALLOW_ANONYMOUS === "true" && process.env.UI_API_KEY) {
    return { headers: { "X-API-Key": process.env.UI_API_KEY } };
  }
  return null;
}

async function forward(method: "GET" | "POST", req: NextRequest, ctx: RouteContext): Promise<Response> {
  const { path } = await ctx.params;
  const joined = path.join("/");
  const allowed = method === "GET" ? ALLOWED_GET : ALLOWED_POST;
  if (!allowed.some((re) => re.test(joined))) {
    return Response.json({ detail: "Not found" }, { status: 404 });
  }
  // The session cookie is SameSite=Lax; refuse cross-site writes outright as well.
  if (method !== "GET" && !sameOrigin(req)) {
    return Response.json({ detail: "Cross-site request refused" }, { status: 403 });
  }
  const auth = await credential(req);
  if (!auth) {
    return Response.json(
      { detail: "Sign in to continue", sign_in: true, deployment_sign_in: Boolean(oidcConfig()) },
      { status: 401 },
    );
  }
  const query = new URL(req.url).search;
  let upstream: Response;
  try {
    upstream = await fetch(`${CONTROL_PLANE_URL}/${joined}${query}`, {
      method,
      headers: { "Content-Type": "application/json", ...auth.headers },
      body: method === "POST" ? await req.text() : undefined,
      cache: "no-store",
    });
  } catch {
    return Response.json({ detail: "The control plane is not reachable" }, { status: 502 });
  }
  const headers = new Headers();
  for (const name of PASS_HEADERS) {
    const value = upstream.headers.get(name);
    if (value) headers.set(name, value);
  }
  if (auth.renewed) {
    const signedInAt = Number(auth.renewed.signedInAt ?? Math.floor(Date.now() / 1000));
    const cookie = await sessionCookie(auth.renewed, signedInAt);
    const attrs = [
      `${SESSION_COOKIE}=${cookie.value}`,
      `Path=${cookieOptions.path}`,
      `Expires=${cookie.expires.toUTCString()}`,
      "HttpOnly",
      "SameSite=Lax",
      ...(cookieOptions.secure ? ["Secure"] : []),
    ];
    headers.append("Set-Cookie", attrs.join("; "));
  }
  return new Response(upstream.body, { status: upstream.status, headers });
}

export async function GET(req: NextRequest, ctx: RouteContext): Promise<Response> {
  return forward("GET", req, ctx);
}

export async function POST(req: NextRequest, ctx: RouteContext): Promise<Response> {
  return forward("POST", req, ctx);
}
