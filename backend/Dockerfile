FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 UAD_ENV=production UAD_HOST=0.0.0.0 UAD_PORT=8000
WORKDIR /app
COPY requirements.txt requirements-storage.txt ./
RUN pip install --no-cache-dir -r requirements.txt -r requirements-storage.txt
COPY app ./app
RUN useradd --system --uid 10001 appuser && mkdir -p /data && chown -R appuser:appuser /app /data
USER appuser
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
