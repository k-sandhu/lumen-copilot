import { request } from './client';
import type { components } from './generated/schema';

type DatabaseSchemas = components['schemas'];

export type DatabaseCatalog = DatabaseSchemas['DatabaseCatalog'];
export type DatabaseDraft = DatabaseSchemas['DatabaseDraft'];
export type DatabasePage = DatabaseSchemas['DatabasePage'];
export type DatabaseParameters = DatabaseSchemas['DatabaseParameters'];
export type DatabaseQuery = DatabaseSchemas['DatabaseQuery'];
export type DatabaseQuestion = DatabaseSchemas['DatabaseQuestion'];
export type DatabaseSource = DatabaseSchemas['DatabaseSource'];
export type DatabaseView = DatabaseSchemas['DatabaseView'];

export function listDatabaseSources(signal: AbortSignal): Promise<DatabaseCatalog> {
  return request('/database/catalog', { cache: 'no-store', signal });
}

export function planDatabaseQuery(
  question: DatabaseQuestion,
  signal: AbortSignal,
): Promise<DatabaseDraft> {
  return request('/database/plan', { method: 'POST', json: question, cache: 'no-store', signal });
}

export function runDatabaseQuery(query: DatabaseQuery, signal: AbortSignal): Promise<DatabasePage> {
  return request('/database/query', { method: 'POST', json: query, cache: 'no-store', signal });
}
