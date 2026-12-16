FROM node:24-bookworm-slim AS build

WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci
COPY tsconfig.json ./
COPY src/ ./src/
RUN npm run build && npm prune --omit=dev

FROM node:24-bookworm-slim AS runtime

ARG PIP_INDEX_URL=https://pypi.org/simple

LABEL org.opencontainers.image.title="edu-agent" \
      org.opencontainers.image.description="Synchronous Pi Skill execution service"

ENV NODE_ENV=production \
    HOST=0.0.0.0 \
    PORT=3000 \
    RUN_ROOT=/app/data/runs \
    PYTHON=/opt/venv/bin/python \
    PATH=/opt/venv/bin:$PATH

WORKDIR /app

COPY requirements.txt /tmp/edu-agent-requirements.txt
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates libgomp1 python3 python3-venv \
    && rm -rf /var/lib/apt/lists/* \
    && python3 -m venv /opt/venv \
    && python -m pip install --index-url "$PIP_INDEX_URL" --no-cache-dir --only-binary=:all: -r /tmp/edu-agent-requirements.txt \
    && python -m pip check \
    && python -c "import cv2, numpy, PIL, scipy; from scipy.optimize import linear_sum_assignment; print(cv2.__version__, numpy.__version__, PIL.__version__, scipy.__version__)" \
    && rm /tmp/edu-agent-requirements.txt

COPY package.json ./
COPY --from=build /app/dist/src/ ./dist/src/
COPY --from=build /app/node_modules/ ./node_modules/
COPY src/tools/paper_host.py ./src/tools/
COPY skills/ ./skills/

RUN mkdir -p "$RUN_ROOT" && chown node:node "$RUN_ROOT"

USER node
EXPOSE 3000
STOPSIGNAL SIGTERM
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
    CMD ["node", "-e", "fetch('http://127.0.0.1:' + process.env.PORT + '/health', {signal: AbortSignal.timeout(4000)}).then(r => process.exit(r.ok ? 0 : 1)).catch(() => process.exit(1))"]
CMD ["node", "dist/src/server.js"]
