import { defineConfig, devices } from '@playwright/test';

const port = '43150';
const baseURL = `http://127.0.0.1:${port}`;

export default defineConfig({
  testDir: './tests/e2e',
  testMatch: 'journey-benchmark.spec.ts',
  outputDir: './test-results/journeys',
  workers: 1,
  retries: 0,
  timeout: 90_000,
  reporter: 'list',
  use: { ...devices['Desktop Chrome'], baseURL, trace: 'off' },
  webServer: {
    command: `pnpm exec vite --host 127.0.0.1 --port ${port} --strictPort`,
    url: baseURL,
    reuseExistingServer: false,
    timeout: 45_000,
    env: {
      VITE_API_BASE_URL: '/api',
      VITE_WS_BASE_URL: '/ws',
      VITE_PROXY_TARGET: 'http://127.0.0.1:1',
      VITE_ENABLE_DEV_PAGES: 'false',
    },
  },
});
