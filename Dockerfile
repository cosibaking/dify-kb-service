# Dify 知识库网关镜像。
#
# 版本固定策略：
# - Python 依赖由 requirements.txt 精确 pin（镜像与开发环境同一把尺子）；
# - 基础镜像固定到「次版本 + Debian 代号」，避免 slim 标签悄悄跟着 stable 漂移；
# - 生产发布请进一步锁 digest：docker build --pull 后把 FROM 换成 python:3.12-slim-bookworm@sha256:...
FROM python:3.12-slim-bookworm

# 容器内的 Python 运行约定：
# - 不写 .pyc：配合只读根文件系统部署时不会因写缓存失败
# - PYTHONUNBUFFERED：日志立刻刷出，SIGTERM 前不丢最后几行
# - PYTHONNOUSERSITE：忽略挂载进来的 ~/.local，杜绝宿主包污染镜像
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONNOUSERSITE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# 默认走国内镜像源加速构建；海外部署覆盖成官方源即可：
#   docker build --build-arg PIP_INDEX_URL=https://pypi.org/simple .
ARG PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple

WORKDIR /app

# 依赖单独成层：只有 requirements.txt 变化时才重装
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt -i ${PIP_INDEX_URL}

# 以固定的非特权 uid 运行：容器被攻破时既没有 root，也不会因自动分配 uid 而破坏文件属主
RUN groupadd --system --gid 10001 gateway \
    && useradd --system --uid 10001 --gid gateway --shell /usr/sbin/nologin gateway

# 只拷贝运行时代码：tests/ 与文档留在构建上下文之外（见 .dockerignore）
COPY --chown=gateway:gateway app/ ./app/

# 探针打 /health（liveness，不打上游）：Dify 抖动不应让编排系统误杀健康的网关进程（审计项 P1#9）。
# 上游连通性由 /ready 判定，由负载均衡摘流。改端口时同步修改下面的 8000 与 CMD。
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c 'import sys,urllib.request; sys.exit(0 if urllib.request.urlopen("http://127.0.0.1:8000/health", timeout=3).status == 200 else 1)'

EXPOSE 8000

USER gateway

# exec 形式：uvicorn 直接作为 PID 1 接收 SIGTERM，保证优雅退出（后台补偿任务有机会落日志）
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
