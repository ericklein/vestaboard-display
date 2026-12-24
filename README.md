# Vestaboard display

Receives MQTT display requests and updates a Vestaboard Flagship and Note together. Requests are queued by room, with the latest pending reading replacing earlier ones for that room. Each display gets a minimum 30-second interval, and failed board deliveries are retried independently.

## Configuration

Copy `config.example.json` to `config.json` and `secrets.example.json` to `secrets.json`. Fill in the MQTT broker, local API URLs, and API keys. Enable local API access on both boards.

Set `display_start` and `display_stop` in 24-hour Pacific time. They default to `09:00` and `22:00`. Requests outside the active window are discarded. Only readings from the current active window are eligible for display after it opens.

## Run

Install dependencies with `python -m pip install -r requirements.txt`, then run `python vestaboard_display.py`. Use `--dry-run` to preview incoming board requests.

The Dockerfile builds the display service. Mount both private JSON files read-only under `/app`.

## Publishers and Docker Compose

This service works with the [Climatron publisher](https://github.com/ericklein/climatron-vestaboard-publisher) and [Awair importer](https://github.com/ericklein/awair-import). Clone the three repositories side by side using their default folder names. Copy each configuration template and enter local values, then run `docker compose -f docker-compose.example.yml up -d --build` from this repository.

Requests use MQTT QoS 1 on `vestaboard/display/request` by default and contain `source`, `room`, an ISO 8601 `timestamp`, and numeric `temperatureF`, `humidity`, `co2`, `pm25`, and optionally `vocIndex` for Climatron or `voc` in ppb for Awair.
