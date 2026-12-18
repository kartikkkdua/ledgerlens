# Practice Desk: one container runs the API, the background workers and the UI.
FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-eng tesseract-ocr-osd \
 && rm -rf /var/lib/apt/lists/*

# non-root user (uid 1000 also suits hosts that require it)
RUN useradd -m -u 1000 app
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY --chown=app:app practice_desk ./practice_desk
COPY --chown=app:app fixtures ./fixtures
COPY --chown=app:app eval ./eval

RUN mkdir -p /data /app/prebuilt && chown app:app /data /app/prebuilt
USER app
# process the demo fixtures now, so every fresh container starts ready
RUN PD_DATA_DIR=/app/prebuilt PD_RETRY_BASE_S=0.5 python -m practice_desk.prebuild
ENV PD_DATA_DIR=/data \
    PD_PREBUILT_DIR=/app/prebuilt \
    PYTHONUNBUFFERED=1 \
    PORT=8000
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request,os;urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\",\"8000\")}/healthz')"
CMD ["sh", "-c", "uvicorn practice_desk.api:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers"]
