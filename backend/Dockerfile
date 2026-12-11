# Lumen Copilot backend image (ADR-0003 / ADR-0005).
# Pinned base (no :latest per AGENTS.md §3). Deps installed into the SYSTEM
# environment so the compose `./backend:/app` bind-mount does not shadow them.
FROM python:3.12-slim-bookworm

# Worker media runtime (spec 0008 / ADR-0023).  A versioned static image keeps
# FFmpeg/ffprobe identical across local, CI, and production without an unpinned
# apt resolution. Only the two binaries cross into the application image.
COPY --from=mwader/static-ffmpeg:7.1.1 /ffmpeg /usr/local/bin/ffmpeg
COPY --from=mwader/static-ffmpeg:7.1.1 /ffprobe /usr/local/bin/ffprobe

# Faster, quieter Python in a container.
# PYTHONDONTWRITEBYTECODE only stops RUNTIME .pyc writes (e.g. into the
# ./backend bind mount); the dependencies' bytecode is compiled at build time
# below (#845), so imports never recompile from source on a cold start.
# LITELLM_LOCAL_MODEL_COST_MAP (#845): LiteLLM otherwise fetches its model
# cost/context-window map from GitHub on import (5 s timeout, then the bundled
# copy). Use the copy bundled with the pinned LiteLLM: no network on import, and
# the map stays pinned with the dependency. Override with =False in .env.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    UV_PROJECT_ENVIRONMENT=/tmp/lumen-dev-venv \
    LITELLM_LOCAL_MODEL_COST_MAP=True

# uv: fast resolver/installer. Pinned copy from the official distroless image.
COPY --from=ghcr.io/astral-sh/uv:0.5.11 /uv /bin/uv-real
COPY --from=ghcr.io/astral-sh/uv:0.5.11 /uvx /bin/uvx

COPY docker-uv.py /bin/uv
RUN chmod +x /bin/uv

WORKDIR /app

# Install EXACTLY the dependency set in uv.lock (#946), the same set CI tests
# with `uv sync --locked`. Never re-resolve here: a build-time resolve picks up
# whatever PyPI serves that day (kombu 5.7.0 on 2026-12-11, which refuses the
# pinned redis-py 5.2.1 and crash-loops the worker).
#   --locked           fail the build if pyproject.toml drifted from uv.lock
#                      (re-lock with `uv lock` and commit both).
#   --no-emit-project  runtime deps only; the app source is COPY'd below and
#                      runs from WORKDIR. No extras, so the dev extra stays out.
#   --require-hashes   every wheel/sdist must match the hash recorded in the lock.
# Deps go into the image's site-packages with `--system` (NOT a .venv under
# /app), so the compose bind-mount of source over /app keeps them reachable.
# This layer is cached until pyproject.toml or uv.lock changes.
# --compile-bytecode (#845): write site-packages .pyc at build time. Without it
# the image ships no bytecode and every cold start recompiles from source
# (`import litellm` alone took 15-20 s), which stalled the first request.
COPY pyproject.toml uv.lock README.md ./
RUN uv export --locked --no-emit-project --format requirements-txt --output-file /tmp/requirements.txt \
 && uv pip install --system --no-cache --compile-bytecode --require-hashes --requirement /tmp/requirements.txt

# Copy the application source. In compose this is overlaid by the bind-mount;
# baked in for non-mounted (e.g. CI/prod) use of the same image (WORKDIR /app is
# on sys.path, so `app.main:app` resolves without installing the app as a wheel).
COPY . .

EXPOSE 8000

# Entrypoint: apply migrations (idempotent), then serve. --reload for the
# local dev inner loop; production overrides the command without --reload.
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh
ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
# --no-access-log: uvicorn's access logger writes the FULL request path incl.
# query strings — the OAuth callback carries `state`/`code` there (ADR-0019 §1),
# so the default logger would leak authorization codes into stdout. Request
# telemetry stays on the app's structlog middleware, which never logs queries.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--reload", "--no-access-log"]
