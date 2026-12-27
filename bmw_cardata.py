#!/usr/bin/env python3
"""Serve live BMW CarData as JSON for Grafana.

    python3 bmw_cardata.py run     sign in if needed, then stream and serve JSON
    python3 bmw_cardata.py login   only sign in to BMW
    python3 bmw_cardata.py demo    serve made-up data, no BMW account needed

Your BMW password is never needed here: you sign in on BMW's own website.
"""
import base64
import hashlib
import json
import logging
import os
import secrets
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import paho.mqtt.client as mqtt

log = logging.getLogger("bmw")

DATA_DIR = Path(os.environ.get("DATA_DIR", "data"))
CLIENT_ID = os.environ.get("BMW_CLIENT_ID", "").strip()
PORT = int(os.environ.get("PORT", "8898"))
CAR_NAME = os.environ.get("CAR_NAME", "BMW")
TANK_LITRES = float(os.environ.get("TANK_LITRES") or 0)
SHOW_LOCATION = os.environ.get("SHOW_LOCATION", "false").lower() == "true"
# BMW often sends distances without a unit. This says what to assume then.
RAW_DISTANCE_UNIT = os.environ.get("RAW_DISTANCE_UNIT", "mi").lower()

AUTH_URL = os.environ.get("BMW_AUTH_URL", "https://customer.bmwgroup.com/gcdm/oauth")
MQTT_HOST = os.environ.get("BMW_MQTT_HOST", "customer.streaming-cardata.bmwgroup.com")
MQTT_PORT = int(os.environ.get("BMW_MQTT_PORT", "9000"))
SCOPE = "authenticate_user openid cardata:streaming:read cardata:api:read"

REFRESH_MARGIN = 300  # renew tokens this many seconds before they expire
KEEPALIVE = 30        # BMW drops connections that are quiet for 60 seconds
MAX_BACKOFF = 600
KM_PER_MILE = 1.609344

DOORS = {
    "vehicle.cabin.door.row1.driver.isOpen": "front driver door",
    "vehicle.cabin.door.row1.passenger.isOpen": "front passenger door",
    "vehicle.cabin.door.row2.driver.isOpen": "rear driver-side door",
    "vehicle.cabin.door.row2.passenger.isOpen": "rear passenger-side door",
    "vehicle.body.trunk.isOpen": "boot",
    "vehicle.body.hood.isOpen": "bonnet",
}


class LoginRequired(Exception):
    """The saved sign-in is missing or BMW no longer accepts it."""


class LoginFailed(Exception):
    """A new sign-in was tried and did not finish."""


# ---------- files ----------

def save_json(path, data):
    """Write atomically, readable only by the current user."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent)  # created with mode 0600
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def load_json(path):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        return None


# ---------- sign-in ----------

def post_form(url, fields):
    """POST a form and return (HTTP status, decoded JSON)."""
    request = urllib.request.Request(
        url,
        data=urllib.parse.urlencode(fields).encode(),
        headers={"Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        try:
            return error.code, json.loads(error.read())
        except ValueError:
            return error.code, {}


def token_path():
    return DATA_DIR / "tokens.json"


def store_tokens(reply, previous=None):
    tokens = {**(previous or {}), **reply}
    tokens["expires_at"] = time.time() + int(reply.get("expires_in", 3600))
    save_json(token_path(), tokens)
    return tokens


def login():
    """Print a BMW link, then wait for the user to sign in there."""
    verifier = secrets.token_urlsafe(32)
    digest = hashlib.sha256(verifier.encode()).digest()
    status, reply = post_form(f"{AUTH_URL}/device/code", {
        "client_id": CLIENT_ID,
        "response_type": "device_code",
        "scope": SCOPE,
        "code_challenge": base64.urlsafe_b64encode(digest).rstrip(b"=").decode(),
        "code_challenge_method": "S256",
    })
    if status != 200:
        raise LoginFailed(
            f"BMW refused the request ({status} {reply.get('error', '')}). "
            "Check the client ID, and that both CarData switches are on.")
    link = reply.get("verification_uri_complete") or reply.get("verification_uri")
    print(f"\nOpen this link and sign in with your BMW username and password:\n\n  {link}\n\n"
          f"Code, if asked: {reply['user_code']}\n\nWaiting...", flush=True)

    interval = int(reply.get("interval", 5))
    deadline = time.time() + int(reply.get("expires_in", 300))
    while time.time() < deadline:
        time.sleep(interval)
        status, tokens = post_form(f"{AUTH_URL}/token", {
            "client_id": CLIENT_ID,
            "device_code": reply["device_code"],
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "code_verifier": verifier,
        })
        if status == 200:
            store_tokens(tokens)
            print("Linked to BMW.", flush=True)
            return
        error = tokens.get("error", "")
        if error == "slow_down":
            interval += 5
        elif error != "authorization_pending":
            raise LoginFailed(f"Sign-in failed: {error or status}")
    raise LoginFailed("The sign-in link expired.")


def valid_tokens(force=False):
    """Return usable tokens, renewing them when they are close to expiring."""
    tokens = load_json(token_path())
    if not tokens or not tokens.get("refresh_token"):
        raise LoginRequired("not linked to BMW yet")
    if not force and tokens["expires_at"] - time.time() > REFRESH_MARGIN:
        return tokens
    status, reply = post_form(f"{AUTH_URL}/token", {
        "grant_type": "refresh_token",
        "refresh_token": tokens["refresh_token"],
        "client_id": CLIENT_ID,
    })
    if status == 200:
        log.info("BMW sign-in renewed")
        return store_tokens(reply, tokens)
    if status in (400, 401):
        raise LoginRequired("BMW no longer accepts the saved sign-in")
    raise OSError(f"token renewal failed with HTTP {status}")


# ---------- vehicle data ----------

def number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def miles(item):
    value = number(item.get("value"))
    if value is None:
        return None
    unit = str(item.get("unit") or RAW_DISTANCE_UNIT).lower()
    return round(value / KM_PER_MILE if unit.startswith("k") else value)


def summarise(vin, raw):
    """Turn BMW's raw fields into the flat record the dashboard reads."""
    def item(name):
        return raw.get(name) or {}

    fuel = number(item("vehicle.drivetrain.fuelSystem.level").get("value"))
    litres = number(item("vehicle.drivetrain.fuelSystem.remainingFuel").get("value"))
    if fuel is None and litres is not None and TANK_LITRES:
        fuel = min(100, round(litres / TANK_LITRES * 100))

    doors = {}
    for key, label in DOORS.items():
        value = str(item(key).get("value")).upper()
        if value in ("OPEN", "TRUE"):
            doors[label] = True
        elif value in ("CLOSED", "FALSE"):
            doors[label] = False
    opened = [label for label, is_open in doors.items() if is_open]

    car = {
        "name": CAR_NAME,
        "vin": vin,
        "mileage": miles(item("vehicle.vehicle.travelledDistance")),
        "fuel_percent": fuel,
        "fuel_litres": litres,
        "fuel_range": miles(item("vehicle.drivetrain.fuelSystem.remainingFuelRange")),
        "distance_unit": "mi",
        "door_lock_state": item("vehicle.cabin.door.lock.status").get("value"),
        "openings": (", ".join(opened) + " open" if opened
                     else "All closed" if len(doors) == len(DOORS) else None),
        "battery_voltage": number(item("vehicle.electricalSystem.battery.voltage").get("value")),
        "last_updated": max((v["timestamp"] for v in raw.values() if v.get("timestamp")),
                            default=None),
    }
    if SHOW_LOCATION:
        prefix = "vehicle.cabin.infotainment.navigation.currentLocation."
        car["latitude"] = number(item(prefix + "latitude").get("value"))
        car["longitude"] = number(item(prefix + "longitude").get("value"))
    return car


class Store:
    """Latest value of every field, kept on disk so restarts lose nothing."""

    def __init__(self):
        self.path = DATA_DIR / "vehicles.json"
        self.lock = threading.Lock()
        self.cars = load_json(self.path) or {}
        self.status = "starting"

    def handle(self, payload):
        try:
            message = json.loads(payload)
            vin, fields = message["vin"], message["data"]
            updates = {k: v for k, v in fields.items() if isinstance(v, dict) and "value" in v}
        except (ValueError, KeyError, TypeError, AttributeError):
            log.warning("Ignored a message in an unexpected format")
            return
        with self.lock:
            car = self.cars.setdefault(vin, {})
            for key, new in updates.items():
                old_time = (car.get(key) or {}).get("timestamp") or ""
                if (new.get("timestamp") or old_time) >= old_time:
                    car[key] = new
            save_json(self.path, self.cars)
        log.info("Received %d value(s)", len(updates))

    def snapshot(self):
        with self.lock:
            return {
                "status": self.status,
                "vehicles": [summarise(vin, raw) for vin, raw in self.cars.items()],
                "timestamp": time.time(),
            }

    def raw(self):
        with self.lock:
            return sorted({key for car in self.cars.values() for key in car})


# ---------- streaming ----------

def stream_once(store, tokens):
    """Stream until the token is due for renewal or the connection drops.

    Returns "renew", "rejected" or "dropped".
    """
    done = threading.Event()
    result = ["dropped"]

    def on_connect(client, userdata, flags, reason, properties):
        if reason.is_failure:
            log.warning("BMW refused the stream: %s", reason)
            result[0] = "rejected"
            done.set()
        else:
            client.subscribe(f"{tokens['gcid']}/+", qos=1)

    def on_subscribe(client, userdata, mid, reasons, properties):
        if any(reason.is_failure for reason in reasons):
            log.warning("BMW refused the subscription. Is streaming switched on?")
            result[0] = "rejected"
            done.set()
        else:
            store.status = "connected"
            log.info("Connected to BMW, waiting for the car to send data")

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, protocol=mqtt.MQTTv311)
    client.tls_set()
    client.username_pw_set(tokens["gcid"], tokens["id_token"])
    client.on_connect = on_connect
    client.on_subscribe = on_subscribe
    client.on_message = lambda c, u, message: store.handle(message.payload)
    client.on_disconnect = lambda *args: done.set()
    client.connect(MQTT_HOST, MQTT_PORT, keepalive=KEEPALIVE)
    client.loop_start()
    try:
        if not done.wait(max(1, tokens["expires_at"] - time.time() - REFRESH_MARGIN)):
            result[0] = "renew"
    finally:
        client.on_disconnect = None
        client.disconnect()
        client.loop_stop()
    return result[0]


def stream_forever(store):
    backoff, force, asked = 10, False, False
    while True:
        started = time.time()
        try:
            tokens = valid_tokens(force)
            force = asked = False
            outcome = stream_once(store, tokens)
            if outcome == "renew":
                backoff = 10
                continue
            force = outcome == "rejected"
            store.status = outcome
        except LoginRequired as error:
            store.status = "login_required"
            force = False
            if not asked:  # ask once, not every few minutes forever
                log.warning("BMW sign-in needed: %s", error)
                try:
                    login()
                    continue
                except LoginFailed as failure:
                    asked = True
                    log.error("%s Restart the app to get a new link.", failure)
                except Exception as failure:
                    log.warning("Could not reach BMW to sign in: %s", failure)
            time.sleep(60)
            continue
        except Exception as error:  # keep serving the last known data
            store.status = "disconnected"
            log.warning("Connection problem: %s", error)
        if time.time() - started > 300:
            backoff = 10
        log.info("Trying again in %d seconds", backoff)
        time.sleep(backoff)
        backoff = min(backoff * 2, MAX_BACKOFF)


# ---------- web server ----------

def make_server(store, port=PORT):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?")[0]
            if path == "/":
                body = store.snapshot()
            elif path == "/fields":
                body = store.raw()
            else:
                self.send_error(404)
                return
            data = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    return ThreadingHTTPServer(("0.0.0.0", port), Handler)


def demo_store():
    store = Store()
    store.path = Path(tempfile.mkdtemp()) / "demo.json"
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    values = {
        "vehicle.vehicle.travelledDistance": (12345, "mi"),
        "vehicle.drivetrain.fuelSystem.level": (67, "%"),
        "vehicle.drivetrain.fuelSystem.remainingFuelRange": (290, "mi"),
        "vehicle.cabin.door.lock.status": ("SECURED", None),
        "vehicle.electricalSystem.battery.voltage": (12.6, "V"),
        **{key: ("CLOSED", None) for key in DOORS},
    }
    store.cars = {}
    store.handle(json.dumps({"vin": "DEMO0000000000000", "data": {
        key: {"value": value, "unit": unit, "timestamp": now}
        for key, (value, unit) in values.items()}}))
    store.status = "demo"
    return store


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    command = sys.argv[1] if len(sys.argv) == 2 else ""
    if command in ("login", "run") and not CLIENT_ID:
        sys.exit("Set BMW_CLIENT_ID first. The README explains where to get it.")
    if command == "login":
        try:
            login()
        except LoginFailed as error:
            sys.exit(str(error))
    elif command in ("run", "demo"):
        store = demo_store() if command == "demo" else Store()
        if command == "run":
            threading.Thread(target=stream_forever, args=(store,), daemon=True).start()
        log.info("Serving on port %d", PORT)
        make_server(store).serve_forever()
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
