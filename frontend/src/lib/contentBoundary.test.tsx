import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { renderHook, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { useAccountImage } from '@/api/useAccountImage';

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it('publishes only raster bytes for SVG account images and selected previews', async () => {
  const create = vi.fn((blob: Blob) => 'blob:' + blob.type);
  vi.stubGlobal(
    'URL',
    class extends URL {
      static createObjectURL = create;
      static revokeObjectURL = vi.fn();
    },
  );
  const svg = new File(['<svg/>'], 'avatar.svg', { type: 'image/svg+xml' });
  vi.stubGlobal(
    'fetch',
    vi.fn().mockResolvedValue({
      ok: true,
      headers: new Headers(),
      blob: async () => svg,
    }),
  );
  vi.stubGlobal(
    'Image',
    class {
      naturalWidth = 80;
      naturalHeight = 80;
      decode = vi.fn().mockResolvedValue(undefined);
    },
  );
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue({
    drawImage: vi.fn(),
  } as unknown as CanvasRenderingContext2D);
  vi.spyOn(HTMLCanvasElement.prototype, 'toBlob').mockImplementation((ready) =>
    ready(new Blob(['pixels'], { type: 'image/png' })),
  );
  const { result } = renderHook(() => useAccountImage('https://storage.test/avatar.svg'));
  await waitFor(() => expect(result.current).toBe('blob:image/png'));
  expect(create).toHaveBeenCalledTimes(1);
});

it.each(['nginx.fast.conf', '../deploy/kubernetes/v1/base/edge.nginx'])(
  'applies the same security policy at every cache location in %s',
  (path) => {
    const index = readFileSync(resolve('index.html'), 'utf8').replace(/\r\n/g, '\n');
    const boot = index.match(/<script id="lumen-appearance-boot">([\s\S]*?)<\/script>/)?.[1];
    expect(boot).toBeTruthy();
    const hash = createHash('sha256')
      .update(boot ?? '')
      .digest('base64');
    const edge = readFileSync(resolve(path), 'utf8');
    for (const rule of [
      "default-src 'self'",
      "script-src 'self' 'sha256-" + hash + "';",
      "img-src 'self' data: blob:;",
      "base-uri 'none'",
      "object-src 'none'",
      "frame-src 'none'",
      "frame-ancestors 'none'",
    ])
      expect(edge).toContain(rule);
    for (const header of [
      'Content-Security-Policy $lumen_csp',
      'X-Content-Type-Options nosniff',
      'Referrer-Policy no-referrer',
    ]) {
      const line = 'add_header ' + header + ' always;';
      expect(edge.split(line).length - 1).toBe(
        1 + (edge.match(/add_header Cache-Control/g)?.length ?? 0),
      );
    }
  },
);

it('keeps signed external images out of the DOM and drops the old image on account change', async () => {
  const fetchImage = vi
    .fn()
    .mockResolvedValue(new Response('fixture', { headers: { 'Content-Type': 'image/png' } }));
  vi.stubGlobal('fetch', fetchImage);
  const revoke = vi.fn();
  vi.stubGlobal(
    'URL',
    class extends URL {
      static createObjectURL = () => 'blob:account';
      static revokeObjectURL = revoke;
    },
  );
  const { result, rerender } = renderHook((url: string | null) => useAccountImage(url), {
    initialProps: 'https://storage.test/logo.png' as string | null,
  });
  expect(result.current).toBeNull();
  await waitFor(() => expect(result.current).toBe('blob:account'));
  expect(fetchImage).toHaveBeenCalledWith(
    'https://storage.test/logo.png',
    expect.objectContaining({
      credentials: 'omit',
      referrerPolicy: 'no-referrer',
      redirect: 'error',
    }),
  );
  rerender(null);
  expect(result.current).toBeNull();
  expect(revoke).toHaveBeenCalledWith('blob:account');
});
