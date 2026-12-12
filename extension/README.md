# Lumen Copilot Browser Extension (`extension/`)

Manifest V3 browser extension & native **Side Panel** for **Chrome, Edge, and Arc** (tracking issue [#1133](https://github.com/k-sandhu/lumen-copilot/issues/1133)).

Enables knowledge workers to ask questions over their active web tab combined with their organization's permissioned Lumen Copilot knowledge base, and run instant cited enterprise corpus searches without leaving their working app (Google Docs, Jira, Salesforce, GitHub, etc.).

---

## Architecture

```text
extension/
├── manifest.json                         # Manifest V3 (least-privilege; zero <all_urls> scraping)
├── sidepanel.html                        # Side Panel HTML entrypoint
├── public/
│   ├── icons/                            # PNG icons (16, 32, 48, 128)
│   └── managed_schema.json               # Enterprise MDM policy schema (chrome.storage.managed)
├── src/
│   ├── shared/
│   │   ├── types.ts                      # Wire shapes matching contracts/openapi.yaml & WS schema
│   │   ├── origin.ts                     # Strict HTTPS origin validation (ADR-0045 §3.1)
│   │   ├── pkce.ts                       # RFC 7636 PKCE S256 verifier/challenge & state
│   │   ├── policy.ts                     # Monotonic MDM + tenant admin policy resolution
│   │   ├── storage.ts                    # Extension-isolated storage (session + local)
│   │   ├── authClient.ts                 # /api/v1/auth/native/* PKCE client & single-flight refresh
│   │   ├── apiClient.ts                  # /api/v1/search, /api/v1/chat/*, /ws/chat/{stream_id}
│   │   └── pageContextFormat.ts          # URL query scrubbing & ephemeral page-context framing
│   ├── content/
│   │   ├── extractorCore.ts              # Safe DOM extraction (password/hidden/secret scrubbing)
│   │   └── pageExtractor.ts              # On-demand IIFE script (injected only on user action)
│   ├── background/
│   │   ├── serviceWorkerCore.ts          # Context menus, shortcuts, PKCE auth, policy-gated capture
│   │   └── serviceWorker.ts              # MV3 service worker wiring
│   └── sidepanel/
│       ├── SidePanelApp.tsx              # Craft-First Operate-mode shell & tab navigation
│       ├── bridge.ts                     # Runtime messaging & API client facade
│       ├── sidepanel.css                 # Lumen design tokens (light/dark, 1px borders, tabular-nums)
│       └── components/
│           ├── AskPanel.tsx              # Ask Page + Corpus with opt-in ephemeral context & streaming
│           ├── QuickSearchPanel.tsx      # Instant cited corpus search + keyboard navigation
│           └── SettingsPanel.tsx         # Server URL, PKCE sign-in/out, policy status, clear state
```

---

## Security & Privacy Invariants

1. **Least-privilege Manifest V3 permissions (AC-1 / AC-N):**
   - Uses `sidePanel`, `activeTab`, `scripting`, `storage`, `contextMenus`, and `identity`.
   - **Zero `<all_urls>` host permissions** and **zero persistent `content_scripts`** — background tabs are never scraped.
   - Runtime host access is requested strictly for the user's configured Lumen server origin via `optional_host_permissions`.
2. **Strict CSP & origin discipline (AC-N):**
   - Extension CSP pins `script-src 'self'`, `object-src 'none'`, `frame-ancestors 'none'`, `base-uri 'none'`.
   - Server URLs require `https://` by default; `http://localhost` / `http://127.0.0.1` / `http://[::1]` is allowed only when explicitly opted into for local dev (and not blocked by enterprise policy).
   - Every `fetch()` sets `credentials: 'omit'` — browser cookies and credentials from other tabs are never read or forwarded.
3. **Opt-in, clearly labeled ephemeral active-page context (AC-2):**
   - Active-page context capture is **OFF by default** and runs strictly on explicit user gesture.
   - `extractorCore.ts` strips `<input>`, `<textarea>`, `<select>`, `<input type="password">`, `<input type="hidden">`, `<script>`, `<style>`, `<iframe>`, `[hidden]`, `[aria-hidden="true"]`, `[data-lumen-ignore]`, and `display:none`/`visibility:hidden` elements, scrubs JWTs/Bearer tokens/API keys/PEM private keys, sanitizes sensitive URL query parameters, and truncates to a hard character cap (12,000 chars body / 4,000 chars selection).
   - Never accesses `document.cookie`, `localStorage`, or `sessionStorage`.
   - Attached context is visibly labeled as ephemeral in both the UI and the chat payload.
4. **Enterprise & tenant policy enforcement (`INV-4`, `INV-6`):**
   - Honors Chrome/Edge managed browser policies (`managed_schema.json`: `DisablePageContextCapture`, `ServerUrl`, `AllowLocalDev`) and server-signaled tenant policy (`X-Lumen-Extension-Page-Context: disabled` / `extension_page_context_enabled: false`).
   - Policy tightening is monotonic: if either MDM or tenant policy disables page-context capture, extraction fails closed (`403 page_context_disabled`) and the UI toggle is locked off.

---

## Wire Protocol Alignment

Speaks the existing Lumen Copilot REST + WebSocket + native PKCE auth contract (`contracts/openapi.yaml`, `contracts/websocket-envelopes.schema.json`):

- **Auth:** `POST /api/v1/auth/native/authorize`, `POST /api/v1/auth/native/token` (PKCE `authorization_code` + local-dev `password`), `POST /api/v1/auth/native/refresh` (single-flight rotation), `POST /api/v1/auth/native/logout`, `GET /api/v1/auth/me`.
- **Search:** `GET /api/v1/search?q=...&limit=...&source=...` (permission-trimmed results, `hidden_count`, optional cited `direct_answer`).
- **Chat:** `POST /api/v1/chat/sessions`, `POST /api/v1/chat/sessions/{id}/messages` (`202` + `stream_id`), `POST /api/v1/chat/streams/{stream_id}/cancel`, and `WS /ws/chat/{stream_id}?access_token=...` (`start` / `delta` / `event:citation` / `event:web_citation` / `event:answer_retract` / `done` / `cancelled` / `error`).

---

## Development, Testing & Loading Unpacked

Run inside `extension/`:

```bash
pnpm install
pnpm typecheck
pnpm exec vitest run --pool=vmThreads --minWorkers=1 --maxWorkers=2
pnpm build
```

To load in Chrome, Edge, or Arc:
1. Open `chrome://extensions` (or `edge://extensions`).
2. Enable **Developer mode**.
3. Click **Load unpacked** and select `extension/dist`.
4. Press `Ctrl+Shift+L` (`Command+Shift+L` on macOS) or click the Lumen Copilot toolbar icon to open the Side Panel.
