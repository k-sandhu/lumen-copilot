/**
 * Pure helpers for the spec 0006/0007 composer + context surfaces (#429/#432).
 * Kept out of component files so react-refresh sees component-only modules.
 */

/** A document pinned into the next answer's retrieval scope (spec 0007 #432). */
export interface PinnedDocument {
  id: string;
  name: string;
}

/** The active @-mention token at the END of the draft, or null (spec 0007). */
export function mentionQueryOf(draft: string): string | null {
  const match = /(?:^|\s)@([^\s@]*)$/.exec(draft);
  return match ? (match[1] ?? '') : null;
}

const ONE_DECIMAL = new Intl.NumberFormat('en-US', {
  minimumFractionDigits: 1,
  maximumFractionDigits: 1,
});
const INTEGER_FORMAT = new Intl.NumberFormat('en-US', {
  maximumFractionDigits: 0,
});

/** 12_345 → "12.3k"; 999 → "999" (the context meter's unit, spec 0007 AC-1). */
export function formatTokens(n: number): string {
  if (n >= 1_000_000) return `${ONE_DECIMAL.format(n / 1_000_000)}M`;
  if (n >= 1_000) return `${ONE_DECIMAL.format(n / 1_000)}k`;
  return INTEGER_FORMAT.format(n);
}
