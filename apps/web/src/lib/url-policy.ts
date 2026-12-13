// Outbound URL checks for addresses an organisation supplies (its identity provider's
// discovery document and the endpoints it names), so a tenant administrator cannot make
// the web UI call the deployment's own network (server-side request forgery). Mirrors
// the control plane's app.security.urls.UrlPolicy; the control plane vets the issuer
// when it is saved, and this checks again at use, after DNS may have changed.
import { lookup } from "node:dns/promises";
import { isIP } from "node:net";

/** Hosts an operator allows although they resolve to private addresses (on-premises IdP). */
function privateHosts(): Set<string> {
  return new Set(
    (process.env.OIDC_PRIVATE_HOSTS ?? "")
      .split(",")
      .map((h) => h.trim().toLowerCase())
      .filter(Boolean),
  );
}

function ipv4Public(address: string): boolean {
  const [a, b, c] = address.split(".").map(Number);
  if (a === 0 || a === 10 || a === 127 || a >= 224) return false; // this network, private, loopback, multicast, reserved
  if (a === 100 && b >= 64 && b <= 127) return false; // carrier-grade NAT
  if (a === 169 && b === 254) return false; // link-local (cloud metadata)
  if (a === 172 && b >= 16 && b <= 31) return false;
  if (a === 192 && b === 168) return false;
  if (a === 192 && b === 0 && (c === 0 || c === 2)) return false; // IETF protocol assignments, TEST-NET-1
  if (a === 198 && (b === 18 || b === 19)) return false; // benchmarking
  if (a === 198 && b === 51 && c === 100) return false; // TEST-NET-2
  if (a === 203 && b === 0 && c === 113) return false; // TEST-NET-3
  return true;
}

export function isPublicAddress(address: string): boolean {
  const ip = address.split("%", 1)[0].toLowerCase();
  if (isIP(ip) === 4) return ipv4Public(ip);
  if (isIP(ip) !== 6) return false;
  const mapped = ip.match(/^::ffff:(\d+\.\d+\.\d+\.\d+)$/);
  if (mapped) return ipv4Public(mapped[1]);
  if (ip === "::" || ip === "::1") return false;
  const first = parseInt(ip.split(":")[0] || "0", 16);
  if ((first & 0xfe00) === 0xfc00) return false; // unique local fc00::/7
  if ((first & 0xffc0) === 0xfe80) return false; // link-local fe80::/10
  if ((first & 0xff00) === 0xff00) return false; // multicast
  if (first === 0x2001 && parseInt(ip.split(":")[1] || "0", 16) === 0x0db8) return false; // documentation
  return true;
}

/** Throw unless ``url`` is https, has no credentials and its host resolves only to public
 * addresses (or is named in OIDC_PRIVATE_HOSTS). */
export async function checkPublicUrl(url: string): Promise<URL> {
  let parsed: URL;
  try {
    parsed = new URL(url);
  } catch {
    throw new Error("Not a valid URL");
  }
  if (parsed.protocol !== "https:") throw new Error(`Only https URLs are allowed: ${parsed.origin}`);
  if (parsed.username || parsed.password) throw new Error("Credentials in URLs are not allowed");
  const host = parsed.hostname.replace(/^\[|\]$/g, "").toLowerCase();
  if (privateHosts().has(host)) return parsed;
  const addresses = isIP(host) ? [host] : (await lookup(host, { all: true })).map((a) => a.address);
  if (addresses.length === 0) throw new Error(`Cannot resolve ${host}`);
  if (!addresses.every(isPublicAddress)) {
    throw new Error(`${host} resolves to a non-public address; an operator can allow it with OIDC_PRIVATE_HOSTS`);
  }
  return parsed;
}

/** fetch that never follows redirects: a 3xx is an error, so a vetted URL cannot hand the
 * request on to an unvetted one. */
export async function fetchNoRedirect(url: string, init: RequestInit = {}): Promise<Response> {
  const resp = await fetch(url, { ...init, redirect: "manual" });
  if (resp.type === "opaqueredirect" || (resp.status >= 300 && resp.status < 400)) {
    throw new Error(`Redirects are not followed (HTTP ${resp.status} from ${new URL(url).origin})`);
  }
  return resp;
}
