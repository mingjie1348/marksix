FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MARKSIX_DB=/app/data/parquet_data

WORKDIR /app

RUN groupadd --system marksix \
    && useradd --system --gid marksix --create-home marksix \
    && mkdir -p /app/data \
    && chown -R marksix:marksix /app

COPY --chown=marksix:marksix requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=marksix:marksix marksix ./marksix
COPY --chown=marksix:marksix marksix_db.py marksix_local.py web_app.py docker-entrypoint.sh ./
COPY --chown=marksix:marksix assessment.html design_tokens.css ./

USER marksix

EXPOSE 8081
VOLUME ["/app/data"]

HEALTHCHECK --interval=30s --timeout=3s --start-period=120s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8081/healthz', timeout=2).read()"]

ENTRYPOINT ["/bin/sh", "/app/docker-entrypoint.sh"]
CMD ["python", "web_app.py", "--host", "0.0.0.0", "--port", "8081", "--db", "/app/data/parquet_data"]
