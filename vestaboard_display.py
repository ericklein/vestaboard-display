"""Own both Vestaboards and schedule MQTT display requests."""
import argparse
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import json
import logging
import math
import os
from pathlib import Path
from threading import Condition, Lock
import time
import unicodedata
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

PROJECT_DIR = Path(__file__).resolve().parent
DISPLAY_INTERVAL = 30
RETRY_INTERVAL = 15
MAX_ATTEMPTS = 3
CODES = {
    **dict(zip("ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890", range(1, 37))),
    " ": 0, "-": 44, "+": 46, "&": 47, ":": 50, "'": 52,
    "%": 54, ".": 56, "/": 59, "°": 62,
}



def board_text(lines, received_at=None, width=22):
    rows = []
    for index, line in enumerate(lines):
        normalized = unicodedata.normalize("NFKD", line.upper())
        supported = "".join(
            char if char in CODES else " "
            for char in normalized
            if not unicodedata.combining(char)
        )
        text = " ".join(supported.split())
        if index == 0 and received_at is not None:
            timestamp = received_at.strftime("%H:%M")
            room_limit = width - len(timestamp) - 1
            if width == 22 or len(text) <= room_limit:
                text = f"{text[:room_limit].rstrip()} {timestamp}".lstrip()
        rows.append(text[:width].ljust(width))
    return rows


def send_board(url, key, rows):
    characters = [[CODES[char] for char in row] for row in rows]
    request = Request(
        url,
        data=json.dumps(characters).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-Vestaboard-Local-Api-Key": key,
        },
        method="POST",
    )
    with urlopen(request, timeout=5) as response:
        response.read()



def display_lines(request):
    def reading(key, precision, unit=""):
        value = request.get(key)
        if type(value) not in (int, float) or not math.isfinite(value):
            return "--"
        return f"{value:.{precision}f}{unit}"

    room = request["room"]
    humidity = reading("humidity", 1, "%")
    co2 = reading("co2", 0)
    climatron = request["source"] == "climatron"
    voc = reading("vocIndex" if climatron else "voc", 0)
    voc_line = ""
    air = f"CO2 {co2} PPM"
    if climatron or voc != "--":
        voc_line = f"VOC INDEX {voc}" if climatron else f"VOC {voc} PPB"
        air = f"CO2 {co2} VOC {voc}"
        if len(air) > 15:
            air = f"CO2{co2} V{voc}"
    return {
        "Flagship": (room, f"TEMP {reading('temperatureF', 1, '°F')}",
                     f"HUMIDITY {humidity}", f"CO2 {reading('co2', 0, ' PPM')}",
                     f"PM2.5 {reading('pm25', 1, ' UG/M3')}",
                     voc_line),
        "Note": (room, f"{reading('temperatureF', 1, 'F')} / {humidity}", air),
    }


def decode_request(payload):
    request = json.loads(payload)
    if not isinstance(request, dict):
        raise ValueError("Expected an object")
    for key in ("source", "room", "timestamp"):
        if not isinstance(request.get(key), str) or not request[key].strip():
            raise ValueError(f"Missing {key}")
    request["timestamp"] = datetime.fromisoformat(request["timestamp"])
    if request["timestamp"].utcoffset() is None:
        raise ValueError("Timestamp must include a time zone")
    return request


def active_window_start(now, start, stop):
    local_time = now.time()
    if start < stop:
        if not start <= local_time < stop:
            return None
    elif stop <= local_time < start:
        return None
    date = now.date() if local_time >= start else now.date() - timedelta(days=1)
    return datetime.combine(date, start, tzinfo=now.tzinfo)


class DisplayQueue:
    def __init__(self, can_display):
        self.can_display = can_display
        self.pending = OrderedDict()
        self.latest = {}
        self.ready = Condition()

    def put(self, request):
        key = request["room"].strip().casefold()
        timestamp = request["timestamp"]
        with self.ready:
            if not self.can_display(request):
                return
            if key in self.latest and timestamp <= self.latest[key]:
                return
            self.latest[key] = timestamp
            self.pending[key] = request
            self.ready.notify()

    def get(self):
        with self.ready:
            while True:
                while self.pending:
                    _, request = self.pending.popitem(last=False)
                    if self.can_display(request):
                        return request
                self.can_display()
                self.ready.wait(timeout=1)


def deliver(request, targets, executor, can_display, dry_run=False):
    rows = {name: board_text(lines, request["timestamp"].astimezone(),
                            width=22 if name == "Flagship" else 15)
            for name, lines in display_lines(request).items()}
    if not can_display(request):
        return
    if dry_run:
        for name, display in rows.items():
            print(name, *[f"|{row}|" for row in display], sep="\n", flush=True)
        return
    for attempt in range(MAX_ATTEMPTS):
        if not can_display(request):
            return
        futures = {name: executor.submit(send_board, *targets[name], display)
                   for name, display in rows.items()}
        for name, future in futures.items():
            try:
                future.result()
            except OSError as error:
                logging.warning("%s delivery failed (%s), attempt %s", name, type(error).__name__, attempt + 1)
            else:
                logging.info("Updated %s with %s (%s)", name, request["room"], request["source"])
                del rows[name]
        if not rows:
            return
        if attempt + 1 < MAX_ATTEMPTS:
            time.sleep(RETRY_INTERVAL)


def main():
    from paho.mqtt import client as mqtt

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=PROJECT_DIR / "config.json")
    parser.add_argument("--secrets", type=Path, default=PROJECT_DIR / "secrets.json")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    config = json.loads(args.config.read_text(encoding="utf-8-sig"))
    secrets = json.loads(args.secrets.read_text(encoding="utf-8-sig"))
    topic = config.get("display_topic", "vestaboard/display/request")
    targets = {}
    for name, suffix in (("Flagship", ""), ("Note", "_note")):
        url = config.get(f"vestaboard{suffix}_url")
        key_name = f"vestaboard{suffix}_api_key"
        key = os.environ.get(key_name.upper()) or secrets.get(key_name)
        if not args.dry_run and (not url or not key):
            parser.error(f"Configure {name} URL and API key")
        targets[name] = (url, key)

    try:
        start = datetime.strptime(config.get("display_start", "09:00"), "%H:%M").time()
        stop = datetime.strptime(config.get("display_stop", "22:00"), "%H:%M").time()
    except (TypeError, ValueError):
        parser.error("Set display_start and display_stop to 24-hour times (HH:MM).")
    if start == stop:
        parser.error("display_start and display_stop must differ.")
    pacific = ZoneInfo("America/Los_Angeles")

    schedule_lock = Lock()
    was_awake = None

    def can_display(request=None):
        nonlocal was_awake
        with schedule_lock:
            now = datetime.now(pacific)
            window_start = active_window_start(now, start, stop)
            awake = window_start is not None
            if awake != was_awake:
                if was_awake is None:
                    message = "Display started awake" if awake else "Display started in sleep mode"
                else:
                    message = "Display waking up" if awake else "Display entering sleep mode"
                logging.info("%s at %s Pacific time", message, now.strftime("%H:%M:%S"))
                was_awake = awake
            return awake and (request is None or request["timestamp"] >= window_start)

    queue = DisplayQueue(can_display)
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="vestaboard-display", clean_session=False)
    username = os.environ.get("MQTT_USERNAME", secrets.get("mqtt_username"))
    password = os.environ.get("MQTT_PASSWORD", secrets.get("mqtt_password"))
    if username:
        client.username_pw_set(username, password)
    if config.get("mqtt_tls"):
        client.tls_set()

    def on_connect(client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            logging.error("MQTT connection rejected: %s", reason_code)
        else:
            client.subscribe(topic, qos=1)
            logging.info("Listening on %s", topic)

    def on_message(client, userdata, message):
        try:
            queue.put(decode_request(message.payload))
        except (ValueError, TypeError, OverflowError) as error:
            logging.warning("Invalid display request: %s", error)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    client.on_connect = on_connect
    client.on_message = on_message
    client.connect_async(config["mqtt_host"], config.get("mqtt_port", 1883), keepalive=60)
    client.loop_start()
    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            while True:
                deliver(queue.get(), targets, executor, can_display, args.dry_run)
                time.sleep(DISPLAY_INTERVAL)
    except KeyboardInterrupt:
        pass
    finally:
        client.disconnect()
        client.loop_stop()


if __name__ == "__main__":
    main()
