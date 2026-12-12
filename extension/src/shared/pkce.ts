/**
 * RFC 7636 PKCE (S256) utilities using the standard Web Crypto API.
 *
 * Compatible with Lumen Copilot's `/api/v1/auth/native/authorize` and
 * `/api/v1/auth/native/token` (`code_challenge_method: "S256"`, verifier 43–128 chars).
 */

export interface PkcePair {
  readonly codeVerifier: string;
  readonly codeChallenge: string;
  readonly codeChallengeMethod: 'S256';
  readonly state: string;
}

export function toBase64Url(bytes: Uint8Array): string {
  let binary = '';
  for (let i = 0; i < bytes.length; i += 1) {
    binary += String.fromCharCode(bytes[i] ?? 0);
  }
  return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/g, '');
}

export function generateRandomBase64Url(byteLength: number): string {
  const bytes = new Uint8Array(byteLength);
  crypto.getRandomValues(bytes);
  return toBase64Url(bytes);
}

/** Compute RFC 7636 S256 code_challenge = BASE64URL(SHA256(ASCII(code_verifier))). */
export async function computeS256Challenge(codeVerifier: string): Promise<string> {
  if (codeVerifier.length < 43 || codeVerifier.length > 128) {
    throw new Error('PKCE code_verifier length must be between 43 and 128 characters.');
  }
  const encoded = new TextEncoder().encode(codeVerifier);
  const digest = await crypto.subtle.digest('SHA-256', encoded);
  return toBase64Url(new Uint8Array(digest));
}

/** Generate a fresh PKCE verifier, S256 challenge, and CSRF state token. */
export async function generatePkcePair(): Promise<PkcePair> {
  // 48 random bytes -> 64 base64url chars (comfortably inside RFC 7636 43..128 range)
  const codeVerifier = generateRandomBase64Url(48);
  const codeChallenge = await computeS256Challenge(codeVerifier);
  const state = generateRandomBase64Url(24);
  return {
    codeVerifier,
    codeChallenge,
    codeChallengeMethod: 'S256',
    state,
  };
}

/** Generate a stable opaque device identifier for native token binding. */
export function generateDeviceId(): string {
  return `ext-${generateRandomBase64Url(18)}`;
}
