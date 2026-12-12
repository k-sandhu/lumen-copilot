import { useEffect, useState } from 'react';

const MAX_BYTES = 1024 * 1024;

// Decode SVG only in image mode. Publish a bounded raster, never the uploaded
// SVG as a navigable object URL on the application origin.
async function rasterize(svg: Blob): Promise<Blob> {
  const image = new Image();
  image.src = await new Promise<string>((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(new Error('Unreadable image'));
    reader.onload = () => resolve(String(reader.result));
    reader.readAsDataURL(svg);
  });
  await image.decode();
  const canvas = document.createElement('canvas');
  const ratio = Math.min(1, 1024 / Math.max(1, image.naturalWidth, image.naturalHeight));
  canvas.width = Math.max(1, Math.round(image.naturalWidth * ratio));
  canvas.height = Math.max(1, Math.round(image.naturalHeight * ratio));
  const context = canvas.getContext('2d');
  if (!context) throw new Error('Image preview unavailable');
  context.drawImage(image, 0, 0, canvas.width, canvas.height);
  return new Promise((resolve, reject) => {
    canvas.toBlob(
      (png) => (png ? resolve(png) : reject(new Error('Cannot encode picture'))),
      'image/png',
    );
  });
}

async function loadSignedImage(url: string, signal: AbortSignal): Promise<Blob | null> {
  const parsed = new URL(url);
  if (!['https:', 'http:'].includes(parsed.protocol)) return null;
  const response = await fetch(url, {
    signal,
    credentials: 'omit',
    cache: 'no-store',
    redirect: 'error',
    referrerPolicy: 'no-referrer',
  });
  if (!response.ok || Number(response.headers.get('content-length')) > MAX_BYTES) return null;
  return response.blob();
}

/** For authenticated branding URLs and the upload pickers only. */
export function useAccountImage(source: string | File | null): string | null {
  const [image, setImage] = useState<{ source: string | File; url: string } | null>(null);
  const local =
    typeof source === 'string' &&
    source.startsWith('/') &&
    !source.startsWith('//') &&
    !source.includes('\\');
  useEffect(() => {
    if (!source || local) return;
    const controller = new AbortController();
    let objectUrl: string | undefined;
    async function load(input: string | File) {
      const blob =
        typeof input === 'string' ? await loadSignedImage(input, controller.signal) : input;
      if (!blob || controller.signal.aborted || blob.size > MAX_BYTES) return;
      const type = blob.type.split(';')[0]?.trim().toLowerCase();
      if (type !== 'image/png' && type !== 'image/jpeg' && type !== 'image/svg+xml') return;
      const safe = type === 'image/svg+xml' ? await rasterize(blob) : blob;
      if (controller.signal.aborted) return;
      objectUrl = URL.createObjectURL(safe);
      setImage({ source: input, url: objectUrl });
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
