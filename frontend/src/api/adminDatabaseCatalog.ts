import { request } from './client';
import type { components } from './generated/schema';

type Schemas = components['schemas'];
export type DatabaseConnectionPolicy = Schemas['AdminDatabasePolicy'];
export type CatalogSource = Schemas['AdminDatabaseSource'];
export type CatalogSourcePage = Schemas['AdminDatabaseSourcePage'];
export type CatalogSourceDetail = Schemas['AdminDatabaseSourceDetail'];
export type CatalogSourceCreate = Schemas['AdminDatabaseSourceCreate'];
export type CatalogSourceUpdate = Schemas['AdminDatabaseSourceUpdate'];
export type CatalogConnectionInput = Schemas['AdminDatabaseConnectionInput'];
export type CatalogView = Schemas['AdminDatabaseView'];
export type CatalogViewInput = Schemas['AdminDatabaseViewInput'];
export type CatalogFieldInput = Schemas['AdminDatabaseFieldInput'];
export type CatalogFieldPolicy = Schemas['AdminDatabaseFieldPolicy'];
export type CatalogGrant = Schemas['AdminDatabaseGrant'];
export type CatalogExampleInput = Schemas['AdminDatabaseExampleInput'];

const base = '/admin/database-catalog';
const sources = `${base}/sources`;

function sourcePath(id: string): string {
  return `${sources}/${encodeURIComponent(id)}`;
}

function viewPath(id: string, alias: string): string {
  return `${sourcePath(id)}/views/${encodeURIComponent(alias)}`;
}

export function listConnectionPolicies(
  signal: AbortSignal,
): Promise<Schemas['AdminDatabasePolicies']> {
  return request(`${base}/policies`, { cache: 'no-store', signal });
}

export function listCatalogSources(
  cursor: string | undefined,
  signal: AbortSignal,
): Promise<CatalogSourcePage> {
  const query = cursor ? `?cursor=${encodeURIComponent(cursor)}` : '';
  return request(sources + query, { cache: 'no-store', signal });
}

export function getCatalogSource(id: string, signal: AbortSignal): Promise<CatalogSourceDetail> {
  return request(sourcePath(id), { cache: 'no-store', signal });
}

export function registerCatalogSource(
  json: CatalogSourceCreate,
  signal: AbortSignal,
): Promise<CatalogSourceDetail> {
  return request(sources, { method: 'POST', json, cache: 'no-store', signal });
}

export function updateCatalogSource(
  id: string,
  json: CatalogSourceUpdate,
  signal: AbortSignal,
): Promise<CatalogSourceDetail> {
  return request(sourcePath(id), { method: 'PATCH', json, cache: 'no-store', signal });
}

export function changeCatalogSourceState(
  id: string,
  next: 'validate' | 'disable',
  revision: number,
  signal: AbortSignal,
): Promise<CatalogSourceDetail> {
  return request(`${sourcePath(id)}/${next}`, {
    method: 'POST',
    json: { revision },
    cache: 'no-store',
    signal,
  });
}

export function saveCatalogView(
  id: string,
  alias: string,
  json: CatalogViewInput,
  signal: AbortSignal,
): Promise<CatalogSourceDetail> {
  return request(viewPath(id, alias), { method: 'PUT', json, cache: 'no-store', signal });
}

export function verifyCatalogExample(
  id: string,
  alias: string,
  json: CatalogExampleInput,
  signal: AbortSignal,
): Promise<CatalogSourceDetail> {
  return request(`${viewPath(id, alias)}/examples/verify`, {
    method: 'POST',
    json,
    cache: 'no-store',
    signal,
  });
}
