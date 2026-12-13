// Encrypted, HTTP-only session cookies (JWE, A256GCM) keyed from SESSION_SECRET.
import { EncryptJWT, jwtDecrypt, type JWTPayload } from "jose";

export const SESSION_COOKIE = "llmfo_session";
export const LOGIN_COOKIE = "llmfo_login";

async function key(): Promise<Uint8Array> {
  const secret = process.env.SESSION_SECRET ?? "";
  if (secret.length < 32) {
    throw new Error("SESSION_SECRET must be set to at least 32 random characters");
  }
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(secret));
  return new Uint8Array(digest);
}

export async function seal(payload: JWTPayload, expiresAt: number): Promise<string> {
  return new EncryptJWT(payload)
    .setProtectedHeader({ alg: "dir", enc: "A256GCM" })
    .setIssuedAt()
    .setExpirationTime(expiresAt)
    .encrypt(await key());
}

export async function unseal<T extends JWTPayload>(token: string | undefined): Promise<T | null> {
  if (!token) return null;
  try {
    const { payload } = await jwtDecrypt(token, await key());
    return payload as T;
  } catch {
    return null;
  }
}

export interface Session extends JWTPayload {
  idToken: string;
  idTokenExp?: number; // seconds since the epoch
  signedInAt?: number;
  sub?: string;
  refreshToken?: string;
  issuer?: string;
  clientId?: string;
  email?: string;
  name?: string;
}

/** How long a session with a refresh token may last before signing in again (hours). */
export function sessionMaxSeconds(): number {
  const hours = Number(process.env.SESSION_MAX_HOURS ?? "12");
  return Math.max(1, Number.isFinite(hours) ? hours : 12) * 3600;
}

/** Seal a session into its cookie. With a refresh token the cookie outlives the ID
 * token (up to SESSION_MAX_HOURS from sign-in); without one it ends with it. */
export async function sessionCookie(session: Session, signedInAt: number): Promise<{ value: string; expires: Date }> {
  const idExp = session.idTokenExp ?? Math.floor(Date.now() / 1000) + 3600;
  const expires = session.refreshToken ? signedInAt + sessionMaxSeconds() : idExp;
  return { value: await seal({ ...session, signedInAt }, expires), expires: new Date(expires * 1000) };
}

export const cookieOptions = {
  httpOnly: true,
  secure: process.env.NODE_ENV === "production",
  sameSite: "lax" as const,
  path: "/",
};
