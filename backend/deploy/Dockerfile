# syntax=docker/dockerfile:1
# 通过 Compose 提供 admin_ui 构建上下文，源码默认位于相邻的 im-task-admin。
FROM node:22-alpine AS frontend
WORKDIR /src
COPY --from=admin_ui package.json package-lock.json ./
RUN npm ci --include=dev
COPY --from=admin_ui index.html vite.config.ts tsconfig.json ./
COPY --from=admin_ui src/ ./src/
COPY --from=admin_ui public/ ./public/
RUN npm run build

FROM python:3.11-slim
WORKDIR /opt/imtask
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN apt-get update && apt-get install -y --no-install-recommends fonts-wqy-zenhei poppler-utils \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt \
    && groupadd --system imtask && useradd --system --gid imtask --no-create-home imtask \
    && install -d -o imtask -g imtask -m 0750 data
COPY app/ ./app/
COPY VERSION ./
COPY scripts/create_admin.py ./scripts/
COPY --from=frontend /src/dist/ ./app/admin_static/
USER imtask
EXPOSE 9013 9020
HEALTHCHECK --interval=30s --timeout=5s --start-period=45s CMD ["python", "-c", "from urllib.request import urlopen; from app.config import Config; urlopen(f'http://127.0.0.1:{Config.from_env().public_port}/livez', timeout=3).close()"]
CMD ["python", "-m", "app.main"]
