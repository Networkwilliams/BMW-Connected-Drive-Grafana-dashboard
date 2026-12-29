"""End-to-end tests against a pretend BMW sign-in server and TLS MQTT broker."""
import asyncio
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

import paho.mqtt.client as mqtt
import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))
import bmw_cardata as app  # noqa: E402

VIN = "WBATEST0000000001"


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for(check, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        result = check()
        if result:
            return result
        time.sleep(0.1)
    raise AssertionError("timed out")


@pytest.fixture
def auth(monkeypatch, tmp_path):
    seen = []
    state = {"pending": 1, "refresh_status": 200, "expires_in": 3600}

    class Fake(BaseHTTPRequestHandler):
        def do_POST(self):
            form = {k: v[0] for k, v in parse_qs(
                self.rfile.read(int(self.headers["Content-Length"])).decode()).items()}
            seen.append((self.path, form))
            status = 200
            tokens = {"access_token": "a", "refresh_token": f"r{len(seen)}", "id_token": f"i{len(seen)}",
                      "gcid": "gcid1", "expires_in": state["expires_in"]}
            if self.path.endswith("/device/code"):
                body = {"device_code": "d", "user_code": "ABCD", "interval": 0, "expires_in": 30,
                        "verification_uri_complete": "https://example.test/?c=ABCD"}
            elif form["grant_type"] == "refresh_token":
                status = state["refresh_status"]
                body = tokens if status == 200 else {"error": "invalid_grant"}
            elif state["pending"]:
                state["pending"] -= 1
                status, body = 403, {"error": "authorization_pending"}
            else:
                body = tokens
            self.send_response(status)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(app, "AUTH_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setattr(app, "DATA_DIR", tmp_path)
    monkeypatch.setattr(app, "CLIENT_ID", "client")
    yield seen, state
    server.shutdown()


@pytest.fixture
def broker(monkeypatch, tmp_path):
    from amqtt.broker import Broker
    cert, key = tmp_path / "c.pem", tmp_path / "k.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
                    "-keyout", key, "-out", cert], check=True, capture_output=True)
    port = free_port()
    monkeypatch.setenv("SSL_CERT_FILE", str(cert))
    monkeypatch.setattr(app, "MQTT_HOST", "localhost")
    monkeypatch.setattr(app, "MQTT_PORT", port)
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()

    async def start():
        b = Broker({"listeners": {"default": {"type": "tcp", "bind": f"localhost:{port}", "ssl": True,
                                              "certfile": str(cert), "keyfile": str(key)}},
                    "plugins": {"amqtt.plugins.authentication.AnonymousAuthPlugin": {"allow_anonymous": True}}})
        await b.start()
        return b

    b = asyncio.run_coroutine_threadsafe(start(), loop).result(15)
    yield port
    asyncio.run_coroutine_threadsafe(b.shutdown(), loop).result(15)
    loop.call_soon_threadsafe(loop.stop)


def publish(port, values):
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    client.tls_set()
    client.connect("localhost", port)
    client.loop_start()
    client.publish(f"gcid1/{VIN}", json.dumps({"vin": VIN, "data": values}), qos=1).wait_for_publish(10)
    client.disconnect()
    client.loop_stop()


def fields(**values):
    return {k.replace("__", "."): v for k, v in values.items()}


def test_login_saves_private_tokens(auth, capsys):
    seen, _ = auth
    app.login()
    assert "https://example.test/?c=ABCD" in capsys.readouterr().out
    assert json.loads(app.token_path().read_text())["gcid"] == "gcid1"
    assert os.stat(app.token_path()).st_mode & 0o077 == 0
    assert seen[0][1]["code_challenge_method"] == "S256"
    assert "=" not in seen[0][1]["code_challenge"]


def test_tokens_renew_only_when_needed(auth):
    seen, state = auth
    app.store_tokens({"refresh_token": "old", "id_token": "x", "gcid": "gcid1", "expires_in": 3600})
    assert app.valid_tokens()["id_token"] == "x"
    assert not seen
    app.store_tokens({"refresh_token": "old", "id_token": "x", "gcid": "gcid1", "expires_in": 10})
    assert app.valid_tokens()["refresh_token"] == "r1"
    state["refresh_status"] = 400
    with pytest.raises(app.LoginRequired):
        app.valid_tokens(force=True)


def test_run_asks_for_sign_in_then_connects(auth, broker, capsys):
    store = app.Store()
    threading.Thread(target=app.stream_forever, args=(store,), daemon=True).start()
    wait_for(lambda: store.status == "connected")
    assert "https://example.test/?c=ABCD" in capsys.readouterr().out


def test_expired_sign_in_is_asked_only_once(auth, monkeypatch):
    class Stop(BaseException):
        pass

    calls, sleeps = [], []

    def fail():
        calls.append(1)
        raise app.LoginFailed("The sign-in link expired.")

    def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 3:
            raise Stop

    monkeypatch.setattr(app, "login", fail)
    monkeypatch.setattr(app.time, "sleep", sleep)
    store = app.Store()
    with pytest.raises(Stop):
        app.stream_forever(store)
    assert len(calls) == 1
    assert store.status == "login_required"


def test_not_linked(auth):
    with pytest.raises(app.LoginRequired):
        app.valid_tokens()


def test_stream_to_http(auth, broker):
    app.store_tokens({"refresh_token": "r", "id_token": "i", "gcid": "gcid1", "expires_in": 3600})
    store = app.Store()
    threading.Thread(target=app.stream_forever, args=(store,), daemon=True).start()
    wait_for(lambda: store.status == "connected")
    publish(broker, {
        "vehicle.vehicle.travelledDistance": {"value": "20000", "timestamp": "2026-01-01T10:00:00Z"},
        "vehicle.drivetrain.fuelSystem.level": {"value": 50, "unit": "%", "timestamp": "2026-01-01T10:00:00Z"},
        "vehicle.cabin.door.lock.status": {"value": "SECURED", "timestamp": "2026-01-01T10:01:00Z"}})
    wait_for(lambda: store.cars)
    server = app.make_server(store, 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with urllib.request.urlopen(f"http://127.0.0.1:{server.server_port}/") as r:
        body = json.load(r)
    server.shutdown()
    car = body["vehicles"][0]
    assert (car["mileage"], car["fuel_percent"], car["door_lock_state"]) == (20000, 50, "SECURED")
    assert car["last_updated"] == "2026-01-01T10:01:00Z"
    assert "latitude" not in car
    assert app.Store().cars == store.cars  # survives a restart


def test_stream_stops_in_time_to_renew(auth, broker, monkeypatch):
    monkeypatch.setattr(app, "REFRESH_MARGIN", 0)
    tokens = app.store_tokens({"refresh_token": "r", "id_token": "i", "gcid": "gcid1", "expires_in": 2})
    assert app.stream_once(app.Store(), tokens) == "renew"


@pytest.mark.parametrize("item,expected", [
    ({"value": 100, "unit": "km"}, 62), ({"value": 100, "unit": "mi"}, 100),
    ({"value": "100"}, 100), ({"value": "INVALID"}, None), ({}, None)])
def test_miles(item, expected):
    assert app.miles(item) == expected


def test_unlabelled_km(monkeypatch):
    monkeypatch.setattr(app, "RAW_DISTANCE_UNIT", "km")
    assert app.miles({"value": 100}) == 62


def test_fuel_from_litres(monkeypatch):
    monkeypatch.setattr(app, "TANK_LITRES", 50.0)
    raw = fields(vehicle__drivetrain__fuelSystem__remainingFuel={"value": 25})
    assert app.summarise(VIN, raw)["fuel_percent"] == 50


def test_doors_never_guessed():
    closed = {key: {"value": "CLOSED"} for key in app.DOORS}
    assert app.summarise(VIN, closed)["openings"] == "All closed"
    assert app.summarise(VIN, {**closed, "vehicle.body.trunk.isOpen": {"value": True}})["openings"] == "boot open"
    del closed["vehicle.body.hood.isOpen"]
    assert app.summarise(VIN, closed)["openings"] is None


def test_bad_and_old_messages(auth):
    store = app.Store()
    for bad in (b"no", b"[]", b"{}", b'{"vin":"x","data":3}'):
        store.handle(bad)
    assert store.cars == {}
    key = "vehicle.vehicle.travelledDistance"
    for value, stamp in ((2, "2026-01-02T00:00:00Z"), (1, "2026-01-01T00:00:00Z")):
        store.handle(json.dumps({"vin": VIN, "data": {key: {"value": value, "timestamp": stamp}}}))
    assert store.cars[VIN][key]["value"] == 2


def test_dashboard_uses_fields_we_serve():
    store = app.demo_store()
    snapshot = store.snapshot()
    panels = json.loads((ROOT / "grafana/dashboards/bmw-dashboard.json").read_text())["panels"]
    for panel in panels:
        target = panel["targets"][0]
        root = target["root_selector"]
        if target["url"].endswith("/history"):
            served = store.history[0]
        elif target["url"].endswith("/daily"):
            served = app.daily_miles(store.history)[0]
        else:
            served = snapshot[root][0] if root else snapshot
        for column in target["columns"]:
            assert served[column["selector"]] is not None, column


def test_tyres_and_services():
    prefix = app.WHEELS["Rear right"]
    raw = {prefix + "pressure": {"value": "200"}, prefix + "pressureTarget": {"value": "250"}}
    assert app.tyres(raw) == [{"wheel": "Rear right", "psi": 29.0, "target_psi": 36.3,
                               "celsius": None, "status": "Low"}]
    assert app.services({"vehicle.status.conditionBasedServices": {"value": "not json"}}) == []


def test_warnings():
    assert app.warnings({}) is None
    assert app.warnings({"value": "[]"}) == "None"
    assert app.warnings({"value": '[{"title": "Washer fluid low"}, {"odd": 1}]'}) == (
        "Washer fluid low, Unknown warning")


def test_empty_values_do_not_replace_good_ones(auth):
    store = app.Store()
    key = "vehicle.vehicle.travelledDistance"
    store.merge(VIN, {key: {"value": "5", "unit": "miles", "timestamp": "2026-01-01T00:00:00Z"}})
    store.merge(VIN, {key: {"value": None, "unit": None, "timestamp": None}})
    assert store.snapshot()["vehicles"][0]["mileage"] == 5


def test_history_only_grows_when_something_changes(auth):
    store = app.Store()
    key = "vehicle.vehicle.travelledDistance"
    for value, stamp in ((5, "10:00"), (5, "11:00"), (6, "12:00"), (7, "12:02")):
        store.merge(VIN, {key: {"value": value, "timestamp": f"2026-01-01T{stamp}:00Z"}})
    assert [(h["time"][11:16], h["mileage"]) for h in store.history] == [("10:00", 5), ("12:00", 7)]
    assert app.Store().history == store.history


def test_api_errors_are_not_retried_at_once(auth, monkeypatch):
    app.store_tokens({"refresh_token": "r", "access_token": "a", "expires_in": 3600})
    calls = []

    def refuse(request, timeout):
        calls.append(request.full_url)
        raise urllib.error.HTTPError(request.full_url, 403, "no", {}, None)

    monkeypatch.setattr(app.urllib.request, "urlopen", refuse)
    store = app.Store()
    store.api["vins"] = [VIN]
    app.poll_once(store)
    count = len(calls)
    app.poll_once(store)
    assert store.api_status == "error"
    assert len(calls) == count


def test_daily_limit(auth, monkeypatch):
    app.store_tokens({"refresh_token": "r", "access_token": "a", "expires_in": 3600})
    store = app.Store()
    store.api["calls"] = [time.time()] * app.API_DAILY_LIMIT
    monkeypatch.setattr(app.urllib.request, "urlopen", lambda *a, **k: pytest.fail("asked BMW anyway"))
    with pytest.raises(app.ApiError):
        app.api_call(store, "GET", "/x")


def test_car_picture_puts_the_driver_on_the_right_side(monkeypatch):
    raw = {"vehicle.cabin.door.row1.driver.isOpen": {"value": "OPEN"}}
    monkeypatch.setattr(app, "DRIVER_LEFT", False)
    assert app.graphic(raw)["front_right_door"] == "Open"
    monkeypatch.setattr(app, "DRIVER_LEFT", True)
    assert app.graphic(raw)["front_left_door"] == "Open"
    assert set(app.graphic({}).values()) == {"Unknown", "-"}


def test_daily_miles():
    rows = [("2026-01-01T09:00:00Z", 100), ("2026-01-01T18:00:00Z", 130), ("2026-01-03T09:00:00Z", 150)]
    assert app.daily_miles([{"vin": VIN, "time": t, "mileage": m} for t, m in rows]) == [
        {"time": "2026-01-01T12:00:00Z", "miles": 30}, {"time": "2026-01-03T12:00:00Z", "miles": 20}]
