import { request, type RequestOptions } from './client';

import type {
  TaskFilters,
  TaskListCreate,
  TaskListDetail,
  TaskListSummary,
  TaskPage,
  WorkTask,
  WorkTaskCreate,
  WorkTaskUpdate,
} from './types';

const root = '/task-lists';
const listPath = (listId: string) => `${root}/${encodeURIComponent(listId)}`;
const tasksPath = (listId: string) => `${listPath(listId)}/tasks`;
const taskPath = (listId: string, taskId: string) =>
  `${tasksPath(listId)}/${encodeURIComponent(taskId)}`;

function read<T>(path: string, signal?: AbortSignal) {
  return request<T>(path, { cache: 'no-store', signal });
}

function write<T>(path: string, options: RequestOptions) {
  return request<T>(path, { cache: 'no-store', ...options });
}

function pageParams(cursor: string | undefined) {
  const params = new URLSearchParams({ limit: '20' });
  if (cursor) params.set('cursor', cursor);
  return params;
}

export function listTaskLists(cursor: string | undefined, signal?: AbortSignal) {
  return read<TaskPage<TaskListSummary>>(`${root}?${pageParams(cursor)}`, signal);
}

export function createTaskList(json: TaskListCreate, signal?: AbortSignal) {
  return write<TaskListSummary>(root, { method: 'POST', json, signal });
}

export function getTaskList(listId: string, signal?: AbortSignal) {
  return read<TaskListDetail>(listPath(listId), signal);
}

export function inviteTaskMember(
  listId: string,
  email: string,
  version: number,
  signal?: AbortSignal,
) {
  return write<TaskListDetail>(`${listPath(listId)}/members`, {
    method: 'POST',
    json: { email, version },
    signal,
  });
}

export function removeTaskMember(
  listId: string,
  memberId: string,
  version: number,
  signal?: AbortSignal,
) {
  return write<TaskListDetail>(
    `${listPath(listId)}/members/${encodeURIComponent(memberId)}?version=${version}`,
    {
      method: 'DELETE',
      signal,
    },
  );
}

export function listWorkTasks(
  listId: string,
  cursor: string | undefined,
  filters: TaskFilters,
  signal?: AbortSignal,
) {
  const params = pageParams(cursor);
  params.set('mine', String(filters.mine));
  params.set('status', filters.status);
  return read<TaskPage<WorkTask>>(`${tasksPath(listId)}?${params}`, signal);
}

export function createWorkTask(listId: string, json: WorkTaskCreate, signal?: AbortSignal) {
  return write<WorkTask>(tasksPath(listId), { method: 'POST', json, signal });
}

export function getWorkTask(listId: string, taskId: string, signal?: AbortSignal) {
  return read<WorkTask>(taskPath(listId, taskId), signal);
}

export function updateWorkTask(
  listId: string,
  taskId: string,
  json: WorkTaskUpdate,
  signal?: AbortSignal,
) {
  return write<WorkTask>(taskPath(listId, taskId), { method: 'PATCH', json, signal });
}
