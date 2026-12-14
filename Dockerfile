FROM debian:bookworm-slim

ENV TZ=Asia/Shanghai \
    PYTHONUNBUFFERED=1 \
    LANG=C.UTF-8

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        python3 \
        ffmpeg \
        tzdata \
        ca-certificates \
    && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime \
    && echo $TZ > /etc/timezone \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# 仅拷贝应用代码（测试、文档、状态、日志不进镜像）
COPY app/ /app/

# 心跳文件由应用每轮写入；超过 15 分钟未更新视为不健康，避免额外安装 curl
HEALTHCHECK --interval=60s --timeout=10s --start-period=90s --retries=3 \
    CMD ["python3", "-c", "import os,sys,time;p='/app/state/heartbeat';sys.exit(0 if os.path.exists(p) and time.time()-os.path.getmtime(p)<900 else 1)"]

ENTRYPOINT ["python3", "-u", "/app/main.py"]
