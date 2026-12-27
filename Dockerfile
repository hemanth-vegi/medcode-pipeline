FROM python:3.11-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /build
COPY requirements.txt .
RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir --upgrade pip \
    && /opt/venv/bin/pip install --no-cache-dir -r requirements.txt \
    && /opt/venv/bin/pip uninstall -y pip setuptools wheel \
    && rm -rf /opt/venv/lib/python3.11/site-packages/pkg_resources* \
              /opt/venv/lib/python3.11/site-packages/setuptools* \
              /opt/venv/lib/python3.11/site-packages/wheel* \
              /opt/venv/lib/python3.11/site-packages/pip*

FROM python:3.11-slim AS runtime

LABEL org.opencontainers.image.source="https://github.com/hemanth-vegi/medcode-pipeline"
LABEL org.opencontainers.image.description="FY 2027 ICD-10-CM & HCPCS clinical coding ETL pipeline, Excludes1 claim scrubber, FastAPI service, and Web UI"
LABEL org.opencontainers.image.licenses="MIT"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    MEDCODE_DB_PATH=/app/data/medical_coding.db

RUN addgroup --system appgroup && adduser --system --ingroup appgroup appuser \
    && rm -rf /usr/local/lib/python3.11/ensurepip \
              /usr/local/lib/python3.11/site-packages/pip* \
              /usr/local/lib/python3.11/site-packages/setuptools* \
              /usr/local/lib/python3.11/site-packages/wheel* \
              /usr/local/lib/python3.11/site-packages/pkg_resources* \
              /usr/local/bin/pip* \
              /usr/local/bin/wheel*

WORKDIR /app
COPY --from=builder /opt/venv /opt/venv
COPY scraper/ ./scraper/
COPY api/ ./api/
COPY api/static/ ./api/static/
COPY eval/ ./eval/
COPY main.py ./main.py
COPY data/.gitkeep ./data/.gitkeep
RUN test -f /app/api/static/index.html && chown -R appuser:appgroup /app

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4)"

CMD ["uvicorn", "api.app:app", "--host", "0.0.0.0", "--port", "8000"]
