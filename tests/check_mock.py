"""Check the running app against the mock BMW. Usage: check_mock.py [restarted]"""
import json
import sys
import time
import urllib.request


def get(url):
    try:
        with urllib.request.urlopen(url, timeout=3) as response:
            return json.load(response)
    except OSError:
        return {}


def main():
    restarted = "restarted" in sys.argv
    end = time.time() + 60
    while True:
        app, bmw = get("http://localhost:8898/"), get("http://localhost:8080/")
        car = (app.get("vehicles") or [{}])[0]
        checks = {
            "app is connected": app.get("status") == "connected",
            "mileage arrived": car.get("mileage") == 20000,
            "fuel arrived": car.get("fuel_percent") == 55,
            "lock state arrived": car.get("door_lock_state") == "SECURED",
            "range arrived from the API": car.get("fuel_range") == 290,
            "tyres arrived from the API": len(app.get("tyres", [])) == 4,
            "services arrived from the API": len(app.get("services", [])) == 2,
            "live data beats older API data": car.get("last_updated", "") > "2026-01-02",
            "API status is ok": app.get("api_status") == "ok",
            "history is recorded": bool(get("http://localhost:8898/history")),
            "no API errors": bmw.get("api_errors") == [],
            "API requests not repeated": bmw.get("api_calls") == 9 and bmw.get("containers_made") == 2,
            "signed in exactly once": bmw.get("sign_ins") == 1,
            "no refused connections": bmw.get("refused") == 0,
        }
        if not restarted:
            checks["renewed its token and reconnected"] = (
                bmw.get("renewals", 0) >= 1 and bmw.get("accepted", 0) >= 2)
        if all(checks.values()) or time.time() > end:
            break
        time.sleep(1)
    for name, passed in checks.items():
        print("PASS" if passed else "FAIL", name)
    if not all(checks.values()):
        sys.exit(f"App: {app}\nMock BMW: {bmw}")


main()
