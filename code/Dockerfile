FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# 项目只依赖标准库；保留 requirements.txt 以便后续新增依赖
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# 代码（运行时通常由 docker-compose 以 bind mount 覆盖，便于直接改代码）
COPY code/ ./code/

RUN mkdir -p /app/config /app/data /work

EXPOSE 5000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5000/api/health', timeout=3)"]

# 在容器内必须监听 0.0.0.0，端口映射才能生效
CMD ["python", "-u", "code/main.py", "--host", "0.0.0.0", "--port", "5000"]
