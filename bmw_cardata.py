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
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import paho.mqtt.client as mqtt

log = logging.getLogger("bmw")

DATA_DIR = Path(os.environ.get("DATA_DIR", "data"))
CLIENT_ID = os.environ.get("BMW_CLIENT_ID", "").strip()
PORT = int(os.environ.get("PORT", "8898"))
CAR_NAME = os.environ.get("CAR_NAME", "BMW")
TANK_LITRES = float(os.environ.get("TANK_LITRES") or 0)
# Which side the driver sits, so doors light up on the right side of the picture
DRIVER_LEFT = os.environ.get("DRIVER_SIDE", "right").lower() == "left"
SHOW_LOCATION = os.environ.get("SHOW_LOCATION", "false").lower() == "true"
# BMW often sends distances without a unit. This says what to assume then.
RAW_DISTANCE_UNIT = os.environ.get("RAW_DISTANCE_UNIT", "mi").lower()

AUTH_URL = os.environ.get("BMW_AUTH_URL", "https://customer.bmwgroup.com/gcdm/oauth")
API_URL = os.environ.get("BMW_API_URL", "https://api-cardata.bmwgroup.com")
# BMW allows 50 requests a day. Hourly polling uses about 27.
API_POLL_MINUTES = max(30, int(os.environ.get("API_POLL_MINUTES") or 60))
API_DAILY_LIMIT = 45
MQTT_HOST = os.environ.get("BMW_MQTT_HOST", "customer.streaming-cardata.bmwgroup.com")
MQTT_PORT = int(os.environ.get("BMW_MQTT_PORT", "9000"))
SCOPE = "authenticate_user openid cardata:streaming:read cardata:api:read"

REFRESH_MARGIN = 300  # renew tokens this many seconds before they expire
KEEPALIVE = 30        # BMW drops connections that are quiet for 60 seconds
MAX_BACKOFF = 600
KM_PER_MILE = 1.609344
KPA_PER_PSI = 6.894757
HISTORY_GAP = 300      # seconds between history rows; closer readings share a row
HISTORY_ROWS = 10000

DOORS = {
    "vehicle.cabin.door.row1.driver.isOpen": "front driver door",
    "vehicle.cabin.door.row1.passenger.isOpen": "front passenger door",
    "vehicle.cabin.door.row2.driver.isOpen": "rear driver-side door",
    "vehicle.cabin.door.row2.passenger.isOpen": "rear passenger-side door",
    "vehicle.body.trunk.isOpen": "boot",
    "vehicle.body.hood.isOpen": "bonnet",
}

WINDOWS = {
    "vehicle.cabin.window.row1.driver.status": "front driver window",
    "vehicle.cabin.window.row1.passenger.status": "front passenger window",
    "vehicle.cabin.window.row2.driver.status": "rear driver-side window",
    "vehicle.cabin.window.row2.passenger.status": "rear passenger-side window",
}
SUNROOF = "vehicle.cabin.sunroof.status"
WHEELS = {
    "Front left": "vehicle.chassis.axle.row1.wheel.left.tire.",
    "Front right": "vehicle.chassis.axle.row1.wheel.right.tire.",
    "Rear left": "vehicle.chassis.axle.row2.wheel.left.tire.",
    "Rear right": "vehicle.chassis.axle.row2.wheel.right.tire.",
}
LOCATION = "vehicle.cabin.infotainment.navigation.currentLocation."

# Fields requested from the API every hour. BMW rejects the whole request if a
# name is not in its catalogue, so check new ones there first.
API_FIELDS = [
    "vehicle.vehicle.travelledDistance",
    "vehicle.vehicle.averageWeeklyDistanceShortTerm",
    "vehicle.vehicle.antiTheftAlarmSystem.alarm.armStatus",
    "vehicle.vehicle.preConditioning.activity",
    "vehicle.isMoving",
    "vehicle.drivetrain.fuelSystem.level",
    "vehicle.drivetrain.fuelSystem.remainingFuel",
    "vehicle.drivetrain.lastRemainingRange",
    "vehicle.drivetrain.totalRemainingRange",
    "vehicle.drivetrain.internalCombustionEngine.engine.ect",
    "vehicle.electricalSystem.battery.voltage",
    "vehicle.electricalSystem.battery.stateOfCharge",
    "vehicle.electricalSystem.battery48V.stateOfHealth.displayed",
    "vehicle.cabin.door.lock.status",
    SUNROOF,
    *DOORS,
    *WINDOWS,
    *(prefix + part for prefix in WHEELS.values()
      for part in ("pressure", "pressureTarget", "temperature")),
    *([LOCATION + "latitude", LOCATION + "longitude"] if SHOW_LOCATION else []),
]
# Fetched once a day, and kept apart so a problem here can't stop the rest.
SERVICE_FIELDS = [
    "vehicle.status.conditionBasedServices",
    "vehicle.status.checkControlMessages",
    "vehicle.status.serviceDistance.next",
]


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


token_lock = threading.Lock()


def valid_tokens(force=False):
    """Return usable tokens, renewing them when they are close to expiring."""
    # Each renewal replaces the last one, so two at once would break the sign-in.
    with token_lock:
        return _valid_tokens(force)


def _valid_tokens(force):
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


def entries(item):
    """Decode a BMW list, which arrives as JSON text. None if there isn't one."""
    value = item.get("value")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    return [e for e in value if isinstance(e, dict)] if isinstance(value, list) else None


def warnings(item):
    found = entries(item)
    if found is None:
        return None
    texts = [next((str(e[k]) for k in ("title", "message", "text", "description", "id") if e.get(k)),
                  "Unknown warning") for e in found]
    return ", ".join(dict.fromkeys(texts)) or "None"


def services(raw):
    return [{
        "item": e.get("title") or f"Service item {e.get('id', '')}",
        "status": str(e.get("status") or "UNKNOWN").upper(),
        "due": e.get("date"),
        "distance": e.get("unitOfLengthRemaining"),
    } for e in entries(raw.get("vehicle.status.conditionBasedServices") or {}) or []]


def tyres(raw):
    rows = []
    for wheel, prefix in WHEELS.items():
        pressure, target, heat = (number((raw.get(prefix + part) or {}).get("value"))
                                  for part in ("pressure", "pressureTarget", "temperature"))
        if pressure is None:
            continue
        psi = round(pressure / KPA_PER_PSI, 1)
        goal = round(target / KPA_PER_PSI, 1) if target else None
        rows.append({"wheel": wheel, "psi": psi, "target_psi": goal, "celsius": heat,
                     "status": None if goal is None else "Low" if psi < goal - 3 else "OK"})
    return rows


def graphic(raw):
    """Text for every part of the car picture, so a missing value shows as unknown."""
    def opening(key):
        value = str((raw.get(key) or {}).get("value")).upper()
        return ("Open" if value in ("OPEN", "TRUE", "INTERMEDIATE")
                else "Closed" if value in ("CLOSED", "FALSE") else "Unknown")

    part = {"bonnet": opening("vehicle.body.hood.isOpen"), "boot": opening("vehicle.body.trunk.isOpen"),
            "lock": (raw.get("vehicle.cabin.door.lock.status") or {}).get("value") or "Unknown"}
    sides = {"left": "driver", "right": "passenger"}
    if not DRIVER_LEFT:
        sides = {"left": "passenger", "right": "driver"}
    for row, end in (("row1", "front"), ("row2", "rear")):
        for side, seat in sides.items():
            part[f"{end}_{side}_door"] = opening(f"vehicle.cabin.door.{row}.{seat}.isOpen")
            part[f"{end}_{side}_window"] = opening(f"vehicle.cabin.window.{row}.{seat}.status")
    known = {t["wheel"]: t for t in tyres(raw)}
    for wheel in WHEELS:
        name, tyre = wheel.lower().replace(" ", "_"), known.get(wheel)
        part[name + "_tyre"] = f"{tyre['psi']:.0f} psi" if tyre else "-"
        part[name + "_status"] = (tyre and tyre["status"]) or "Unknown"
    return part


def daily_miles(history):
    """Miles driven each day, worked out from the mileage history."""
    days, last = {}, {}
    for row in history:
        if "mileage" not in row:
            continue
        before = last.get(row["vin"], row["mileage"])
        day = row["time"][:10] + "T00:00:00Z"
        days[day] = days.get(day, 0) + max(0, row["mileage"] - before)
        last[row["vin"]] = row["mileage"]
    return [{"time": day, "miles": total} for day, total in sorted(days.items())]


def summarise(vin, raw):
    """Turn BMW's raw fields into the flat record the dashboard reads."""
    def item(name):
        return raw.get(name) or {}

    def closed_state(labels, optional=()):
        """Say what is open, or None unless everything has reported."""
        states = {}
        for key, label in labels.items():
            value = str(item(key).get("value")).upper()
            if value in ("OPEN", "TRUE", "INTERMEDIATE"):
                states[label] = True
            elif value in ("CLOSED", "FALSE"):
                states[label] = False
            elif key in optional:
                states[label] = False
        opened = [label for label, is_open in states.items() if is_open]
        if opened:
            return ", ".join(opened) + " open"
        return "All closed" if len(states) == len(labels) else None

    fuel = number(item("vehicle.drivetrain.fuelSystem.level").get("value"))
    litres = number(item("vehicle.drivetrain.fuelSystem.remainingFuel").get("value"))
    if fuel is None and litres is not None and TANK_LITRES:
        fuel = min(100, round(litres / TANK_LITRES * 100))

    moving = str(item("vehicle.isMoving").get("value")).upper()
    ranges = ("vehicle.drivetrain.lastRemainingRange", "vehicle.drivetrain.totalRemainingRange")

    car = {
        "name": CAR_NAME,
        "vin": vin,
        "mileage": miles(item("vehicle.vehicle.travelledDistance")),
        "fuel_percent": fuel,
        "fuel_litres": litres,
        "fuel_range": next((m for m in (miles(item(name)) for name in ranges) if m is not None), None),
        "distance_unit": "mi",
        "door_lock_state": item("vehicle.cabin.door.lock.status").get("value"),
        "openings": closed_state(DOORS),
        "windows": closed_state({**WINDOWS, SUNROOF: "sunroof"}, optional=(SUNROOF,)),
        "alarm": item("vehicle.vehicle.antiTheftAlarmSystem.alarm.armStatus").get("value"),
        "moving": ("Driving" if moving in ("TRUE", "ASN_ISTRUE")
                   else "Parked" if moving in ("FALSE", "ASN_ISFALSE") else None),
        "climate": item("vehicle.vehicle.preConditioning.activity").get("value"),
        "battery_voltage": number(item("vehicle.electricalSystem.battery.voltage").get("value")),
        "battery_percent": number(item("vehicle.electricalSystem.battery.stateOfCharge").get("value")),
        "battery_48v_health": number(
            item("vehicle.electricalSystem.battery48V.stateOfHealth.displayed").get("value")),
        "coolant_celsius": number(
            item("vehicle.drivetrain.internalCombustionEngine.engine.ect").get("value")),
        "weekly_miles": miles(item("vehicle.vehicle.averageWeeklyDistanceShortTerm")),
        "service_miles": miles(item("vehicle.status.serviceDistance.next")),
        "warnings": warnings(item("vehicle.status.checkControlMessages")),
        "last_updated": max((v["timestamp"] for v in raw.values() if v.get("timestamp")),
                            default=None),
    }
    if SHOW_LOCATION:
        car["latitude"] = number(item(LOCATION + "latitude").get("value"))
        car["longitude"] = number(item(LOCATION + "longitude").get("value"))
    return car


class Store:
    """Latest value of every field, kept on disk so restarts lose nothing."""

    def __init__(self):
        self.path = DATA_DIR / "vehicles.json"
        self.lock = threading.Lock()
        self.cars = load_json(self.path) or {}
        self.history_path = DATA_DIR / "history.json"
        self.history = load_json(self.history_path) or []
        self.api = load_json(DATA_DIR / "api.json") or {}
        self.api_status = self.api.get("status", "waiting")
        self.status = "starting"

    def handle(self, payload):
        try:
            message = json.loads(payload)
            vin, fields = message["vin"], message["data"]
            self.merge(vin, fields)
        except (ValueError, KeyError, TypeError, AttributeError):
            log.warning("Ignored a message in an unexpected format")

    def merge(self, vin, fields):
        """Keep the newest value of each field, whether streamed or requested."""
        updates = {k: v for k, v in fields.items()
                   if isinstance(v, dict) and v.get("value") not in (None, "")}
        if not updates:
            return
        with self.lock:
            car = self.cars.setdefault(vin, {})
            for key, new in updates.items():
                old_time = (car.get(key) or {}).get("timestamp") or ""
                if (new.get("timestamp") or old_time) >= old_time:
                    car[key] = new
            save_json(self.path, self.cars)
            self.record(vin)
        log.info("Received %d value(s)", len(updates))

    def record(self, vin):
        """Add a history row if anything we graph has changed."""
        car = summarise(vin, self.cars[vin])
        row = {k: car[k] for k in ("mileage", "fuel_percent", "fuel_litres", "battery_voltage")}
        row.update({t["wheel"].lower().replace(" ", "_") + "_psi": t["psi"]
                    for t in tyres(self.cars[vin])})
        row = {k: v for k, v in row.items() if v is not None}
        try:
            when = datetime.fromisoformat(car["last_updated"]).timestamp()
        except (TypeError, ValueError):
            when = time.time()
        last = next((h for h in reversed(self.history) if h["vin"] == vin), None)
        if not row or (last and all(last.get(k) == v for k, v in row.items())):
            return
        if last and when - last["seconds"] < HISTORY_GAP:
            last.update(row)
        else:
            stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(when))
            self.history.append({"time": stamp, "seconds": when, "vin": vin, **row})
            del self.history[:-HISTORY_ROWS]
        save_json(self.history_path, self.history)

    def save_api(self):
        save_json(DATA_DIR / "api.json", self.api)

    def snapshot(self):
        with self.lock:
            return {
                "status": self.status,
                "api_status": self.api_status,
                "vehicles": [{**summarise(vin, raw), **self.api.get("details", {}).get(vin, {})}
                             for vin, raw in self.cars.items()],
                "graphic": [graphic(raw) for raw in self.cars.values()] or [graphic({})],
                "tyres": [row for raw in self.cars.values() for row in tyres(raw)],
                "services": [row for raw in self.cars.values() for row in services(raw)],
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


# ---------- API requests ----------

class ApiError(Exception):
    def __init__(self, status, detail):
        super().__init__(f"HTTP {status} {detail}".strip())
        self.status = status


def api_call(store, method, path, query=None, body=None):
    """Make one CarData API request, staying under BMW's daily limit."""
    token = valid_tokens()["access_token"]
    calls = [t for t in store.api.get("calls", []) if t > time.time() - 86400]
    if len(calls) >= API_DAILY_LIMIT:
        raise ApiError(429, "daily limit reached")
    store.api["calls"] = [*calls, time.time()]
    store.save_api()
    request = urllib.request.Request(
        API_URL + path + ("?" + urllib.parse.urlencode(query) if query else ""),
        method=method, data=json.dumps(body).encode() if body else None,
        headers={"Authorization": f"Bearer {token}", "x-version": "v1",
                 "Accept": "application/json", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            text = response.read()
            return json.loads(text) if text else {}
    except urllib.error.HTTPError as error:
        try:
            detail = json.loads(error.read()).get("exveErrorId", "")
        except (ValueError, AttributeError):
            detail = ""
        raise ApiError(error.code, detail) from None


def container(store, name, fields):
    """Return the ID of our BMW "container": the list of fields to request."""
    known = store.api.setdefault("containers", {})
    if known.get(name, {}).get("fields") == fields:
        return known[name]["id"]
    listed = api_call(store, "GET", "/customers/containers")
    for old in listed.get("containers", []) if isinstance(listed, dict) else listed:
        if old.get("name") == name and old.get("state", "ACTIVE") == "ACTIVE":
            api_call(store, "DELETE", f"/customers/containers/{old['containerId']}")
    made = api_call(store, "POST", "/customers/containers", body={
        "name": name, "purpose": "Home dashboard", "technicalDescriptors": fields})
    known[name] = {"id": made["containerId"], "fields": fields}
    store.save_api()
    return made["containerId"]


def fetch(store, vin, name, fields):
    container_id = container(store, name, fields)
    try:
        reply = api_call(store, "GET", f"/customers/vehicles/{vin}/telematicData",
                         query={"containerId": container_id})
    except ApiError as error:
        if error.status in (400, 404):  # gone at BMW's end: make a new one next time
            store.api["containers"].pop(name, None)
        raise
    store.merge(vin, reply.get("telematicData") or {})


def find_vins(store):
    reply = api_call(store, "GET", "/customers/vehicles/mappings")
    cars = reply if isinstance(reply, list) else reply.get("mappings") or reply.get("vehicles") or [reply]
    return [c["vin"] for c in cars if c.get("vin") and c.get("mappingType", "PRIMARY") == "PRIMARY"]


def fetch_details(store, vin):
    data = api_call(store, "GET", f"/customers/vehicles/{vin}/basicData")
    details = store.api.setdefault("details", {}).setdefault(vin, {})
    details["model"] = data.get("modelName") or data.get("series")
    details["colour"] = data.get("colourDescription")
    details["built"] = str(data.get("constructionDate") or "")[:10] or None


def fetch_tyre_health(store, vin):
    data = api_call(store, "GET", f"/customers/vehicles/{vin}/smartMaintenanceTyreDiagnosis")
    mounted = (data.get("passengerCar") or {}).get("mountedTyres") or {}
    details = store.api.setdefault("details", {}).setdefault(vin, {})
    details["tyre_health"] = (mounted.get("aggregatedQualityStatus") or {}).get("value")


def poll_once(store):
    """Make whichever requests are due. One failing doesn't stop the others."""
    day = 86400
    due = store.api.setdefault("last", {})

    def run(job, every, action):
        if time.time() - due.get(job, 0) < every:
            return
        due[job] = time.time()  # also when it fails, so errors can't use up the limit
        try:
            action()
            store.api_status = "ok"
        except LoginRequired:
            due.pop(job)
            raise
        except Exception as error:
            log.warning("BMW request (%s) failed: %s", job.split()[0], error)
            store.api_status = "limit" if getattr(error, "status", 0) == 429 else "error"
        finally:
            store.api["status"] = store.api_status
            store.save_api()

    def vehicles():
        store.api["vins"] = find_vins(store)

    run("vehicles", 7 * day if store.api.get("vins") else 3600, vehicles)
    for vin in store.api.get("vins", []):
        run(f"tyres {vin}", day, lambda vin=vin: fetch_tyre_health(store, vin))
        run(f"details {vin}", 7 * day, lambda vin=vin: fetch_details(store, vin))
        run(f"service {vin}", day, lambda vin=vin: fetch(store, vin, "Home dashboard service", SERVICE_FIELDS))
        run(f"data {vin}", API_POLL_MINUTES * 60, lambda vin=vin: fetch(store, vin, "Home dashboard", API_FIELDS))


def poll_forever(store):
    while True:
        try:
            poll_once(store)
        except LoginRequired:
            store.api_status = "waiting"  # the stream thread asks for the sign-in
            time.sleep(60 if token_path().exists() else 5)
            continue
        except Exception as error:
            log.warning("BMW requests stopped briefly: %s", error)
        time.sleep(60)


# ---------- web server ----------

def make_server(store, port=PORT):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?")[0]
            if path == "/":
                body = store.snapshot()
            elif path == "/fields":
                body = store.raw()
            elif path == "/history":
                with store.lock:
                    body = list(store.history)
            elif path == "/daily":
                with store.lock:
                    body = daily_miles(store.history)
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

    return ThreadingHTTPServer(("0.0.0.0", port), Handler)  # noqa: S104 - limited by Docker's port setting


def demo_store():
    store = Store()
    folder = Path(tempfile.mkdtemp())
    store.path, store.history_path = folder / "demo.json", folder / "history.json"
    store.history, store.api = [], {"details": {"DEMO0000000000000": {
        "model": "M340i", "colour": "Demo blue", "built": "2021-01-01", "tyre_health": "OK"}}}
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    values = {
        "vehicle.vehicle.travelledDistance": (12345, "mi"),
        "vehicle.drivetrain.fuelSystem.level": (67, "%"),
        "vehicle.drivetrain.lastRemainingRange": (290, "miles"),
        "vehicle.cabin.door.lock.status": ("SECURED", None),
        "vehicle.electricalSystem.battery.voltage": (12.6, "V"),
        "vehicle.electricalSystem.battery.stateOfCharge": (88, "%"),
        "vehicle.electricalSystem.battery48V.stateOfHealth.displayed": (97, "%"),
        "vehicle.drivetrain.internalCombustionEngine.engine.ect": (84, "Celsius"),
        "vehicle.vehicle.averageWeeklyDistanceShortTerm": (110, "miles"),
        "vehicle.vehicle.antiTheftAlarmSystem.alarm.armStatus": ("doorsTiltCabin", None),
        "vehicle.vehicle.preConditioning.activity": ("standby", None),
        "vehicle.isMoving": ("false", None),
        "vehicle.status.serviceDistance.next": (6200, "miles"),
        "vehicle.status.checkControlMessages": ("[]", None),
        "vehicle.status.conditionBasedServices": (json.dumps([
            {"id": 1, "title": "Engine oil", "status": "OK", "date": "2027-09",
             "unitOfLengthRemaining": "6200"},
            {"id": 3, "title": "Brake fluid", "status": "PENDING", "date": "2027-01"}]), None),
        **dict.fromkeys((*DOORS, *WINDOWS), ("CLOSED", None)),
        **{prefix + part: value for prefix in WHEELS.values() for part, value in (
            ("pressure", (248, "kPa")), ("pressureTarget", (250, "kPa")), ("temperature", (12, "Celsius")))},
    }
    store.cars = {}
    store.handle(json.dumps({"vin": "DEMO0000000000000", "data": {
        key: {"value": value, "unit": unit, "timestamp": now}
        for key, (value, unit) in values.items()}}))
    # A made-up month, so the graphs have something to show
    today, latest = store.history[-1]["seconds"], store.history[-1]
    trips = [18, 0, 24, 31, 6, 0, 52, 14, 22, 0, 19, 27, 88, 9]
    miles_left, fuel, past = latest["mileage"], latest["fuel_percent"], []
    for age in range(1, 31):
        miles_left -= trips[age % 14]
        fuel = fuel + trips[age % 14] / 4
        fuel = fuel - 75 if fuel > 98 else fuel
        when = today - age * 86400
        past.append({**latest, "seconds": when, "mileage": miles_left, "fuel_percent": round(fuel),
                     "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(when)),
                     "battery_voltage": round(12.4 + (age * 7 % 5) / 10, 1),
                     **{k: round(v - (age * (i + 3) % 7) / 5, 1)
                        for i, (k, v) in enumerate(latest.items()) if k.endswith("_psi")}})
    store.history = past[::-1] + store.history
    store.status = store.api_status = "demo"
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
            threading.Thread(target=poll_forever, args=(store,), daemon=True).start()
        log.info("Serving on port %d", PORT)
        make_server(store).serve_forever()
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
