"""A pretend BMW: sign-in server plus a TLS message broker that checks tokens.

Used by tests/docker-compose.mock.yml. All data in it is made up.
"""
import asyncio
import json
import os
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

import paho.mqtt.client as mqtt
from amqtt.broker import Broker
from amqtt.plugins.base import BaseAuthPlugin

HOST = os.environ.get("MOCK_HOST", "localhost")
CERTS = os.environ.get("MOCK_CERTS", "/certs")
VIN = "WBAMOCK0000000001"
GCID = "mock-gcid"
# The app renews 300 seconds early, so this makes it renew after 5 seconds.
TOKEN_LIFETIME = 305

stats = {"sign_ins": 0, "renewals": 0, "accepted": 0, "refused": 0,
         "api_calls": 0, "containers_made": 0, "api_errors": []}
containers = {}
current = {"polls": 0, "refresh": None, "id": None, "challenge": None}


def new_tokens():
    count = stats["sign_ins"] + stats["renewals"]
    current.update(refresh=f"refresh-{count}", id=f"id-{count}")
    return {"access_token": "access", "refresh_token": current["refresh"],
            "id_token": current["id"], "gcid": GCID, "expires_in": TOKEN_LIFETIME}


def answer(path, form):
    """Return (status, body) the way BMW's sign-in service does."""
    if form.get("client_id") != "mock-client":
        return 401, {"error": "invalid_client"}
    if path == "/device/code":
        current.update(polls=0, challenge=form.get("code_challenge"))
        return 200, {"device_code": "device", "user_code": "MOCK", "interval": 1,
                     "expires_in": 60, "verification_uri_complete": "https://bmw.example/?code=MOCK"}
    if form.get("grant_type") == "refresh_token":
        if form.get("refresh_token") != current["refresh"]:
            return 400, {"error": "invalid_grant"}
        stats["renewals"] += 1
        return 200, new_tokens()
    if not current["challenge"] or not form.get("code_verifier"):
        return 400, {"error": "invalid_request"}
    current["polls"] += 1
    if current["polls"] < 3:  # the "user" takes a moment to sign in
        return 403, {"error": "authorization_pending"}
    stats["sign_ins"] += 1
    return 200, new_tokens()


def api_values():
    """What the car last told BMW. Values are text here, as in the real API."""
    wheels = {f"vehicle.chassis.axle.{row}.wheel.{side}.tire.{part}": value
              for row in ("row1", "row2") for side in ("left", "right")
              for part, value in (("pressure", ("248", "kPa")), ("pressureTarget", ("250", "kPa")),
                                  ("temperature", ("12.0", "Celsius")))}
    wheels["vehicle.chassis.axle.row2.wheel.right.tire.pressure"] = ("200", "kPa")
    return {
        **wheels,
        "vehicle.drivetrain.lastRemainingRange": ("290.4", "miles"),
        "vehicle.electricalSystem.battery.voltage": ("12.6", "V"),
        "vehicle.electricalSystem.battery.stateOfCharge": ("88", "%"),
        "vehicle.drivetrain.internalCombustionEngine.engine.ect": (None, None),
        "vehicle.vehicle.antiTheftAlarmSystem.alarm.armStatus": ("doorsTiltCabin", None),
        "vehicle.isMoving": ("false", None),
        "vehicle.vehicle.averageWeeklyDistanceShortTerm": ("110", "miles"),
        **{f"vehicle.cabin.window.{row}.{side}.status": ("CLOSED", None)
           for row in ("row1", "row2") for side in ("driver", "passenger")},
        "vehicle.status.serviceDistance.next": ("6200", "miles"),
        "vehicle.status.checkControlMessages": ("[]", None),
        "vehicle.status.conditionBasedServices": (json.dumps([
            {"id": 1, "title": "Engine oil", "status": "OK", "date": "2027-09", "unitOfLengthRemaining": "6200"},
            {"id": 3, "title": "Brake fluid", "status": "OVERDUE", "date": "2026-11"}]), None),
    }


def api_answer(method, path, body):
    path, _, query = path.partition("?")
    if path == "/customers/vehicles/mappings":
        return 200, [{"vin": VIN, "mappingType": "PRIMARY"}]
    if path == "/customers/containers":
        if method == "GET":
            return 200, {"containers": []}
        stats["containers_made"] += 1
        name = f"C{stats['containers_made']}"
        containers[name] = body["technicalDescriptors"]
        return 201, {"containerId": name}
    if path == f"/customers/vehicles/{VIN}/telematicData":
        wanted = containers.get(parse_qs(query).get("containerId", [""])[0])
        if wanted is None:
            return 404, {"exveErrorId": "CU-404"}
        return 200, {"telematicData": {
            key: {"value": value, "unit": unit, "timestamp": "2026-01-01T09:00:00.000Z" if value else None}
            for key, (value, unit) in api_values().items() if key in wanted}}
    if path == f"/customers/vehicles/{VIN}/basicData":
        return 200, {"modelName": "Mock M340i", "colourDescription": "Mock blue",
                     "constructionDate": "2021-01-01T00:00:00Z"}
    if path == f"/customers/vehicles/{VIN}/smartMaintenanceTyreDiagnosis":
        return 200, {"passengerCar": {"mountedTyres": {"aggregatedQualityStatus": {"value": "OK"}}}}
    return 404, {"exveErrorId": "CU-404"}


class SignIn(BaseHTTPRequestHandler):
    def reply(self, status, body):
        self.send_response(status)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def api(self, method, body=None):
        stats["api_calls"] += 1
        good = self.headers["Authorization"] == "Bearer access" and self.headers["x-version"] == "v1"
        status, reply = api_answer(method, self.path, body) if good else (401, {"exveErrorId": "CU-100"})
        if status >= 400:
            stats["api_errors"].append(f"{method} {self.path} {status}")
        self.reply(status, reply)

    def do_GET(self):
        if self.path.startswith("/customers/"):
            self.api("GET")
        else:
            self.reply(200, stats)

    def do_POST(self):
        text = self.rfile.read(int(self.headers["Content-Length"])).decode()
        if self.path.startswith("/customers/"):
            self.api("POST", json.loads(text))
            return
        self.reply(*answer(self.path, {k: v[0] for k, v in parse_qs(text).items()}))

    def log_message(self, *args):
        pass


class TokenAuth(BaseAuthPlugin):
    """Accept only the newest token, as the app must present after renewing."""

    async def authenticate(self, *, session):
        if session.username == "publisher":
            return True
        good = session.username == GCID and session.password == current["id"]
        stats["accepted" if good else "refused"] += 1
        return good


def car_data():
    values = {
        "vehicle.vehicle.travelledDistance": (20000, "mi"),
        "vehicle.drivetrain.fuelSystem.level": (55, "%"),
        "vehicle.cabin.door.lock.status": ("SECURED", None),
        **{key: ("CLOSED", None) for key in (
            "vehicle.cabin.door.row1.driver.isOpen", "vehicle.cabin.door.row1.passenger.isOpen",
            "vehicle.cabin.door.row2.driver.isOpen", "vehicle.cabin.door.row2.passenger.isOpen",
            "vehicle.body.trunk.isOpen", "vehicle.body.hood.isOpen")},
    }
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return json.dumps({"vin": VIN, "data": {
        key: {"value": value, "unit": unit, "timestamp": now}
        for key, (value, unit) in values.items()}})


def publish_forever():
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    client.username_pw_set("publisher", "publisher")
    client.tls_set(f"{CERTS}/cert.pem")
    client.connect(HOST, 9000)
    client.loop_start()
    while True:
        client.publish(f"{GCID}/{VIN}", car_data(), qos=1)
        time.sleep(1)


async def serve():
    broker = Broker({
        "listeners": {"default": {"type": "tcp", "bind": "0.0.0.0:9000", "ssl": True,
                                  "certfile": f"{CERTS}/cert.pem", "keyfile": f"{CERTS}/key.pem"}},
        "plugins": {"mock_bmw.TokenAuth": {}}})
    await broker.start()
    threading.Thread(target=publish_forever, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", 8080), SignIn)
    await asyncio.to_thread(server.serve_forever)


def main():
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
                    "-subj", f"/CN={HOST}", "-addext", f"subjectAltName=DNS:{HOST}",
                    "-keyout", f"{CERTS}/key.pem", "-out", f"{CERTS}/cert.pem"],
                   check=True, capture_output=True)
    asyncio.run(serve())
