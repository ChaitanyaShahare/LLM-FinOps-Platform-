// The public URL the browser uses, for OIDC redirects. Set PUBLIC_BASE_URL behind
// a reverse proxy; otherwise it is taken from the request.
export function baseUrl(req: Request): string {
  const configured = process.env.PUBLIC_BASE_URL?.replace(/\/$/, "");
  if (configured) return configured;
  const url = new URL(req.url);
  return `${url.protocol}//${url.host}`;
}

/** True unless the browser says the request came from another site. With
 * PUBLIC_BASE_URL set, the Origin must equal it; otherwise its host must equal the
 * host the browser addressed. Clients that send neither header (scripts) pass. */
export function sameOrigin(req: Request): boolean {
  if (req.headers.get("sec-fetch-site") === "cross-site") return false;
  const origin = req.headers.get("origin");
  if (!origin) return true;
  let parsed: URL;
  try {
    parsed = new URL(origin);
  } catch {
    return false;
  }
  const configured = process.env.PUBLIC_BASE_URL?.replace(/\/$/, "");
  if (configured) return parsed.origin === new URL(configured).origin;
  const host = req.headers.get("x-forwarded-host") ?? req.headers.get("host") ?? new URL(req.url).host;
  return parsed.host === host;
}
