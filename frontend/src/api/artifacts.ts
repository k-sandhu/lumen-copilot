/**
 * Typed artifact calls — part of the api/ boundary (ADR-0004). The ONLY place the
 * SPA performs HTTP for the artifacts slice; features consume hooks built on
 * these, never `fetch`/`XMLHttpRequest` directly.
 *
 * Conforms to the FROZEN contract (contracts/openapi.yaml §artifacts, CC-B #208 /
 * panel #222):
 *   GET    /artifacts?session_id&produced_by&cursor&limit → ArtifactList
 *   GET    /artifacts/{id}                                 → Artifact
 *   DELETE /artifacts/{id}                                 → 204
 *   GET    /artifacts/{id}/content                         → 200 bytes | 302 presigned URL
 *
 * Artifacts are files an agent/run PRODUCED (the write_file tool #220, the code
 * sandbox #230/#231) — distinct from uploaded `documents`, and there is
 * deliberately no create endpoint (agents write through the backend service seam).
 *
 * Negative paths honored (spec 0004): a cross-tenant / non-owned / unknown id
 * surfaces as a typed 404 ApiError (INV-1/INV-2), never 403; a malformed id → 422
 * (INV-8); a missing/expired token → 401 (INV-4). The client surfaces the typed
 * Problem body so the UI branches on shape, not status text.
 */
import { request, ApiError, withRefreshRetry } from './client';
import { getApiBaseUrl } from './env';
import { getAccessToken } from './token';
import type { Artifact, ArtifactList, ArtifactListQuery, Problem } from './types';

function buildQuery(params: Record<string, string | number | undefined>): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== '') search.set(key, String(value));
  }
  const qs = search.toString();
  return qs ? `?${qs}` : '';
}

function joinApi(path: string): string {
  const base = getApiBaseUrl();
  const b = base.endsWith('/') ? base.slice(0, -1) : base;
  const p = path.startsWith('/') ? path : `/${path}`;
  return `${b}${p}`;
}

/** Coerce a parsed body into a Problem when it has the required shape. */
function problemFrom(value: unknown): Problem | undefined {
  if (typeof value !== 'object' || value === null) return undefined;
  const v = value as Record<string, unknown>;
  if (typeof v.title === 'string' && typeof v.status === 'number') return value as Problem;
  return undefined;
}

// --- List / get / delete ----------------------------------------------------

/** List the caller's produced artifacts, optionally filtered by session / origin. */
export function listArtifacts(
  query: ArtifactListQuery = {},
  signal?: AbortSignal,
): Promise<ArtifactList> {
  const qs = buildQuery({
    session_id: query.session_id,
    produced_by: query.produced_by,
    cursor: query.cursor,
    limit: query.limit,
  });
  return request<ArtifactList>(`/artifacts${qs}`, { signal });
}

/** Get one artifact's metadata; a non-owned / cross-tenant / unknown id → 404. */
export function getArtifact(id: string, signal?: AbortSignal): Promise<Artifact> {
  return request<Artifact>(`/artifacts/${encodeURIComponent(id)}`, { signal, cache: 'no-store' });
}

/** Delete an artifact (stored object + row); a non-owned / unknown id → 404 (204 on success). */
export function deleteArtifact(id: string): Promise<void> {
  return request<void>(`/artifacts/${id}`, { method: 'DELETE' });
}

// --- Content (download / preview) -------------------------------------------

/** Authorized artifact bytes for a caller-owned preview or download. */
export type ArtifactContent = Blob;

/**
 * Fetch artifact bytes with the bearer token and follow the API's optional
 * presigned storage redirect. The consumer owns any object URL it creates.
 */
export async function fetchArtifactContent(
  artifactId: string,
  signal?: AbortSignal,
): Promise<ArtifactContent> {
  const url = joinApi(`/artifacts/${artifactId}/content`);
  return withRefreshRetry(async () => {
    const headers = new Headers({ Accept: 'application/octet-stream, application/problem+json' });
    const token = getAccessToken();
    if (token) headers.set('Authorization', `Bearer ${token}`);

    let response: Response;
    try {
      // credentials:'include' lets the refresh cookie ride along, but the actual
      // authorization is the bearer header above; redirect:'follow' transparently
      // chases the contract's optional 302 → presigned URL.
      response = await fetch(url, {
        method: 'GET',
        credentials: 'include',
        redirect: 'follow',
        headers,
        signal,
      });
    } catch (cause) {
      throw new ApiError(cause instanceof Error ? cause.message : 'Network request failed', 0);
    }

    if (!response.ok) {
      let problem: Problem | undefined;
      try {
        problem = problemFrom(await response.json());
      } catch {
        /* non-JSON body */
      }
      throw new ApiError(
        `Content request for ${artifactId} failed with ${response.status}`,
        response.status,
        problem,
      );
    }

    return response.blob();
  });
}
