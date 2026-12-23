FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 UAD_WORKER_ALLOW_INSECURE_HTTP=false
WORKDIR /app
COPY requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt && useradd --system --uid 10002 worker
COPY app.py ./app.py
COPY queue_client.py ./queue_client.py
USER worker
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD ["python", "-c", "import json,sys,urllib.request; sys.exit(0 if json.load(urllib.request.urlopen('http://127.0.0.1:8080/health',timeout=3)).get('available') else 1)"]
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8080"]
