# EMS

Energy Management System with Core (including fan control) and the [operator portal](portal/README.md). Use the portal setup to configure the operator account and its Python environment.

## Farm Energy Portal

<img src="docs/farm-energy-portal.png?v=430d345" alt="Farm Energy Portal showing live readings, power and carbon charts, and equipment controls" width="100%">

## Project Structure

The tree includes every file tracked in Git.

```text
ems/
├── core/                                # Energy control, equipment clients, data storage, and offline tools
│   ├── control/                         # Real-time decisions and EV charging policies
│   │   ├── __init__.py                  # Defines the control package
│   │   ├── chronos_forecast.py          # Runs local Chronos-Bolt forecasts in a separate Python environment
│   │   ├── ems_control.py               # Polls farm equipment and applies cooling and charging decisions
│   │   ├── ev_charge.py                 # Selects Binary or Staged current and builds OpenEVSE claims
│   │   └── ev_predictive_charge.py      # Implements PID, LQR + Chronos, and MPC charging
│   ├── database/                        # Shared SQLite settings and telemetry stores
│   │   ├── __init__.py                  # Defines the database package
│   │   ├── runtime_storage.py           # Prepares shared SQLite files for the Pi services
│   │   ├── sqlite_engine.py             # Creates SQLAlchemy engines and configures SQLite WAL mode
│   │   ├── system_settings.py           # Stores operator settings, control locks, and schema updates
│   │   └── telemetry_store.py           # Writes, retains, and queries telemetry and carbon estimates
│   ├── devices/                         # Equipment clients, weather readings, and ventilation control
│   │   ├── __init__.py                  # Defines the equipment package
│   │   ├── coolbot_client.py            # Reads CoolBot status and sends setpoint changes over WebSocket
│   │   ├── egauge_client.py             # Reads eGauge meter channels and electrical measurements
│   │   ├── evse_client.py               # Reads OpenEVSE state and sends verified charging claims
│   │   ├── fan_control.py               # Runs GPIO ventilation control in Off, On, or Auto mode
│   │   ├── fan_status.py                # Publishes and reads the ventilation relay state
│   │   ├── outdoor_temperature.py       # Reads the outdoor sensor and provides a weather fallback
│   │   ├── solark_client.py             # Reads Sol-Ark plant power and inverter register data
│   │   └── watttime_client.py           # Retrieves WattTime grid emissions data
│   ├── simulation/                      # Offline models, replays, validation, and plots
│   │   ├── __init__.py                  # Defines the simulation package
│   │   ├── cooler_analysis.py           # Analyzes simulated cooler energy use and temperature
│   │   ├── cooler_validate.py           # Compares simulated and measured cooler behavior
│   │   ├── ems_model.py                 # Models farm equipment, power flow, and EMS rules
│   │   ├── ems_replay.py                # Runs an offline EMS comparison and writes results
│   │   ├── ems_report.py                # Builds plots and reports from integrated simulations
│   │   ├── ems_validate.py              # Compares simulated power flow with Sol-Ark measurements
│   │   ├── ev_binary_sweep.py           # Compares fixed EV charging currents in simulation
│   │   ├── ev_model.py                  # Models EV battery, charging, and driving behavior
│   │   └── ev_report.py                 # Writes EV simulation summaries and plots
│   ├── telemetry/                       # Live measurements, carbon estimates, and dashboard publishing
│   │   ├── __init__.py                  # Defines the telemetry package
│   │   ├── carbon_estimate.py           # Calculates carbon estimates and manages baseline model state
│   │   ├── dashboard_publish.py         # Records live carbon estimates and publishes configured website data
│   │   └── ems_telemetry.py             # Builds and stores telemetry samples from farm readings
│   ├── tools/                           # Historical data export commands
│   │   ├── __init__.py                  # Defines the tools package
│   │   ├── coolbot_history_export.py    # Exports CoolBot temperature and setpoint history
│   │   └── outdoor_history_export.py    # Exports hourly outdoor temperature history
│   ├── .env.example                     # Example Core credentials and equipment settings
│   ├── .python-version                  # Python version used by uv for Core
│   ├── main.py                          # Starts the real-time EMS
│   ├── pyproject.toml                   # Defines Core dependencies, including Linux GPIO support
│   └── README.md                        # Core setup, control rules, and simulation guide
├── docs/                                # Assets used by repository documentation
│   └── farm-energy-portal.png           # Full-page screenshot of the farm portal
├── portal/                              # FastAPI and HTMX operator console
│   ├── monitoring/                      # Device status polling and chart preparation
│   │   ├── __init__.py                  # Defines the monitoring package
│   │   ├── coolbot_monitor.py           # Polls CoolBot and tracks reading freshness
│   │   ├── evse_monitor.py              # Polls OpenEVSE for measured charging current
│   │   ├── outdoor_monitor.py           # Polls outdoor temperature and handles cached readings
│   │   ├── pi_monitor.py                # Reads Raspberry Pi CPU, memory, disk, and uptime metrics
│   │   └── power_chart.py               # Defines chart series, time ranges, and plot geometry
│   ├── services/                        # Server-side control of managed services
│   │   ├── __init__.py                  # Defines the service-control package
│   │   ├── ems_supervisor.py            # Reads Supervisor status and restarts managed services
│   │   ├── portal_runtime.py            # Shares monitor readings and login limits across workers
│   │   └── portal_watchdog.py           # Checks local HTTP and restarts an unresponsive Portal
│   ├── static/                          # Browser scripts, styling, icons, and bundled dependencies
│   │   ├── farm.png                     # Portal favicon
│   │   ├── htmx.LICENSE                 # License for the bundled HTMX script
│   │   ├── htmx.min.js                  # Bundled HTMX library for partial page updates
│   │   ├── portal.css                   # Responsive Portal layout, chart styling, and theme colors
│   │   ├── portal.js                    # Chart tooltips, dashboard interactions, and dialog behavior
│   │   └── theme.js                     # Applies and stores the Auto, Light, or Dark theme
│   ├── templates/                       # Jinja templates for pages and partial updates
│   │   ├── base.html                    # Common page layout and Portal header
│   │   ├── controls.html                # EV policy, CoolBot, and Fan controls
│   │   ├── environment_settings.html    # Editor for supported Core and Portal environment settings
│   │   ├── ev_current.html              # Manual EV current and pause controls
│   │   ├── index.html                   # Dashboard shell, service actions, and settings dialog
│   │   ├── login.html                   # Sign-in form and optional Turnstile widget
│   │   ├── monitoring.html              # Status panels, metric cards, charts, and CSV links
│   │   ├── reading_chart.html           # Reusable chart markup and tooltip data
│   │   └── reboot_ems.html              # Reboot EMS button and confirmation form
│   ├── web/                             # FastAPI routes, settings editor, and demo data
│   │   ├── __init__.py                  # Defines the Portal web package
│   │   ├── environment_settings.py      # Validates and saves supported environment settings
│   │   ├── portal_app.py                # Configures FastAPI, authentication, dashboard routes, and controls
│   │   ├── portal_demo.py               # Generates synthetic data for the local Portal preview
│   │   └── portal_http.py               # Handles HTTP forms, sessions, and response headers
│   ├── .env.example                     # Example login, session, and Turnstile settings
│   ├── main.py                          # Starts the production portal or an isolated local demo
│   ├── pyproject.toml                   # Defines Portal dependencies
│   ├── README.md                        # Portal setup, controls, and Raspberry Pi deployment guide
│   ├── run_cloudflared.sh               # Starts the Cloudflare Tunnel connector
│   └── supervisord.conf                 # Compatibility placeholder for earlier service configurations
├── .gitignore                           # Ignores local credentials, databases, caches, and generated files
├── ems.service                          # systemd unit that starts Supervisor on the Raspberry Pi
├── ReadMe.md                            # Project overview, repository map, and deployment instructions
├── supervisord.conf                     # Defines the Core, Fan, publisher, Tunnel, Portal, watchdog, and updater services
└── update.sh                            # Checks GitHub for updates and restarts EMS after a successful pull
```

## Prerequisites

- [uv](https://github.com/astral-sh/uv) — Python package manager
- [supervisord](https://github.com/ochinchina/supervisord) — process manager (ochinchina's Go port, single `supervisord` binary)

## Setup

### 1. Clone the repo

```bash
git clone https://github.com/OpenCampusFarm/ems /home/pi/ems
```

### 2. Install the Python environments and systemd service

Follow the [Raspberry Pi setup](portal/README.md#install-on-the-raspberry-pi). On a new installation, also enable startup at boot with `sudo systemctl enable ems.service`.

This starts supervisord, which manages the following processes:

| Program               | Description                                             |
| --------------------- | ------------------------------------------------------- |
| `core`                | Runs `core/main.py` as root   |
| `fan`                 | Runs `core.devices.fan_control` as root in the Core environment     |
| `dashboard_publisher` | Publishes power and carbon readings to the farm website |
| `portal`              | Runs the operator web console                           |
| `portal_watchdog`     | Restarts the Portal if local HTTP stops responding |
| `updater`             | Polls GitHub every 2 min and restarts on new commits    |

## Databases

`system.db` stores equipment settings and `telemetry.db` stores readings. Both use local SQLite through SQLAlchemy 2 and open existing files directly. [Connection setup](core/database/sqlite_engine.py)

Moving to the Turso Database engine would require importing the telemetry tables as regular tables because the current schema uses `WITHOUT ROWID`. [Turso compatibility](https://github.com/tursodatabase/turso/blob/main/COMPAT.md)

## Auto-update

`update.sh` runs in a loop, pulling from GitHub every 2 minutes. If new commits are detected it runs `sudo systemctl restart ems` to restart the whole stack. No change means no restart.

To allow the `pi` user to restart the service without a password prompt, add to `/etc/sudoers`:

```
pi ALL=(ALL) NOPASSWD: /bin/systemctl restart ems
```

## Useful Commands

```bash
# Check service status
sudo systemctl status ems

# Restart everything
sudo systemctl restart ems

# Stop / start
sudo systemctl stop ems
sudo systemctl start ems

# View logs
tail -f /tmp/ems_core.log
tail -f /tmp/ems_fan.log
tail -f /tmp/ems_updater.log
tail -f /tmp/ems_portal.log
```

## Acknowledgements

We would like to express our gratitude to everyone who contributed to the success of this project:

### Team Members

- **Amanullah Azim**.
- **Nolan Lysaght**.
- **Nelson Figueroa**.
- **Ke Liu**.
- **Xinyi Xu**.
- **Nathan Newman**.
- **Tongyuan Miao**.
- **Charlotte Ma**.
- **Trisina Simanjuntak**.
- **Jia-Qi "Joeky" Zhan**.

### Mentors

- **Johanna Mathieu**.
- **Ang Chen**.

### Sponsors

- **Jeremy Moghtader** @ U-M Matthaei Botanical Gardens and Nichols Arboretum.

### Student Mentors

- **Samuel Fay**.
- **Brendan Ireland**.

Your support and expertise made this project possible, and we are deeply grateful!
