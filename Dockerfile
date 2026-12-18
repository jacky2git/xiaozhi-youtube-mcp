FROM python:3.12-slim

# 安装 ffmpeg（yt-dlp 合并/转码音频时必需）
RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg ca-certificates curl unzip && \
    rm -rf /var/lib/apt/lists/*

# yt-dlp is configured to use Deno as its YouTube JavaScript runtime.
ENV DENO_INSTALL=/usr/local
RUN curl -fsSL https://deno.land/install.sh | sh
ENV PATH="/usr/local/bin:${PATH}"

WORKDIR /app

# 先复制依赖清单，利用 Docker 层缓存加速构建
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 复制应用代码
COPY server.py alarm_server.py weather_cwa.py knowledge_dify.py .

# Alarm data/cache live on a volume; all alarm times are Asia/Taipei.
ENV TZ=Asia/Taipei \
    ALARM_DATA_FILE=/data/alarms.json \
    ALARM_CACHE_DIR=/data/cache
RUN mkdir -p /data/cache

EXPOSE 8090

# 以 SSE 模式启动 FastAPI + MCP
CMD ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8090"]
