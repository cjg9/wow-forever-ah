# WoW Forever AH tool as one always-on service: web app + hourly collector.
#   docker build -t fah .
#   docker run -p 8765:8765 -v fah-data:/data \
#     -e BLIZZARD_CLIENT_ID=... -e BLIZZARD_CLIENT_SECRET=... fah
FROM python:3.12-slim

WORKDIR /app
# Standard library only: nothing to pip install for the service.
COPY pyproject.toml README.md ./
COPY fah ./fah

ENV PYTHONUNBUFFERED=1 \
    FAH_DB=/data/fah.sqlite \
    FAH_HOUSES=110 \
    FAH_RETENTION_HOURS=24 \
    FAH_COLLECT_MINUTES=60 \
    PORT=8765

# The database lives on a volume so it survives restarts and redeploys.
VOLUME /data
EXPOSE 8765

HEALTHCHECK --interval=60s --timeout=5s --start-period=30s \
  CMD python -c "import os,urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"PORT\"]}/healthz', timeout=4)"

CMD ["python", "-m", "fah", "serve"]
