FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DB_PATH=/data/tt_bot.db \
    HTTP_HOST=0.0.0.0 \
    HTTP_PORT=8080

RUN useradd --create-home --shell /usr/sbin/nologin botuser \
    && mkdir -p /data \
    && chown -R botuser:botuser /app /data

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=botuser:botuser src/ ./src/

USER botuser
VOLUME ["/data"]
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import os, urllib.request; p=os.getenv('HTTP_PORT') or os.getenv('PORT') or '8080'; urllib.request.urlopen(f'http://127.0.0.1:{p}/healthz', timeout=3)"

CMD ["python", "-m", "src.main"]
