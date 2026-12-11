# Development stack: file watching and backend cold start

Issue #845. The default `docker compose up` stack (ADR-0005) bind-mounts source
for hot reload. Two costs made it slow on a Windows/OneDrive checkout; this page
records the fixes and the knobs. For a stack with no watchers at all, use the
[fast local Docker mode](fast-local-docker.md).

## Measured symptoms (2026-09-30)

- **Frontend.** Vite polled the `./frontend` bind mount every 100 ms (chokidar's
  default). One `stat` on that mount costs ~5.7 ms, and about 540 files are
  watched, so one pass took ~3 s against a 100 ms interval. Vite sat at
  60-300% CPU, every module took ~1.7-2 s, and a page load (129 modules) took
  6.4 s.
- **Backend.** The image shipped no `.pyc` files (`uv pip install` without
  bytecode compilation, plus `PYTHONDONTWRITEBYTECODE=1`), so `import litellm`
  took 15-20 s. The gateway imports LiteLLM lazily inside async handlers, so the
  first model call after a start blocked the event loop: login took 130 s and
  `/health` timed out.

## What the stack does now

### Vite file watching (`frontend/vite.watch.ts`)

| Variable | Default | Effect |
|---|---|---|
| `VITE_USE_POLLING` | `true` | `false` uses native file events. Set it when the source is on a native Linux filesystem (Linux host, WSL2 ext4) or when running `pnpm dev` on the host. |
| `VITE_POLL_INTERVAL` | `1000` | Poll period in ms; binary files poll at 3x. Raise it on a very slow mount. |

`dist/`, `node_modules/`, `test-results/`, `playwright-report/` and `coverage/`
are never watched. Values come from the process environment (compose passes
`.env` through `env_file`) and otherwise from a `.env` file; an invalid value
stops the dev server with a message naming the variable. Chokidar's own
`CHOKIDAR_USEPOLLING` / `CHOKIDAR_INTERVAL`, if set, override both.

A 1 s interval means a saved file can take up to about a second to reach the
browser. In exchange, polling costs about a tenth of what it did. Restart the
frontend container after changing these values:
`docker compose up -d frontend`.

### Backend image and startup

- `backend/Dockerfile` installs exactly the versions in `backend/uv.lock`, the
  same set CI tests with `uv sync --locked` (#946). It does not resolve
  dependencies again at build time. It runs `uv export --locked`, without the
  project itself, then `uv pip install --require-hashes`.
  - The image used to re-resolve dependencies at build time from
    `pyproject.toml`, against whatever PyPI served that day. On 2026-12-11 that
    pulled kombu 5.7.0. kombu 5.7.0 refuses the pinned redis-py 5.2.1, so the
    worker crash-looped and finishing an upload returned 500.
  - A build now fails with a lockfile error if `pyproject.toml` changes without
    a re-lock. Run `uv lock` in `backend/` and commit both files.
- The same install uses `--compile-bytecode`, so
  site-packages ships `.pyc` files. `PYTHONDONTWRITEBYTECODE=1` stays: it only
  stops runtime writes, such as `__pycache__` directories in the `./backend`
  bind mount. The worker, media-worker and beat services build from the same
  Dockerfile and get the same bytecode.
- The image sets `LITELLM_LOCAL_MODEL_COST_MAP=True`. Without it, LiteLLM fetches
  its model cost and context-window map from GitHub on every import (5 s timeout,
  then the bundled copy). With it, LiteLLM uses the map bundled with the pinned
  version: no network access on import, and the map changes only when the pin
  does. A model missing from the bundled map gets the configured fallback context
  window (`CONTEXT_FALLBACK_MAX_INPUT_TOKENS`), the same as an unknown model
  today. Set `LITELLM_LOCAL_MODEL_COST_MAP=False` in `.env` to fetch the live map.
- The API lifespan imports LiteLLM in a worker thread before it serves traffic
  (`app/llm/warmup.py`), and before the embedding preflight, which also calls the
  gateway. Request handlers then find LiteLLM already in `sys.modules`. Startup
  waits at most `LLM_WARMUP_TIMEOUT_SECONDS` (default 60). After that it carries
  on, and the import finishes in the background. A failed import is logged as
  `startup.llm_warmup_failed` and never stops the API from booting; the gateway's
  lazy import reports the real error on first use. Set the timeout to `0` to turn
  the warm-up off. The offline test suite does this in `tests/conftest.py`.

## Verifying

After a change to `backend/Dockerfile`, `backend/pyproject.toml` or
`backend/uv.lock`, rebuild:

```powershell
docker compose build backend
# Installed versions match the lock (expect kombu 5.6.2 while uv.lock pins it):
docker compose run --rm --no-deps --entrypoint python backend -c "import importlib.metadata as m; print(m.version('kombu'), m.version('redis'))"
# The worker's broker transport imports:
docker compose run --rm --no-deps --entrypoint python backend -c "import kombu.transport.redis"
# Bytecode present in site-packages (expect a count well above zero):
docker compose run --rm --no-deps --entrypoint sh backend -c "find /usr/local/lib/python3.12/site-packages/litellm -name '*.pyc' | wc -l"
# Import time with compiled bytecode and the bundled cost map:
docker compose run --rm --no-deps --entrypoint python backend -X importtime -c "import litellm" 2>&1 | tail -1
docker compose up -d backend
docker compose logs backend | Select-String "startup.llm_warmup"
```

The log should show `startup.llm_warmup_done` with the import time in seconds,
followed by the startup lines. For the frontend, after `docker compose up -d
frontend`, `docker stats` should show the Vite container's CPU mostly idle when
no files are changing.
