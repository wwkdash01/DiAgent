# Agent 任务模式镜像：按配置文件执行任务，输出 log 与 result 文件
# 构建: docker build -t agent-task:latest -f docker/agent-task/Dockerfile .
# 运行示例:
#   docker run --rm -v /path/to/config:/config -v /path/to/output:/out \
#     -e TASK_CONFIG=/config/task.yaml -e OUTPUT_DIR=/out -e TRIGGER_MODE=once \
#     agent-task:latest

FROM python:3.12-slim

WORKDIR /app

# The legacy image still includes git/curl. A selected framework installs only local wheels.
ARG FRAMEWORK=legacy
COPY requirements.txt .
RUN --mount=type=bind,source=requirements,target=/pins \
    case "$FRAMEWORK" in \
      legacy) apt-get update && apt-get install -y --no-install-recommends git curl ca-certificates && \
        rm -rf /var/lib/apt/lists/* && pip install --no-cache-dir -r requirements.txt --index-url https://mirrors.aliyun.com/pypi/simple/ ;; \
      pydantic-ai|deepagents) test "$(uname -m)" = x86_64 && \
        python -m pip --isolated install --no-index --no-cache-dir --find-links=/pins/wheels \
          --only-binary=:all: --require-hashes -r "/pins/$FRAMEWORK.txt" && python -m pip check ;; \
      *) echo "Unsupported FRAMEWORK: $FRAMEWORK" >&2; exit 2 ;; \
    esac

# 应用代码与配置
COPY app ./app

# 任务模式入口
ENV PYTHONUNBUFFERED=1
ENV PYTHONPATH=/app
ENTRYPOINT ["python", "-m", "app.task.entrypoint"]
