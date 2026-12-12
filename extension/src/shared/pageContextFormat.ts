import type { ExtractedPageContext } from './types';

const SENSITIVE_QUERY_KEYS = new Set([
  'token',
  'access_token',
  'id_token',
  'refresh_token',
  'code',
  'state',
  'key',
  'api_key',
  'apikey',
  'secret',
  'client_secret',
  'auth',
  'authorization',
  'password',
  'passwd',
  'pwd',
  'session',
  'session_id',
  'sid',
  'sig',
  'signature',
  'jwt',
  'x-amz-signature',
  'x-amz-security-token',
  'x-amz-credential',
]);

/**
 * Strip fragments and sensitive query parameters from a tab URL before
 * displaying or sending it as ephemeral active-page context.
 */
export function sanitizePageUrl(rawUrl: string): string {
  try {
    const parsed = new URL(rawUrl);
    parsed.hash = '';
    parsed.username = '';
    parsed.password = '';
    const keysToDelete: string[] = [];
    parsed.searchParams.forEach((_value, key) => {
      const lower = key.toLowerCase();
      if (
        SENSITIVE_QUERY_KEYS.has(lower) ||
        lower.includes('token') ||
        lower.includes('secret') ||
        lower.includes('password') ||
        lower.includes('apikey') ||
        lower.includes('api_key')
      ) {
        keysToDelete.push(key);
      }
    });
    for (const key of keysToDelete) {
      parsed.searchParams.delete(key);
    }
    return parsed.toString();
  } catch {
    return '';
  }
}

/**
 * Format a user query combined with opt-in ephemeral active-page context.
 *
 * Explicitly labels the captured excerpt as ephemeral active-tab context
 * (Issue #1133 AC-2) so both the model and the user can distinguish it from
 * cited enterprise corpus passages.
 */
export function buildPromptWithPageContext(
  query: string,
  pageContext: ExtractedPageContext | null,
): string {
  const trimmedQuery = query.trim();
  if (!pageContext) {
    return trimmedQuery;
  }

  const lines: string[] = [
    '[Ephemeral Active Page Context — user-shared from current browser tab; not indexed in enterprise corpus]',
    `Title: ${pageContext.title || 'Untitled page'}`,
    `URL: ${sanitizePageUrl(pageContext.url)}`,
  ];

  if (pageContext.selectedText.trim().length > 0) {
    lines.push('Selected text:');
    lines.push(pageContext.selectedText.trim());
  }

  if (pageContext.text.trim().length > 0) {
    lines.push(
      pageContext.truncated
        ? 'Visible page excerpt (truncated to safety limit):'
        : 'Visible page excerpt:',
    );
    lines.push(pageContext.text.trim());
  }

  lines.push('[/Ephemeral Active Page Context]');
  lines.push('');
  lines.push(`User question: ${trimmedQuery}`);
  return lines.join('\n');
}
