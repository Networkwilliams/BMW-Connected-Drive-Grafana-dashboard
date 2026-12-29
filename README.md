# BMW CarData Grafana Dashboard

Shows fuel, range, mileage, locks, windows, tyres, servicing, warnings and batteries for your BMW in Grafana, with history graphs, using BMW's official [CarData](https://bmw-cardata.bmwgroup.com/customer/public/home) service.

![Car picture, dials and status tiles](docs/overview.jpg)

**Your BMW password is never needed or stored.** You sign in on BMW's own website and approve this app there.

```
Car -> BMW CarData (live stream + hourly requests) -> bmw_cardata.py (port 8898) -> Grafana
```

## Screenshots

All of these show made-up data.

**Fuel, mileage, tyres and battery over time**

![Graphs of fuel, daily miles, tyre pressures, mileage and battery voltage](docs/graphs.jpg)

**A low tyre and an overdue service**

![Car picture with the rear right tyre in red, beside the tyre and servicing tables](docs/tyre-warning.jpg)

**Service, connection and vehicle details**

![Next service, tyre check, last update and BMW connection status](docs/status.jpg)

[See the whole dashboard on one page](docs/dashboard.jpg)

## 1. Set up CarData with BMW

You must be the main user of the car in your BMW account.

1. Sign in at [bmw.co.uk](https://www.bmw.co.uk), open your vehicle overview and choose **BMW CarData**.
2. Create a CarData client and copy the **client ID**.
3. Switch on both **CarData API** and **CarData Stream**. If one gives an error, wait 30 seconds, reload the page and try again.
4. Optional, for faster updates: under **CarData Streaming**, click **Configure data stream**, load the full list, tick the fields below and save.

```
vehicle.vehicle.travelledDistance
vehicle.isMoving
vehicle.drivetrain.fuelSystem.level
vehicle.drivetrain.fuelSystem.remainingFuel
vehicle.drivetrain.lastRemainingRange
vehicle.drivetrain.internalCombustionEngine.engine.ect
vehicle.electricalSystem.battery.voltage
vehicle.electricalSystem.battery.stateOfCharge
vehicle.cabin.door.lock.status
vehicle.cabin.door.row1.driver.isOpen
vehicle.cabin.door.row1.passenger.isOpen
vehicle.cabin.door.row2.driver.isOpen
vehicle.cabin.door.row2.passenger.isOpen
vehicle.body.trunk.isOpen
vehicle.body.hood.isOpen
vehicle.cabin.window.row1.driver.status
vehicle.cabin.window.row1.passenger.status
vehicle.cabin.window.row2.driver.status
vehicle.cabin.window.row2.passenger.status
vehicle.cabin.sunroof.status
```

The app also asks BMW for the last known values when it starts and every hour, so the dashboard fills in even without this step. Tyres, servicing and warnings come this way.

## 2. Run it

```bash
cp .env.example .env        # then put your client ID in .env
docker compose up -d --build
docker compose logs -f bmw
```

The first time, the log shows a BMW link. Open it within a few minutes, enter your BMW username and password **on BMW's page**, and approve. If the link expires, run `docker compose restart bmw` for a new one.

The sign-in is remembered, so you only do this again if the app is off for more than about two weeks.

Check it at `http://localhost:8898`. It asks BMW for the last known values within a minute or so of signing in. Your car may not support every field, and those panels stay empty.

To try it without a car: `docker compose run --rm -p 127.0.0.1:8898:8898 bmw demo`

## 3. Open the dashboard

Grafana starts with the app, with the dashboard already set up. The first start takes a minute or two.

1. On the same computer, open [http://localhost:3000/d/bmw-connected-drive](http://localhost:3000/d/bmw-connected-drive).
2. Sign in with `admin` / `admin`, then choose a new password when asked.

If port 3000 is taken, set `GRAFANA_PORT` in `.env`. To open Grafana from other devices, change the admin password first, then set `GRAFANA_BIND=0.0.0.0`.

**Already have a Grafana?** Start only the app with `docker compose up -d --build bmw`. Then install the **Infinity** plugin in your Grafana, add an Infinity data source, import `grafana/dashboards/bmw-dashboard.json`, and set **API address** to where the app runs, such as `http://192.168.0.10:8898`.

In the car picture, the side bars are doors, with the windows inside them. The bars at each end are the bonnet and boot. Green is closed or OK, orange is open, red is unlocked or a low tyre, and grey means BMW hasn't sent it.

## If something looks wrong

`docker compose logs -f bmw` shows what is happening. The `status` value at port 8898 means:

| Status | What to do |
|---|---|
| `connected` | Working. If values are empty, wait for the car to send some. |
| `login_required` | Open the link in the log. If it has expired, run `docker compose restart bmw`. |
| `rejected` | Check that CarData Stream is on, and that no other app is using it. BMW allows one connection per account. |
| `dropped`, `disconnected` | It retries by itself. |

- **Mileage or range is wrong by about 1.6 times:** BMW often leaves out the unit. Change `RAW_DISTANCE_UNIT` in `.env` between `mi` and `km`.
- **Fuel % is empty but litres are not:** set `TANK_LITRES` in `.env`.
- **BMW Requests shows an error:** run `docker compose logs bmw`. BMW allows 50 requests a day, and the app stops at 45. A failed request is not repeated until it is next due.
- **Servicing "Distance left"** is shown exactly as BMW sends it, without a unit.
- **Tyre status** says Low when a tyre is more than 3 psi under BMW's target. Treat the car's own warning as the final word.
- **The wrong side of the car lights up when you open the driver's door:** change `DRIVER_SIDE` in `.env` between `right` and `left`.
- **A field never appears:** `http://localhost:8898/fields` lists what your car has sent.

After changing `.env`, run `docker compose up -d`.

## How it uses your BMW account

It creates two "containers" in CarData, named `Home dashboard` and `Home dashboard service`. These are just lists of the fields to request. History is kept on your computer in the `bmw-data` volume, and is served at `/history`.

## Security

- Keep `.env` and `data/` out of Git. `.gitignore` already does this.
- The data service has no password and shows your VIN, so only this computer can open it. If Grafana runs on another computer, set `BMW_BIND=0.0.0.0` in `.env`.
- The app runs as an ordinary user in a read-only container.
- Location is left out unless you set `SHOW_LOCATION=true` and select the location fields with BMW.

## Tests and pipeline

```bash
pip install -r requirements.txt -r requirements-dev.txt
ruff check . && pytest
```

GitHub Actions runs the **CI/CD** pipeline on every branch and pull request:

| Job | What it checks |
|---|---|
| lint | Style, likely bugs and insecure code (Ruff) |
| unit tests | The app's logic, with at least 75% of the code covered |
| security checks | Checkov, Zizmor and known flaws in Python packages |
| CodeQL | Deeper security analysis of the Python code and workflows |
| build and scan image | The image builds, runs without root and has no serious fixable flaws (Grype) |
| mock BMW connection | The whole app against a pretend BMW, with the dashboard opened in a browser |
| pipeline passed | Succeeds only if all of the above did |

On `main` only, a passing run then publishes the image to GitHub's container registry for Intel and Apple/ARM computers.

To make sure nothing reaches `main` untested, add a ruleset under **Settings > Rules > Rulesets** that targets `main`, requires a pull request, and requires the **pipeline passed** check. Dependabot suggests updates weekly.

**Actions > BMW reachable > Run workflow** checks that BMW's real servers respond. It uses no account, so it can't show whether your own sign-in or car works.

**Never type a password into a workflow**: this repo is public, so its run logs are too. The app itself runs on your own network, because it has to stay on to receive data.
