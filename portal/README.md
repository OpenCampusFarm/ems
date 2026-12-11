# portal

FastAPI, Uvicorn, and HTMX console for monitoring and controlling the Campus Farm EMS. Both workers share the parent process's device readings and the login limit. The OpenEVSE card shows measured current, polled every 15 seconds, and the time of the last read.

The top status row shows the live OpenEVSE state, including faults such as over temperature or an offline connection.

## Controls

- **Fan** selects Off, On, or Auto. In Auto, the badge shows the current relay state.
- **Charging policy** selects Manual, Binary, Staged, PID, LQR + Chronos, or MPC. Selecting Manual requests 48 A. Use the slider to request 6–48 A or select Pause charging. Select an automatic policy to resume EMS-controlled charging.
- **CoolBot setpoints** selects Manual or Auto. Manual uses the setpoint you set on CoolBot. Auto uses the saved Clean energy and Otherwise targets. [Core decision logic](../core/README.md#decision-logic)

Settings live in `system.db`. The defaults are Fan Auto, CoolBot Auto, and Staged charging. Charts read up to 3,650 days of history from `telemetry.db`.

The CO₂ chart uses WattTime. Ventilation compares four fans in Auto with AC providing the same cooling. Set `CARBON_FAN_POWER_W` in `core/.env` to replace the assumed 124 W total. EV charging compares the solar share of charging with grid power. CoolBot automation compares cooling demand with a fixed 38°F setpoint while the fans are off. Stationary battery estimates the effect of reduced grid purchases during discharge between local sunset and sunrise.

## Setup

From `portal/`, create the operator configuration.

```bash
test -f .env || cp .env.example .env
chmod 600 .env
openssl rand -hex 32
```

Set `PORTAL_USERNAME`, `PORTAL_PASSWORD`, and `PORTAL_SECRET_KEY` in `.env`. Use the generated hex string as the signing key.

## Optional login verification

In the Cloudflare dashboard, create a Turnstile widget in **Managed** mode for `farm.shian.fun`. Put its Site Key and Secret Key in `portal/.env` as `PORTAL_TURNSTILE_SITE_KEY` and `PORTAL_TURNSTILE_SECRET_KEY`. Keep the secret on the Pi. Set `PORTAL_TURNSTILE_HOSTNAME` if you use a different hostname.

Restart the Portal with `sudo systemctl restart ems` and test signing in from a private browser window. Turnstile may verify a browser automatically or ask the user to check a box. Demo mode uses the local login without Turnstile.

## Preview on macOS

```bash
cd portal
uv run python main.py --demo
```

Open <http://127.0.0.1:8080>. With no configured password, use `operator` / `farm-preview`. Demo mode uses synthetic data and cannot control farm equipment.

## Install on the Raspberry Pi

Configure `core/.env` and `portal/.env`, then install the two environments and the shared [systemd service](../ems.service). Core and Fan both use the CoolBot credentials in `core/.env`. For existing installs, copy over the two CoolBot settings if they were only configured in `fan/.env`.

```bash
cd /home/pi/ems
(cd core && uv sync)
(cd portal && uv sync)

sudo install -m 0644 ems.service /etc/systemd/system/ems.service
sudo systemctl daemon-reload
sudo systemctl restart ems.service
```

## Cloudflare Tunnel

Install `cloudflared` at `/usr/local/bin/cloudflared`. Save the tunnel token to `/home/pi/.config/campus-ems/cloudflared-token` with owner `pi` and permissions `0600`. Point the published hostname to `http://127.0.0.1:8080` and open the published URL over HTTPS. Supervisord starts the portal and the tunnel. [Shared supervisord config](../supervisord.conf)

## Health check

Supervisor restarts the Portal if its process exits. A separate watchdog also checks local HTTP every 20 seconds and restarts the Portal after three consecutive failures. Restart attempts are at least two minutes apart. The probe checks whether the web server responds, so a meter or internet outage does not trigger a Portal restart.

## Logs

```bash
tail -f /tmp/ems_portal.log /tmp/ems_portal_watchdog.log /tmp/ems_cloudflared.log
```
