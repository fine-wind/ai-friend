FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# 项目只依赖标准库；保留 requirements.txt 以便后续新增依赖
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# 时区跟随宿主机：这里只装 tzdata，**不写死 TZ**。
# 运行容器时把宿主机的本地时间挂进来（Docker 会跟随宿主机上的符号链接）：
#     volumes:
#       - /etc/localtime:/etc/localtime:ro
# 或者用环境变量指定：-e TZ=Asia/Shanghai
# 两样都没有时容器是 UTC，日历提醒会整体差 8 小时（启动日志里会打印本地时区）。
RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

# 代码（运行时通常由 docker-compose 以 bind mount 覆盖，便于直接改代码）
COPY code/ ./code/

RUN mkdir -p /app/config /app/data /work

EXPOSE 5000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5000/api/health', timeout=3)"]

# 在容器内必须监听 0.0.0.0，端口映射才能生效
CMD ["python", "-u", "code/main.py", "--host", "0.0.0.0", "--port", "5000"]
