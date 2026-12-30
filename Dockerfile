FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN groupadd --system dataguard \
    && useradd --system --gid dataguard --home-dir /app --no-create-home dataguard \
    && mkdir -p /app/data \
    && chown dataguard:dataguard /app/data

# Copy only runtime sources. Local databases and credentials stay outside the image.
COPY app.py ./
COPY dataguard/*.py ./dataguard/
COPY dataguard/static/index.html dataguard/static/styles.css dataguard/static/app.mjs dataguard/static/renderers.mjs ./dataguard/static/

USER dataguard
VOLUME ["/app/data"]
EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python3", "-c", "import json, urllib.request; r = urllib.request.urlopen('http://127.0.0.1:8765/api/health', timeout=3); raise SystemExit(0 if json.load(r).get('status') == 'ok' else 1)"]

CMD ["python3", "-m", "dataguard", "--host", "0.0.0.0", "--port", "8765", "--db", "/app/data/dataguard.db"]
