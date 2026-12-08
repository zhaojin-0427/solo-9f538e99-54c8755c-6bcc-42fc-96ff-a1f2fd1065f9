FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .
COPY templates/ templates/

ENV ERRATA_DB=/data/errata.db \
    PORT=8000
EXPOSE 8000

# 单进程演示即可；SQLite 文件落在 /data（compose 挂载卷持久化）
CMD ["python", "app.py"]
