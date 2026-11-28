FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    INTEL_DB=/data/intel.db \
    INTEL_REPORT_DIR=/data/reports \
    INTEL_WEB_HOST=0.0.0.0 \
    INTEL_WEB_PORT=8099

WORKDIR /app
COPY pyproject.toml README.md ./
COPY hass_intel ./hass_intel
COPY config ./config
RUN pip install . \
    && useradd --system --uid 1000 --home /data intel \
    && mkdir -p /data \
    && chown intel /data

USER intel
VOLUME /data
EXPOSE 8099

HEALTHCHECK --interval=60s --timeout=5s --start-period=20s \
    CMD python -c "import os,urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"INTEL_WEB_PORT\"]}/healthz', timeout=4)"

CMD ["python", "-m", "hass_intel", "run"]
