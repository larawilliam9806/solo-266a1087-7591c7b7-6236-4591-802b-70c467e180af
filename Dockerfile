FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DATA_DIR=/data \
    LOG_ROOT=/logs \
    INSPECT_SCRIPT=/app/scripts/inspect_logs.py

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY app /app/app
COPY scripts /app/scripts

RUN mkdir -p /data/outputs /logs

EXPOSE 8000

# 默认启动网页服务；worker 由 docker compose 的独立服务复用本镜像启动
CMD ["python", "-m", "waitress", "--host=0.0.0.0", "--port=8000", "app.main:app"]
