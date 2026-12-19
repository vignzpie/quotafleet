# syntax=docker/dockerfile:1
# usage-poller hub: dashboard + API (`usage-poller serve`) and a background poll loop.
# Includes node and a pinned ccusage (from package-lock.json) for the claude_code / ccusage_agent sources.
#
#   docker build -t usage-poller .
#   docker compose up -d          # see compose.yaml and docs/deploy.md

ARG PYTHON_VERSION=3.12
ARG NODE_VERSION=22
ARG DEBIAN=bookworm

# ---- ccusage, pinned by package-lock.json ----
FROM node:${NODE_VERSION}-${DEBIAN}-slim AS ccusage
WORKDIR /opt/ccusage
COPY package.json package-lock.json ./
RUN npm ci --omit=dev --ignore-scripts --no-audit --no-fund && npm cache clean --force

# ---- the wheel ----
FROM python:${PYTHON_VERSION}-slim-${DEBIAN} AS wheel
WORKDIR /src
COPY pyproject.toml README.md ./
COPY usage_poller ./usage_poller
RUN pip wheel --no-cache-dir --no-deps --wheel-dir /dist .

# ---- runtime ----
FROM python:${PYTHON_VERSION}-slim-${DEBIAN}
ARG APP_UID=1000
ARG APP_GID=1000

RUN apt-get update \
 && apt-get install -y --no-install-recommends tini \
 && rm -rf /var/lib/apt/lists/*

COPY --from=ccusage /usr/local/bin/node /usr/local/bin/node
COPY --from=ccusage /opt/ccusage /opt/ccusage
RUN ln -s /opt/ccusage/node_modules/.bin/ccusage /usr/local/bin/ccusage

COPY --from=wheel /dist/*.whl /tmp/
RUN pip install --no-cache-dir /tmp/*.whl && rm /tmp/*.whl

RUN groupadd -g "${APP_GID}" app \
 && useradd -u "${APP_UID}" -g app -m -d /home/app -s /usr/sbin/nologin app \
 && mkdir -p /home/app/.local/share/usage-poller /home/app/.claude /config \
 && chown -R app:app /home/app
COPY --chmod=0755 docker/entrypoint.sh /usr/local/bin/usage-poller-entrypoint

USER app
WORKDIR /home/app
# The default [hub] db (~/.local/share/usage-poller/usage.db) lands on this volume.
VOLUME ["/home/app/.local/share/usage-poller"]
ENV USAGE_POLLER_CONFIG=/config/config.toml \
    POLL_INTERVAL=300 \
    LISTEN=0.0.0.0:8787 \
    PYTHONUNBUFFERED=1
EXPOSE 8787
HEALTHCHECK --interval=60s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('LISTEN','0.0.0.0:8787').rsplit(':',1)[1], timeout=4)"

ENTRYPOINT ["tini", "--", "usage-poller-entrypoint"]
CMD ["run"]
