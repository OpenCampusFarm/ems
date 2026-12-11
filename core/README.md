# core

Campus Farm EMS real-time control and offline simulation.

The real-time energy management system (EMS) reads solar/grid power and carbon intensity approximately every 5 minutes, then adjusts the CoolBot setpoint and OpenEVSE charging.

The offline simulation compares **No EMS**, **Binary EMS**, and **Staged EMS** using measured solar production, grid emissions, outdoor temperatures, and models of the cooler, truck, fans, and stationary battery.

## Project Structure

```text
core/
├── main.py         # Real-time EMS entry point
├── control/        # EMS loop, EV charging strategies, and Chronos worker
├── database/       # Shared SQLite settings and telemetry
├── devices/        # CoolBot, OpenEVSE, eGauge, Sol-Ark, WattTime, outdoor temperature, and fan control
├── telemetry/      # EMS measurements, carbon estimates, and dashboard publishing
├── simulation/     # Offline models, replays, validation, and reports
└── tools/          # CoolBot and outdoor-temperature history exports
```

## Real-Time Decision Logic

The EMS runs a control cycle, then waits `POLL_INTERVAL` seconds (default 300 seconds). Device requests, retries, and telemetry storage add to the actual time between cycles.

Each cycle:

1. Reads SolArk inverter PV, grid, and total load power.
2. Reads WattTime’s marginal operating emissions rate (MOER), in lb CO₂/MWh.
3. Reads CoolBot room temperature and reported setpoint, OpenEVSE status and power, and eGauge measurements.
4. Publishes available measurements to dashboard telemetry.
5. Applies CoolBot and EV control settings.

### CoolBot Control

Energy is considered **clean** when either:

- PV ≥ 500 W, or
- Grid MOER < 1,400 lb CO₂/MWh.

The EMS reads CoolBot control settings from `system.db` each cycle:

- If CoolBot control is `off`, the EMS does not send a setpoint command.
- Otherwise, it selects `coolbot_clean_f` for clean energy or `coolbot_other_f` for other conditions.
- Default targets are **45 °F clean** and **50 °F other**, as configured in system state.

The selected target is compared with the setpoint reported by CoolBot. If they differ, the EMS sends the target again. This allows subsequent cycles to retry until the device reports the requested setpoint.

If WattTime is unavailable, the clean-energy decision uses PV alone.

### Automatic EV Charging

Automatic charging uses estimated surplus PV, independently of grid carbon intensity.

Surplus is calculated by `excess_pv_watts()` in `control/ev_charge.py`, using:

- SolArk PV power.
- SolArk total load power.
- OpenEVSE charging power.

Measured EV power is used to exclude the charger’s own demand from site loads.

The charging policy is read from `system.db` **at EMS startup** and used to select the charging current each cycle. MPC is the default when no policy has been saved. Binary requests 12 A when surplus solar can cover it. Staged can start at 6 A. Charging levels and selection rules are defined in `control/ev_charge.py`.

PID, MPC, and LQR + Chronos also require requested charging power to be strictly below measured PV production and within estimated surplus after other loads. They calculate the current ceiling using the higher of 240 V and the voltage OpenEVSE reports. The EMS pauses charging if the ceiling is below 6 A.

### Manual EV Current

The EMS reads `ev_manual_amps` from `system.db` each cycle:

- **No manual value:** use the automatic charging policy.
- **Manual value present:** request that current instead of the automatic result.
- **Zero amps:** block charging through the EVSE claim.

Manual current bypasses the surplus-PV calculation and can therefore allow grid or nighttime charging. A manual request can also be attempted when OpenEVSE status is unavailable.

### OpenEVSE Control

Charging is controlled through an **EVSE claim**:

- A positive requested current enables charging and sets the current.
- A zero requested current disables charging.
- On shutdown, the EMS attempts to release its claim and return control to the charger.

The HTTP API claim has priority **500**, below the charger’s LCD/web UI manual override at priority **1000**. The EMS verifies that the override is clear before requesting a different current. It honors a pause set on the charger when the requested current stays the same. The Portal also verifies that the override is clear before applying each explicit charge or pause request.

CoolBot and EV control operations use their respective control locks when reading settings and issuing commands.

### Monitoring and Telemetry

The EMS logs available inverter power, grid MOER, room temperature, OpenEVSE status, and eGauge readings.

eGauge register and channel measurements are collected for monitoring.

Each cycle publishes dashboard telemetry, including the reported CoolBot setpoint and charging policy.

### Unavailable Data

- **SolArk unavailable:** continue the cycle with missing power values rather than skipping all control.
- **Missing or nonnumeric PV/load:** use zero estimated surplus for automatic EV current selection.
- **WattTime unavailable:** use PV alone for the clean-energy signal.
- **OpenEVSE status unavailable:** skip automatic EV charging, but allow an explicit manual-current request.
- **CoolBot reported setpoint unavailable:** attempt to send the selected target when CoolBot control is enabled.
- **eGauge unavailable:** continue without its monitoring measurements.

## Setup

Copy `.env.example` to `.env` and fill in credentials:

```bash
cp .env.example .env
```

Key variables:

- `WT_USERNAME` / `WT_PASSWORD`: WattTime API credentials.
- `WT_REGION`: WattTime region; default `MISO_DETROIT`.
- `SIT_EMAIL` / `SIT_PASSWORD`: CoolBot (Store It Cold) credentials.
- `SOLARK_USERNAME` / `SOLARK_PASSWORD`: SolArk cloud credentials.
- `OPENEVSE_URI`: OpenEVSE charger address; default `http://openevse-ae68.local`.
- `OPENEVSE_USER` / `OPENEVSE_PASSWORD`: optional OpenEVSE HTTP authentication.
- `OPENEVSE_CLAIM_ID`: numeric EVSE claim client ID; default `20`.
- `EGAUGE_METER_NAME` / `EGAUGE_USER` / `EGAUGE_PASSWORD`: eGauge meter configuration.

OpenEVSE HTTP requests use a 10-second timeout. The charger must be reachable from the machine running the EMS.

## Running the Real-Time EMS

From `core/`:

```bash
uv run python main.py
```

The EMS handles shutdown signals and attempts to release its OpenEVSE claim before exiting.

## Offline Simulation

The simulation does not require hardware connections or real-time API credentials. It uses local input files.

### Simulation Files

**`simulation/ems_model.py`** contains:

- Equipment parameters.
- Cooler, fan, truck, and stationary battery models.
- EMS control rules.
- Input loading and alignment.
- Delivery scheduling.
- Minute-by-minute execution.

**`simulation/ems_replay.py`** contains:

- Command-line options.
- Execution of all three controller modes.
- Summary calculations.
- CSV output and terminal reporting.
- Plotting helpers and calls to the report-generation modules.

### Requirements

Use Python 3.10 or later.

The simulation directly uses:

- `numpy`
- `pandas`
- `matplotlib`
- `openpyxl`

These packages must be available in the project environment. 

### Running

Run simulation commands from the **repository root**, because default input paths begin with `core/Data/`.

```bash
uv run --project core python -m core.simulation.ems_replay
```

Custom input files:

```bash
uv run --project core python -m core.simulation.ems_replay \
  --week-pv-xlsx path/to/solar.xlsx \
  --moer-csv path/to/moer.csv \
  --outdoor-csv path/to/temperatures.csv \
  --output-dir results/integrated_simulation
```

Display plots:

```bash
uv run --project core python -m core.simulation.ems_replay --show-plot
```

Additional scenario options:

```bash
uv run --project core python -m core.simulation.ems_replay --battery-first
uv run --project core python -m core.simulation.ems_replay --compare-fan-power
```


### Command-Line Options

| Option | Description |
| --- | --- |
| `--week-pv-xlsx` | SolArk Operation Data Excel export |
| `--moer-csv` | WattTime emissions CSV |
| `--outdoor-csv` | Outdoor temperature CSV |
| `--output-dir` | Output directory; default `results/integrated_simulation` |
| `--compare-fan-power` | Request additional Binary/Staged runs with fans disabled |
| `--show-plot` | Display generated figures |

### Default Inputs

```text
core/Data/PV_2026-09-20_to_2026-09-27.xlsx
core/Data/watttime_MISO_DETROIT_2026-09-13_to_09-26_utc.csv
core/Data/outdoor_temperatures_2026-09-12_to_09-27.csv
```
Simulation timestamps use **America/Detroit** by default.

### Input Formats

#### Solar: SolArk Excel export

- First worksheet.
- Headers on Excel row 6 (`header=5`).
- `Time` column containing local timestamps.
- Exactly four columns whose names begin with `Ppv`.
- PV values in watts.

The loader sums the PV channels, converts to kW, averages duplicate minute timestamps, and aligns the result to whole days at one-minute resolution.

Missing values are forward-filled and then backward-filled without a maximum gap limit. Negative PV values raise an error.

#### Grid emissions: WattTime CSV

Required columns:

- `point_time`: UTC timestamp.
- `value`: MOER in lb CO₂/MWh.

Observations are forward-filled to minute resolution within the source data’s span. Missing simulation minutes use the corresponding timestamp seven days earlier.

Unresolved missing values raise an error. The input table records previous-week replacements in `moer_filled`.

#### Outdoor temperatures: CSV

Required columns:

- `timestamp`: local, timezone-naive timestamp.
- `temperature_f`: outdoor temperature in °F.

Hourly data are interpolated to minute resolution.

### Simulated Controllers

| Mode | Cooler setpoint | Truck charging | Fans |
| --- | --- | --- | --- |
| No EMS (`without-ems`) | Fixed 38 °F | Maximum modeled power when charging is requested | Disabled |
| Binary EMS (`with-ems`) | 45 °F clean / 50 °F dirty | 12 A / 2.88 kW when surplus covers it | Enabled by default |
| Staged EMS (`staged-ems`) | 45 °F clean / 50 °F dirty | Highest covered level: 6/20/34/48 A | Enabled by default |


#### Cooler and fans

- First-order resistance-capacitance thermal model.
- Thermostat switching band: ±1 °F.
- Total installed fan electrical draw: 62 W.
- Fans run when the cooler is above 34 °F and outdoor air is colder than the cooler.
- Fans take priority over compressor operation.

#### Delivery truck

- Battery capacity: 131 kWh.
- Charging efficiency: 90%.
- Maximum charging power: 11.28 kW.
- Initial and target SOC: 80%.
- Charging resumes at 79% SOC or below.
- Deliveries: Tuesday and Thursday, 9:00 a.m.–4:00 p.m., America/Detroit.
- Each delivery consumes 10 percentage points of SOC.


#### Stationary battery

The model has:

- Nominal capacity: 5.12 kWh.
- Maximum charging power: 2.56 kW.
- SOC range: 15–100%.
- Charging efficiency: 97.2%.

Solar supplies loads first, then charges the stationary battery, then exports remaining power.

The battery charges only from excess solar and can discharge for eligible cooler and other farm loads, not the truck.

The time-of-use schedule limits discharge to 2 kW and prevents discharge from 9:00 a.m. to 7:00 p.m. through a 100% SOC floor.

#### Battery warm-up

`run_week()` runs two passes:

1. A first pass starting the stationary battery at 15% SOC.
2. A reported pass starting at the first pass’s ending battery SOC.

### Outputs

```text
results/integrated_simulation/
└── week-<start-date>/
    ├── summary.csv
    ├── data/
    │   ├── without-ems_minutes.csv
    │   ├── with-ems_minutes.csv
    │   └── staged-ems_minutes.csv
    └── additional reports and charts
```

Battery-first scenarios use a `_battery-first` directory suffix.

Additional reports and charts are generated by `simulation/ev_report.py` and `simulation/ems_report.py`.

### Summary Metrics

`summary.csv` includes:

- Grid purchases and exports in kWh.
- Estimated emissions from grid purchases in lb CO₂.
- Reported self-sufficiency percentage.
- Cooler, fan, compressor, and EV energy.
- Truck charging hours and charger starts.
- Reserve charging events and energy.
- Minimum, final, and departure truck SOC.
- Departures below 30% SOC.
- Cooler temperature extrema and out-of-range minutes.

### Adding New Device Classes

Device models are defined in `simulation/ems_model.py` and connected explicitly inside `run_minutes()`. There is no automatic device registry: adding a class also requires updating the simulation loop, power accounting, and outputs.


#### 1. Define parameters and state

`SimCooler.__init__()` defines equipment parameters and initializes its state:

```python
self.outdoor_temp = outdoor_f
self.setpoint = setpoint_f
self.dt = 1.0 / 60.0
self.temp = setpoint_f + 1.0
self._on = False
self.fan_on = False
self._compressor_demand = False
```

For a new device, identify:

- Equipment parameters, such as rated power, efficiency, or capacity.
- State variables, such as temperature, stored energy, or operating status.
- Initial conditions.
- Operating limits.
- Simulation step duration.

Use **kW** for electrical power, **kWh** for energy, and **hours** for step duration. Document other units explicitly.

#### 2. Separate control commands from physical behavior

The cooler receives a setpoint through `change_setpoint()`:

```python
def change_setpoint(self, sp: float) -> None:
    self.setpoint = sp
```

Its `update()` method then applies thermostat and fan rules and advances the temperature model:

```python
cooler.change_setpoint(sp)
cooler.update(float(row["outdoor_f"]), fan_installed)
```

Follow the same separation for new devices:

- The controller selects a command.
- The device model applies operating limits and advances its state.
- The device reports its actual electrical demand.

Keep physical behavior in the device class rather than duplicating it across controller modes.

#### 3. Expose actual electrical demand

`SimCooler.instant_power_kw` reports electrical demand using compressor and fan duty:

```python
ac_kw = max(
    0.0,
    COOLER_ELECTRIC_KW
    + COOLER_ELECTRIC_KW_PER_F
    * (self.outdoor_temp - COOLER_ELECTRIC_REF_F),
) * getattr(self, "compressor_duty", float(self._on))

return ac_kw + FAN_ELECTRIC_KW * getattr(self, "fan_duty", 0.0)
```

A new device should similarly expose the electrical power actually consumed during the step, accounting for limits, cycling, or partial operation.

#### 4. Create the device inside `run_minutes()`

The cooler is instantiated at the beginning of each run:

```python
cooler = SimCooler(
    outdoor_f=float(inputs["outdoor_f"].iloc[0])
)
```

Instantiate new devices in the same setup section.

Each call to `run_minutes()` must create fresh device instances so controller comparisons and warm-up passes do not accidentally share mutable state.

#### 5. Define behavior for each controller

The cooler’s command is selected inside the minute loop:

```python
if controller == "without-ems":
    sp = SETPOINT_NO_EMS
else:
    sp = ems_setpoint(pv_kw, moer)
```

Define the new device’s behavior for:

- `without-ems`: baseline operation.
- `with-ems`: Binary EMS operation.
- `staged-ems`: Staged EMS operation.

Specify whether commands are recalculated every minute or every `DECISION_MINUTES`. The cooler setpoint is currently evaluated every minute; EMS truck charging decisions are held between five-minute decision steps.

#### 6. Include the device in power accounting

The cooler’s demand is subtracted before selecting truck charging power:

```python
surplus_kw = (
    pv_ac_kw
    - cooler.instant_power_kw
    - other_kw
    - standby_kw
)
```

It is also passed to battery dispatch:

```python
batt_power, grid_sell, grid_buy = battery.dispatch(
    pv_ac_kw,
    cooler.instant_power_kw,
    ev.input_power_kw,
    timestamp.hour,
    other_kw=other_kw + standby_kw,
)
```

Include a new device’s demand in both calculations, exactly once.

Decide whether the stationary battery may supply it:


For flexible PV-controlled devices, define priority relative to the cooler, truck, and battery. Allocate surplus in that order so multiple devices do not claim the same available PV.

#### 7. Add minute outputs and summary metrics

The cooler records both state and electrical demand:

```python
"setpoint_f": sp,
"cooler_temp_f": cooler.temp,
"cooler_kw": cooler.instant_power_kw,
"fan_kw": FAN_ELECTRIC_KW * cooler.fan_duty,
"compressor_kw": (
    cooler.instant_power_kw
    - FAN_ELECTRIC_KW * cooler.fan_duty
),
```

Add equivalent fields for the new device, such as:

- Control command.
- Operating status.
- Actual electrical power.
- Relevant temperature, capacity, or stored-energy state.

Update `simulation/ems_replay.py` for summary calculations and `simulation/ems_report.py` for relevant reports and plots.

For one-minute records, calculate electrical energy by summing power and dividing by 60. For example:

```python
cooler_kwh = minutes["cooler_kw"].sum() / 60.0
```

Avoid double-counting component outputs: `cooler_kw` already includes both compressor and fan electricity.


# Analysis and Validation Tools

These tools supplement the integrated simulation with charging-current experiments, cooler analysis, and comparisons against measured farm data.

Run commands from the **repository root** so paths beginning with `core/Data/` resolve correctly.

### Binary Charging Current Sweep

**File:** `simulation/ev_binary_sweep.py`

Tests which fixed Binary charging currents can keep up with the truck’s modeled delivery use while limiting additional grid purchases.

#### Scenarios

The default analysis uses two September weeks of measured inputs and compares:

- Original September PV production.
- PV scaled to 40% as a rough low-solar stress test—not measured late-fall data.

Charging currents tested:

```text
6, 8, 10, 12, 16, 20, 24, 32, 40, and 47 A
```

Charging rules tested:

- PV above a fixed threshold: 0.5, 1.5, 2, 3, 4, 5, or 6 kW.
- Solar surplus after site loads of at least 3 kW.
- Solar surplus after site loads sufficient to cover charger power.
- Solar surplus after site loads and reserved battery charging capacity sufficient to cover charger power.

Charging schedules tested:

- Every day.
- Friday through Monday only.

Fixed PV-threshold rules do not necessarily ensure solar covers charging power. They can therefore cause grid purchases even though charging is triggered by solar production.


#### Running

Default September and reduced-PV cases:

```bash
uv run --project core python -m core.simulation.ev_binary_sweep
```

Custom Sunday-to-Saturday week:

```bash
uv run --project core python -m core.simulation.ev_binary_sweep \
  --pv-xlsx path/to/solar-week.xlsx \
  --outdoor-csv path/to/temperatures.csv \
  --name october
```

Repeated-weather tests:

```bash
uv run --project core python -m core.simulation.ev_binary_sweep --weather-test
```

#### Outputs

Default output directory:

```text
results/integrated_simulation/binary_charge_speed/
├── all_results.csv
└── charging_speed.png
```

Custom-week results:

```text
results/integrated_simulation/binary_charge_speed/<name>/
└── all_results.csv
```

Weather-test results:

```text
results/integrated_simulation/binary_charge_speed/weather_test/
├── results.csv
└── weather_test.png
```

Reported metrics include:

- Tuesday departure SOC and whether charging keeps up.
- Weekly EV charging energy, hours, and starts.
- Weekly grid purchases, exports, and emissions.
- Added grid purchases and emissions relative to a no-truck-charging baseline.

The reported `ev_grid_percent` is an incremental comparison against that baseline, not a direct measurement of the truck’s energy source.

### Cooler Summary Analysis

**File:** `simulation/cooler_analysis.py`

Creates a three-panel cooler report using an integrated simulation’s `summary.csv` and controller minute files:

1. Cooler electricity consumption.
2. Minimum-to-maximum cooler temperature.
3. Minutes below and above the evaluation thresholds.

An optional measured-energy reference adds simulated-versus-measured differences.

#### Running

```bash
uv run --project core python -m core.simulation.cooler_analysis \
  results/integrated_simulation/week-2026-09-20/summary.csv
```

Compare against measured cooler energy for the same period:

```bash
uv run --project core python -m core.simulation.cooler_analysis \
  results/integrated_simulation/week-2026-09-20/summary.csv \
  --measured-cooler-kwh 42
```

Choose an output path:

```bash
uv run --project core python -m core.simulation.cooler_analysis \
  results/integrated_simulation/week-2026-09-20/summary.csv \
  --output results/cooler_summary.png
```

#### Inputs and Validation

Required summary columns:

- `controller`
- `cooler_kwh`
- `cooler_unsafe_minutes`

Minute files are expected under the week directory’s `data/` folder:

```text
data/without-ems_minutes.csv
data/with-ems_minutes.csv
data/staged-ems_minutes.csv
```

Each minute file must contain:

- `timestamp`
- `cooler_temp_f`


#### Output

Default output:

```text
<week-directory>/cooler_summary.png
```

### Cooler Temperature Validation

**File:** `simulation/cooler_validate.py`

Compares measured cooler temperatures with a 30-day cooler simulation using:

- Measured outdoor temperatures.
- Synthetic daytime PV.
- Synthetic grid MOER.
- The EMS cooler setpoint rule.

#### Required Inputs

```text
core/Data/room_temperature_30d.csv
core/Data/outdoor_temperatures.csv
```

Required room-temperature columns:

- `timestamp_local`
- `room_temp_f`
- `set_temp_f`

Required outdoor-temperature columns:

- `timestamp`
- `temperature_f`

#### Running

```bash
uv run --project core python -m core.simulation.cooler_validate
```

The script displays:

1. Measured cooler temperature, setpoint, and outdoor temperature.
2. Simulated cooler temperature and setpoint at matching measurement times.
3. Measured versus simulated cooler temperature.

### SolArk Model Validation

**File:** `simulation/ems_validate.py`

Compares real SolArk inverter records with:

- An original, untuned model.
- A tuned model using the configured inverter losses, battery charging efficiency, EV draw, and temperature-dependent cooler electricity.

The plotted comparison covers **September 20–26, 2026**.

#### Running

```bash
uv run --project core python -m core.simulation.ems_validate
```

Include historical battery-to-EV discharge and charging taper:

```bash
uv run --project core python -m core.simulation.ems_validate --battery-powers-ev
```

The optional case allows the tuned model’s battery to cover EV demand when discharge is permitted, including after 7:00 p.m., and adds reduced EV charging power near full SOC.

#### Required Inputs

In addition to the standard MOER and outdoor-temperature CSVs, this tool reads both September SolArk workbooks.

The exports must include the daily energy counters and power/SOC registers referenced in `load_real()`, including grid purchases, exports, load energy, PV energy, battery charge/discharge energy, and battery SOC.

#### Outputs

```text
results/integrated_simulation/validation/
├── daily_comparison.csv
├── V1_daily_real_vs_model.png
├── V2_hourly_profile.png
└── V3_battery_soc_real_vs_model.png
```

The optional battery-to-EV case writes the same output names under:

```text
results/integrated_simulation/validation/battery_powers_ev/
```

Terminal reports include:

- Weekly energy totals and model differences.
- Mean absolute daily errors on non-EV days.
- Times at which the battery reaches its minimum SOC.









### Predictive EV charging

PID adjusts the current toward the available solar surplus using the five-minute EMS readings. MPC plans six five-minute steps using the current surplus as its forecast and limits requested current to the solar surplus. LQR + Chronos uses the median forecast from Chronos-Bolt and falls back to Staged until a fresh forecast is ready. These options use the live EMS cycle and keep the existing charger claim checks.

For Chronos, point `EMS_CHRONOS_PYTHON` in `core/.env` at a separate Python environment with `chronos-forecasting` and CPU PyTorch installed. Point `EMS_CHRONOS_MODEL` at a local Chronos-Bolt checkpoint directory. The worker runs on CPU with local model files and starts forecasting after 32 recent samples.

### Ventilation fan

The Fan process shares Core's environment and reads CoolBot with the same client. It checks the room and the DS18B20 outdoor sensor every 30 seconds and controls the relay on GPIO23. Auto starts 1°F below the CoolBot setpoint when outdoors is at least 3°F cooler. When CoolBot uses the Otherwise target, the fan can start earlier at the Clean target. It stops 0.5°F below the start temperature, when outdoors is at most 1°F cooler, or when CoolBot is offline. Select On, Off, or Auto in the Portal.

From the repository root, export the last 30 complete days of outdoor temperatures or request CoolBot history with these tools.

```bash
uv run --project core python -m core.tools.outdoor_history_export
uv run --project core python -m core.tools.coolbot_history_export
```
