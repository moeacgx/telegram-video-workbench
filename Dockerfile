FROM node:22-bookworm-slim AS frontend
WORKDIR /build
COPY package.json package-lock.json ./
RUN npm ci
COPY index.html auth.html tsconfig.json vite.config.ts ./
COPY src ./src
COPY public ./public
COPY server/app/frames.py server/app/mock_metadata.json server/app/mock_bunny_collections.json ./server/app/
RUN NODE_OPTIONS=--max-old-space-size=768 npm run build

FROM python:3.12-slim-bookworm AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 workbench && useradd --uid 10001 --gid 10001 --no-create-home workbench \
    && install -d -o 10001 -g 10001 /data/attachments /data/media \
    && install -d -m 0700 -o 10001 -g 10001 /data/compat-previews /run/wvb-bot
COPY server/requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY server/app ./app
COPY server/migrations ./migrations
USER 10001:10001
RUN ffmpeg -version
CMD ["uvicorn", "app.main:create_app", "--factory", "--no-proxy-headers", "--host", "0.0.0.0", "--port", "8787"]

FROM nginxinc/nginx-unprivileged:stable-alpine AS web
COPY --from=frontend /build/dist /usr/share/nginx/html
COPY server/app/telegram/web.conf /etc/nginx/conf.d/default.conf

FROM runtime AS api
