"""Check that BMW's real servers answer. Needs no account and sends no login."""
import socket
import ssl
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
import bmw_cardata as app  # noqa: E402

ok = True
try:
    # A made-up client ID: BMW should answer, and say no.
    status, reply = app.post_form(f"{app.AUTH_URL}/device/code", {
        "client_id": "00000000-0000-0000-0000-000000000000", "response_type": "device_code",
        "scope": app.SCOPE, "code_challenge": "x" * 43, "code_challenge_method": "S256"})
    good = 400 <= status < 500 and "error" in reply
    print("PASS" if good else "FAIL", f"sign-in server answered: HTTP {status} {reply.get('error', '')}")
    ok &= good
except OSError as error:
    ok = False
    print("FAIL sign-in server:", error)
try:
    with socket.create_connection((app.MQTT_HOST, app.MQTT_PORT), timeout=15) as raw:
        with ssl.create_default_context().wrap_socket(raw, server_hostname=app.MQTT_HOST) as secure:
            print("PASS stream server answered securely:", secure.version())
except OSError as error:
    ok = False
    print("FAIL stream server:", error)
sys.exit(not ok)
