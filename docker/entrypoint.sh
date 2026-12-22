#!/bin/sh
set -eu

data_dir=/data
backend_data="$data_dir/backend"
firmware_data="$data_dir/firmware"

mkdir -p "$backend_data/backups" "$firmware_data/.esphome" \
  "$data_dir/esphome-cache" "$data_dir/platformio"

# Seed persistent state only on the first run. Existing production data is
# retained unchanged across image rebuilds and container replacements.
if [ ! -f "$backend_data/config.json" ]; then
  cp /app/dashboard/backend/config.json.example "$backend_data/config.json"
fi

if [ ! -f "$backend_data/sensors.json" ]; then
  cp /seed/sensors.json "$backend_data/sensors.json"
fi

if [ ! -f "$firmware_data/secrets.yaml" ]; then
  cp /app/firmware/secrets.yaml.example "$firmware_data/secrets.yaml"
  echo "[setup] Created /data/firmware/secrets.yaml from the example; configure it before building firmware."
fi

exec python /app/dashboard/backend/app.py
