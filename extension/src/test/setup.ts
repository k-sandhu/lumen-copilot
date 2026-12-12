import '@testing-library/jest-dom/vitest';
import { createHash, randomFillSync } from 'node:crypto';

if (typeof globalThis.crypto === 'undefined' || !globalThis.crypto.subtle) {
  const existing = globalThis.crypto;
  Object.defineProperty(globalThis, 'crypto', {
    configurable: true,
    value: {
      getRandomValues<T extends ArrayBufferView | null>(array: T): T {
        if (existing?.getRandomValues) {
          return existing.getRandomValues(array);
        }
        if (array) {
          randomFillSync(new Uint8Array(array.buffer, array.byteOffset, array.byteLength));
        }
        return array;
      },
      subtle: {
        async digest(algorithm: AlgorithmIdentifier, data: BufferSource): Promise<ArrayBuffer> {
          const name = typeof algorithm === 'string' ? algorithm : algorithm.name;
          const normalized = name.toLowerCase().replace('-', '');
          const bytes =
            data instanceof ArrayBuffer
              ? new Uint8Array(data)
              : new Uint8Array(data.buffer, data.byteOffset, data.byteLength);
          const digest = createHash(normalized).update(bytes).digest();
          return digest.buffer.slice(digest.byteOffset, digest.byteOffset + digest.byteLength);
        },
      },
    },
  });
}
