import multiprocessing
import os

# 绑定
bind = "0.0.0.0:8000"

# Worker 配置（自动根据 CPU 核心数计算）
workers = int(os.environ.get("GUNICORN_WORKERS", multiprocessing.cpu_count() * 2 + 1))
worker_class = "gevent"  # 使用 gevent 替代 sync，适合 IO 密集型 API
worker_connections = 1000
threads = 4

# 超时设置
timeout = 120
keepalive = 5
graceful_timeout = 30

# 日志配置（JSON 格式便于收集）
accesslog = "-"
errorlog = "-"
loglevel = os.environ.get("LOG_LEVEL", "info")
access_log_format = '%(h)s %(l)s %(u)s %(t)s "%(r)s" %(s)s %(b)s "%(f)s" "%(a)s" %(D)s'

# 进程命名
proc_name = "hivecore_api"

# 服务器机制（生产环境推荐）
preload_app = True

# 安全：限制请求头大小和请求体大小
limit_request_line = 4096
limit_request_fields = 100
limit_request_field_size = 8190

# 自动重启（内存泄漏保护）
max_requests = 10000
max_requests_jitter = 1000
