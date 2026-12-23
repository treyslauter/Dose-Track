FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY pyproject.toml README.md ./
COPY dosetrack ./dosetrack
RUN apt-get update && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-eng && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir ".[postgres]" && useradd -r -u 1000 dosetrack && mkdir -p /data && chown dosetrack /data
USER dosetrack
ENV DOSETRACK_DATA_DIR=/data
EXPOSE 8000 11112 2762
HEALTHCHECK CMD python -c "import urllib.request;urllib.request.urlopen('http://localhost:8000/api/v1/health')" || exit 1
CMD ["sh", "-c", "dosetrack init && dosetrack serve --with-scp --port 8000"]
