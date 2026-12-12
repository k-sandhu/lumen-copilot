export interface DatabaseScope {
  connection: string;
  view: string;
}

const alias = /^[a-z][a-z0-9_]{0,47}$/;

export function databaseEditorPath(connection: string, view?: string) {
  const params = new URLSearchParams({ connection });
  if (view) params.set('view', view);
  return `/databases?${params.toString()}`;
}

export function readDatabaseScope(params: URLSearchParams): DatabaseScope | undefined {
  if (!params.has('connection') && !params.has('view')) return undefined;
  const connection = params.get('connection') ?? '';
  const view = params.get('view') ?? '';
  if (!alias.test(connection) || (params.has('view') && !alias.test(view))) {
    return { connection: '', view: '' };
  }
  return { connection, view };
}
