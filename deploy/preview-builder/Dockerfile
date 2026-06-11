# preview-builder worker image
# 装 Claude Code + 官方 skill-creator + 全套 render 工具
# 镜像 ~1.5GB,一次性装好不走 runtime install

FROM python:3.12-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DEBIAN_FRONTEND=noninteractive \
    NODE_VERSION=20

# System deps: pandoc + LibreOffice headless + chromium + fonts
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl ca-certificates git jq sqlite3 \
    pandoc \
    libreoffice-core libreoffice-writer libreoffice-calc \
    chromium fonts-noto-cjk fonts-noto-color-emoji \
    build-essential libpq-dev \
    && rm -rf /var/lib/apt/lists/*

# Node 20 (for Vite / npm if subagent needs)
RUN curl -fsSL https://deb.nodesource.com/setup_${NODE_VERSION}.x | bash - \
    && apt-get install -y nodejs \
    && npm install -g pnpm

# Python deps: Playwright + matplotlib + image libs + celery + django
WORKDIR /opt/hivecore-backend
COPY ../../pyproject.toml ./
RUN pip install --no-cache-dir \
    "celery[redis]>=5.3" "django>=5.0" "psycopg2-binary" \
    "anthropic>=0.30" "playwright>=1.40" \
    "matplotlib>=3.8" "numpy>=1.26" "Pillow>=10" \
    "oss2>=2.18" "httpx>=0.25" "redis>=5"

RUN playwright install chromium

# Claude Code CLI — official npm package
RUN npm install -g @anthropic-ai/claude-code

# 官方 skill-creator skill 复制到容器
# 这个目录由 backend repo deploy/preview-builder/skill-creator/ 提供
# (Task 5 把 ~/.claude/plugins/marketplaces/.../skill-creator 复制进去)
COPY deploy/preview-builder/skill-creator /opt/skills/skill-creator

# Entry point
COPY deploy/preview-builder/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh
ENTRYPOINT ["/entrypoint.sh"]
