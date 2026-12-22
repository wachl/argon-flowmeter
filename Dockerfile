FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PATH=/opt/venv/bin:$PATH \
    ESPHOME_CACHE_DIR=/data/esphome-cache \
    PLATFORMIO_CORE_DIR=/data/platformio

WORKDIR /app

# ESPHome needs Git to fetch PlatformIO packages while compiling firmware;
# tzdata lets the TZ variable from docker-compose.yml select local time.
RUN apt-get update \
    && apt-get install --yes --no-install-recommends git tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --system --uid 10001 app

COPY dashboard/backend/requirements.txt /tmp/requirements.txt
# requirements.txt includes the pinned esphome, so the backend runs firmware
# jobs with its own interpreter (python -m esphome), as outside Docker.
RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir -r /tmp/requirements.txt

COPY . /app
COPY docker/entrypoint.sh /usr/local/bin/argon-flowmeter-entrypoint

# Runtime state belongs on the persistent /data volume, not in the image.
RUN mkdir -p /seed /data/backend/backups /data/firmware/.esphome \
             /data/esphome-cache /data/platformio \
    && cp dashboard/backend/sensors.json /seed/sensors.json \
    && rm -f dashboard/backend/config.json dashboard/backend/sensors.json \
              dashboard/backend/mqtt_passwd dashboard/backend/gas.db \
              dashboard/backend/gas.db-wal dashboard/backend/gas.db-shm \
    && rm -rf dashboard/backend/backups firmware/.esphome \
    && ln -s /data/backend/config.json dashboard/backend/config.json \
    && ln -s /data/backend/sensors.json dashboard/backend/sensors.json \
    && ln -s /data/backend/mqtt_passwd dashboard/backend/mqtt_passwd \
    && ln -s /data/backend/gas.db dashboard/backend/gas.db \
    && ln -s /data/backend/gas.db-wal dashboard/backend/gas.db-wal \
    && ln -s /data/backend/gas.db-shm dashboard/backend/gas.db-shm \
    && ln -s /data/backend/backups dashboard/backend/backups \
    && ln -s /data/firmware/secrets.yaml firmware/secrets.yaml \
    && ln -s /data/firmware/.esphome firmware/.esphome \
    && chmod 0755 /usr/local/bin/argon-flowmeter-entrypoint \
    && chown -R app:app /app /data /seed

USER app

EXPOSE 8000 1883

ENTRYPOINT ["/usr/local/bin/argon-flowmeter-entrypoint"]

