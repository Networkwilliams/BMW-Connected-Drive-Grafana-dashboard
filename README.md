# BMW CarData Grafana Dashboard

Shows fuel, range, mileage, locks, doors and 12V battery for your BMW in Grafana, using BMW's official [CarData](https://bmw-cardata.bmwgroup.com/customer/public/home) service.

**Your BMW password is never needed or stored.** You sign in on BMW's own website and approve this app there.

```
Car -> BMW CarData stream -> bmw_cardata.py (port 8898) -> Grafana
```

## 1. Set up CarData with BMW

You must be the main user of the car in your BMW account.

1. Sign in at [bmw.co.uk](https://www.bmw.co.uk), open your vehicle overview and choose **BMW CarData**.
2. Create a CarData client and copy the **client ID**.
3. Switch on both **CarData API** and **CarData Stream**. If one gives an error, wait 30 seconds, reload the page and try again.
4. In the stream's data selection, tick these fields and save:

| Field | Used for |
|---|---|
| `vehicle.vehicle.travelledDistance` | Odometer |
| `vehicle.drivetrain.fuelSystem.level` | Fuel % |
| `vehicle.drivetrain.fuelSystem.remainingFuel` | Fuel in litres |
| `vehicle.drivetrain.fuelSystem.remainingFuelRange` | Range |
| `vehicle.cabin.door.lock.status` | Locks |
| `vehicle.cabin.door.row1.driver.isOpen` | Doors |
| `vehicle.cabin.door.row1.passenger.isOpen` | Doors |
| `vehicle.cabin.door.row2.driver.isOpen` | Doors |
| `vehicle.cabin.door.row2.passenger.isOpen` | Doors |
| `vehicle.body.trunk.isOpen` | Boot |
| `vehicle.body.hood.isOpen` | Bonnet |
| `vehicle.electricalSystem.battery.voltage` | 12V battery |

## 2. Run it

```bash
cp .env.example .env        # then put your client ID in .env
docker compose up -d --build
docker compose logs -f bmw
```

The first time, the log shows a BMW link. Open it within a few minutes, enter your BMW username and password **on BMW's page**, and approve. If the link expires, run `docker compose restart bmw` for a new one.

The sign-in is remembered, so you only do this again if the app is off for more than about two weeks.

Check it at `http://localhost:8898`. **Values stay empty until the car next sends data**, so lock and unlock it or take a short drive.

To try it without a car: `docker compose run --rm -p 8898:8898 bmw demo`

## 3. Open the dashboard

Grafana starts with the app, with the dashboard already set up. The first start takes a minute or two.

1. On the same computer, open [http://localhost:3000/d/bmw-connected-drive](http://localhost:3000/d/bmw-connected-drive).
2. Sign in with `admin` / `admin`, then choose a new password when asked.

If port 3000 is taken, set `GRAFANA_PORT` in `.env`. To open Grafana from other devices, change the admin password first, then set `GRAFANA_BIND=0.0.0.0`.

**Already have a Grafana?** Start only the app with `docker compose up -d --build bmw`. Then install the **Infinity** plugin in your Grafana, add an Infinity data source, import `grafana/dashboards/bmw-dashboard.json`, and set **API address** to where the app runs, such as `http://192.168.0.10:8898`.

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
- **A field never appears:** `http://localhost:8898/fields` lists what your car has sent.

After changing `.env`, run `docker compose up -d`.

## Security

- Keep `.env` and `data/` out of Git. `.gitignore` already does this.
- The service has no password and shows your VIN, so keep it on your home network.
- Location is left out unless you set `SHOW_LOCATION=true` and select the location fields with BMW.

## Tests

```bash
pip install -r requirements.txt pytest amqtt
pytest
```

They run against a pretend BMW sign-in server and message broker.

GitHub Actions runs them on every push and pull request, then builds the Docker image and checks that it starts with demo data. It also runs the finished app against a mock BMW (`tests/mock_bmw.py`): sign-in, live data, renewing the sign-in, and a restart. Then it opens the Grafana dashboard in a browser and checks the values on it. To run it by hand: **Actions > Test > Run workflow**.

**Actions > BMW reachable > Run workflow** checks that BMW's real servers respond. It uses no account, so it can't show whether your own sign-in or car works.

Neither workflow needs secrets. **Never type a password into a workflow**: this repo is public, so its run logs are too. The app itself runs on your own network, not in GitHub Actions, because it has to stay on to receive data and Grafana has to reach it.
