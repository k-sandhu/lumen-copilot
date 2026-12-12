import { request } from './client';
import type { components } from './generated/schema';

type DatabaseSchemas = components['schemas'];

export type ChatSqlRun = DatabaseSchemas['ChatSqlRun'];
export type ChatSqlResult = DatabaseSchemas['ChatSqlResult'];
export type ChatSqlOpen = DatabaseSchemas['ChatSqlOpen'];
export type ChatSqlCell = DatabaseSchemas['ChatSqlCell'];
export type DatabaseCatalog = DatabaseSchemas['DatabaseCatalog'];
export type DatabaseCancel = DatabaseSchemas['DatabaseCancel'];
export type DatabaseCancellation = DatabaseSchemas['DatabaseCancellation'];
export type DatabaseControl = DatabaseSchemas['DatabaseControl'];
export type DatabaseControlChange = DatabaseSchemas['DatabaseControlChange'];
export type DatabaseControls = DatabaseSchemas['DatabaseControls'];
export type DatabaseDraft = DatabaseSchemas['DatabaseDraft'];
export type DatabasePage = DatabaseSchemas['DatabasePage'];
export type DatabaseParameters = DatabaseSchemas['DatabaseParameters'];
export type DatabaseQuery = DatabaseSchemas['DatabaseQuery'];
export type DatabaseQuestion = DatabaseSchemas['DatabaseQuestion'];
export type DatabaseSource = DatabaseSchemas['DatabaseSource'];
export type DatabaseView = DatabaseSchemas['DatabaseView'];

const privateTurn = {
  method: 'POST',
  cache: 'no-store',
  noAuthRetry: true,
  redirect: 'error',
} as const;

export function planGovernedSql(
  json: DatabaseQuestion,
  signal: AbortSignal,
): Promise<DatabaseDraft> {
  return request('/database/chat/plan', { ...privateTurn, json, signal });
}

export function executeGovernedSql(json: ChatSqlRun, signal: AbortSignal): Promise<ChatSqlResult> {
  return request('/database/chat/run', { ...privateTurn, json, signal });
}

export function openGovernedCell(json: ChatSqlOpen, signal: AbortSignal): Promise<ChatSqlCell> {
  return request('/database/chat/cell', { ...privateTurn, json, signal });
}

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

export function cancelDatabaseQuery(
  command: DatabaseCancel,
  signal: AbortSignal,
): Promise<DatabaseCancellation> {
  return request('/database/cancel', { method: 'POST', json: command, cache: 'no-store', signal });
}

export function listDatabaseControls(signal: AbortSignal): Promise<DatabaseControls> {
  return request('/database/controls', { cache: 'no-store', signal });
}

export function changeDatabaseControl(
  change: DatabaseControlChange,
  signal: AbortSignal,
): Promise<DatabaseControl> {
  return request('/database/controls', {
    method: 'PATCH',
    json: change,
    cache: 'no-store',
    signal,
  });
}
