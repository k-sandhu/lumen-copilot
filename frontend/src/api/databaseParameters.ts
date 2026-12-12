import type { DatabaseParameters } from './database';

const parameterName = /^[a-z_][a-z0-9_]{0,39}$/;

export function parseDatabaseParameters(text: string): DatabaseParameters {
  let value: unknown;
  try {
    value = JSON.parse(text);
  } catch {
    throw new Error('Enter valid JSON for parameters.');
  }
  if (value === null || typeof value !== 'object' || Array.isArray(value)) {
    throw new Error('Enter parameters as a JSON object.');
  }
  const entries = Object.entries(value) as Array<[string, unknown]>;
  if (entries.length > 8) throw new Error('Use up to eight parameters.');
  const parameters: Array<[string, string | number | boolean]> = [];
  for (const [name, item] of entries) {
    if (!parameterName.test(name)) throw new Error('Use lowercase parameter names.');
    if (
      typeof item === 'string' &&
      new TextEncoder().encode(item).length <= 4096 &&
      !item.includes('\0')
    ) {
      parameters.push([name, item]);
    } else if (
      typeof item === 'boolean' ||
      (typeof item === 'number' && Number.isSafeInteger(item))
    ) {
      parameters.push([name, item]);
    } else {
      throw new Error('Use strings, exact integers, or booleans for parameters.');
    }
  }
  return Object.fromEntries(parameters);
}
