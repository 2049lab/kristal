# Kristal service image: kristal serve (HTTP + background processing in one process).
FROM python:3.11-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir ".[server,mysql,redis,s3,milvus,zh]"
ENV KRISTAL_HOST=0.0.0.0 KRISTAL_PORT=8000 KRISTAL_DATA_DIR=/data KRISTAL_LOG_DIR=/data/logs KRISTAL_LOG_JSON=true
VOLUME ["/data"]
EXPOSE 8000
CMD ["kristal", "serve"]
