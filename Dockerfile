# ===== 阶段 1：构建阶段（Builder） =====
FROM python:3.12-slim as builder

# 安装编译依赖（仅在此阶段使用，不会带入最终镜像）
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    libpq-dev \
    && rm -rf /var/lib/apt/lists/*

# 创建虚拟环境（隔离依赖）
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# 安装 Python 依赖（利用缓存层）
COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt gunicorn gevent

# ===== 阶段 2：运行阶段（Runtime） =====
FROM python:3.12-slim

# 仅安装运行时必需的系统库（无 gcc，体积更小）
RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq5 \
    curl \
    && rm -rf /var/lib/apt/lists/* \
    && apt-get clean

# 从 builder 阶段复制虚拟环境（包含所有 Python 包）
COPY --from=builder /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# 设置环境变量
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONFAULTHANDLER=1 \
    DJANGO_SETTINGS_MODULE=backend.settings \
    TZ=Asia/Shanghai \
    LANG=C.UTF-8

# 创建非 root 用户（固定 UID/GID 避免权限问题）
RUN groupadd -r appgroup -g 1000 && \
    useradd -r -u 1000 -g appgroup -s /sbin/nologin -M appuser

# 工作目录
WORKDIR /app

# 提前复制静态文件收集所需的目录结构（优化缓存）
COPY --chown=appuser:appgroup backend/wsgi.py backend/
COPY --chown=appuser:appgroup manage.py gunicorn.conf.py ./

# 收集静态文件（在生产环境通常在启动时做，但也可在此阶段完成）
RUN mkdir -p /app/staticfiles /app/media && \
    chown -R appuser:appgroup /app

# 复制应用代码（最后复制，利用缓存）
COPY --chown=appuser:appgroup . .

# 切换到非 root 用户
USER appuser

# 暴露端口
EXPOSE 8000

# 健康检查（30秒间隔，5秒启动宽限，3次重试）
HEALTHCHECK --interval=30s --timeout=10s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/api/v1/health/')" || exit 1

# 使用 Gunicorn 配置文件启动（避免长命令行）
CMD ["gunicorn", "backend.wsgi:application"]
