import { useEffect, useState } from 'react';

const MAX_BYTES = 1024 * 1024;

/** Only for administrator and profile image URLs returned by the authenticated API. */
export function useAccountImage(source: string | null): string | null {
  const [image, setImage] = useState<{ source: string; url: string } | null>(null);
  const local = source?.startsWith('/') && !source.startsWith('//') && !source.includes('\\');
  useEffect(() => {
    if (!source || local) return;
    const controller = new AbortController();
    let objectUrl: string | undefined;
    async function load(url: string) {
      const parsed = new URL(url);
      if (!['https:', 'http:'].includes(parsed.protocol)) return;
      const response = await fetch(url, {
        signal: controller.signal,
        credentials: 'omit',
        cache: 'no-store',
        redirect: 'error',
        referrerPolicy: 'no-referrer',
      });
      if (!response.ok || Number(response.headers.get('content-length')) > MAX_BYTES) return;
      const blob = await response.blob();
      if (
        controller.signal.aborted ||
        blob.size > MAX_BYTES ||
        !['image/png', 'image/jpeg', 'image/svg+xml'].includes(blob.type.split(';')[0] ?? '')
      )
        return;
      objectUrl = URL.createObjectURL(blob);
      setImage({ source: url, url: objectUrl });
    }
    void load(source).catch(() => {
      // Expired or unavailable media falls back to initials or the default mark.
    });
    return () => {
      controller.abort();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [source, local]);

  if (local) return source;
  return source && image?.source === source ? image.url : null;
}
