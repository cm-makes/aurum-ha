"""AURUM – Constants and configuration keys."""

DOMAIN = "aurum"
VERSION = "1.20.0"

PLATFORMS = ["sensor", "binary_sensor", "number", "switch", "time"]

# ── Config keys: Energy sources (Step 1) ─────────────────────────
CONF_GRID_POWER_ENTITY = "grid_power_entity"
CONF_PV_POWER_ENTITY = "pv_power_entity"
CONF_BATTERY_SOC_ENTITY = "battery_soc_entity"
CONF_BATTERY_CHARGE_POWER_ENTITY = "battery_charge_power_entity"
CONF_BATTERY_DISCHARGE_POWER_ENTITY = "battery_discharge_power_entity"

# ── Config keys: PV Forecast / Budget (optional) ─────────────────
CONF_PV_FORECAST_ENTITY = "pv_forecast_entity"
CONF_PV_FORECAST_TODAY_ENTITY = "pv_forecast_today_entity"
CONF_PV_ACTUAL_TODAY_ENTITY = "pv_actual_today_entity"
CONF_WEATHER_ENTITY = "weather_entity"

# ── Config keys: Battery settings (Step 2) ───────────────────────
CONF_BATTERY_CAPACITY_WH = "battery_capacity_wh"
CONF_TARGET_SOC = "target_soc"
CONF_MIN_SOC = "min_soc"
CONF_UPDATE_INTERVAL = "update_interval"
# Battery-priority surplus semantics (community request, discussion #9):
#   False (default/legacy): excess = -grid - battery_power_net
#     → battery charging power counts as redirectable device surplus
#   True: excess = -grid - max(0, battery_power_net)
#     → batteries charge first; only genuine grid export is device surplus,
#       and battery discharge counts as a deficit (since 1.15.4). Without
#       battery power sensors: excess = -grid
CONF_BATTERY_PRIORITY = "battery_priority"

# Minutes without a new grid (or PV) power reading before AURUM treats the
# sensor as frozen (fail-safe mode, see modules/energy.py). 0 = off; an
# unavailable sensor is always detected.
CONF_SENSOR_TIMEOUT = "sensor_timeout"

# ── Config keys: Notifications ──────────────────────────────────
CONF_NOTIFY_SERVICE = "notify_service"

# ── Config keys: Price-aware scheduling (optional) ──────────────
CONF_PRICE_ENTITY = "price_entity"
CONF_PRICE_LEVEL_ENTITY = "price_level_entity"
CONF_CHEAP_PERIOD_ENTITY = "cheap_period_entity"
CONF_CHEAP_PERIOD_STARTS_IN_ENTITY = "cheap_period_starts_in_entity"

# ── Config keys: Devices (Options Flow) ──────────────────────────
CONF_DEVICES = "devices"

# ── Defaults ─────────────────────────────────────────────────────
DEFAULT_BATTERY_CAPACITY_WH = 5000
DEFAULT_TARGET_SOC = 80
DEFAULT_MIN_SOC = 10
DEFAULT_UPDATE_INTERVAL = 15
DEFAULT_SENSOR_TIMEOUT = 10  # minutes

# ── Device config keys ───────────────────────────────────────────
CONF_DEV_NAME = "name"
CONF_DEV_SWITCH_ENTITY = "switch_entity"
CONF_DEV_POWER_ENTITY = "power_entity"
CONF_DEV_NOMINAL_POWER = "nominal_power"
CONF_DEV_PRIORITY = "priority"
CONF_DEV_SOC_THRESHOLD = "soc_threshold"
CONF_DEV_STARTUP_DETECTION = "startup_detection"
CONF_DEV_HYSTERESIS_ON = "hysteresis_on"
CONF_DEV_HYSTERESIS_OFF = "hysteresis_off"
CONF_DEV_DEBOUNCE_ON = "debounce_on"
CONF_DEV_DEBOUNCE_OFF = "debounce_off"
CONF_DEV_MIN_ON_TIME = "min_on_time"
CONF_DEV_MIN_OFF_TIME = "min_off_time"
CONF_DEV_DEADLINE = "deadline"
CONF_DEV_ESTIMATED_RUNTIME = "estimated_runtime"
CONF_DEV_STOP_AFTER_RUNTIME = "stop_after_runtime"
CONF_DEV_INTERRUPTIBLE = "interruptible"
CONF_DEV_MANUAL_OVERRIDE_ENTITY = "manual_override_entity"
CONF_DEV_MUSS_HEUTE_ENTITY = "muss_heute_entity"
CONF_DEV_RESIDUAL_POWER = "residual_power"
# Per-device daily-reset hour (community request, discussion #11):
#   0  = midnight (default, existing behaviour)
#   9  = 09:00 — the runtime/energy counters reset at 09:00 so a cheap_grid
#        device runs on solar first during the day and only fills any runtime
#        shortfall from cheap grid overnight before the next reset.
CONF_DEV_DAY_START_HOUR = "day_start_hour"      # int 0-23
# Optional per-device run condition (community request, discussion #5):
# device may only run while <condition_entity> is below/above <value>,
# e.g. water heater only when sensor.boiler_temp is below 55.
CONF_DEV_CONDITION_ENTITY = "condition_entity"
CONF_DEV_CONDITION_OP = "condition_op"          # "below" | "above"
CONF_DEV_CONDITION_VALUE = "condition_value"
# Restart margin (thermostat band), in the sensor's own unit: once the
# reading has reached the limit, the condition stays unmet until the reading
# is back past the limit by this much ('below 55', margin 3: off at 55,
# allowed again below 52). 0 = no band (default, strict compare).
CONF_DEV_CONDITION_MARGIN = "condition_margin"
CONDITION_OP_BELOW = "below"
CONDITION_OP_ABOVE = "above"

# ── Device config keys: Price-aware scheduling ──────────────────
CONF_DEV_PRICE_MODE = "price_mode"
CONF_DEV_MAX_PRICE = "max_price"
# Upper limit for max_price in the hundredth of the currency per kWh.
# 1000, not 100: Nordic prices in öre/øre often exceed 100.
MAX_PRICE_LIMIT = 1000

# ── Device config keys: PV-power gate ───────────────────────────
# Raw-PV turn-on: run the device whenever actual PV generation is at
# or above this many watts AND battery SOC >= the device soc_threshold,
# independent of computed surplus/budget. 0 = disabled.
CONF_DEV_PV_POWER_THRESHOLD = "pv_power_threshold"

# ── Price modes ─────────────────────────────────────────────────
PRICE_MODE_SOLAR_ONLY = "solar_only"
PRICE_MODE_CHEAP_GRID = "cheap_grid"
# Like cheap_grid, but the price-based start/hold is also gated by the
# device's soc_threshold: below it, only genuine solar surplus can run
# the device — cheap grid price alone is not enough.
PRICE_MODE_CHEAP_GRID_SOC = "cheap_grid_soc"

# ── Device scheduling reasons ────────────────────────────────────
# Produced by DeviceManager (dev["_scheduling_reason"], published in
# device_states), consumed by the advisor and the cheap-grid binary
# sensor. Single definition point so producer and consumers can't drift.
SCHED_REASON_SURPLUS_AVAILABLE = "surplus_available"
SCHED_REASON_EXCESS_SUFFICIENT = "excess_sufficient"
SCHED_REASON_CHEAP_GRID = "cheap_grid"
SCHED_REASON_SOLAR_PV = "solar_pv"

# ── Device config keys: Startup Detection ────────────────────────
CONF_DEV_SD_POWER_THRESHOLD = "sd_power_threshold"
CONF_DEV_SD_DETECTION_TIME = "sd_detection_time"
CONF_DEV_SD_STANDBY_POWER = "sd_standby_power"
CONF_DEV_SD_FINISH_POWER = "sd_finish_power"
CONF_DEV_SD_FINISH_TIME = "sd_finish_time"
CONF_DEV_SD_MAX_RUNTIME = "sd_max_runtime"
# Power below which the machine is really off (W). Above 0 the "finished"
# push waits for it: dishwashers dry on at a few watts after the finish.
CONF_DEV_SD_OFF_POWER = "sd_off_power"
# Power watch (opt-in): a device AURUM switched on must reach a share of
# its nominal power within a grace time, or AURUM reports it.
CONF_DEV_POWER_WATCH = "power_watch"
# Cheap-grid runs continue at the battery reserve (v1.19.1, idea: psecker).
CONF_DEV_IGNORE_LOW_SOC = "ignore_low_soc"

# ── Device defaults ──────────────────────────────────────────────
DEFAULT_DEV_NOMINAL_POWER = 1000
DEFAULT_DEV_PRIORITY = 50
DEFAULT_DEV_SOC_THRESHOLD = 20
DEFAULT_DEV_HYSTERESIS_ON = 200
DEFAULT_DEV_HYSTERESIS_OFF = 100
DEFAULT_DEV_DEBOUNCE_ON = 300
DEFAULT_DEV_DEBOUNCE_OFF = 600
DEFAULT_DEV_MIN_ON_TIME = 600
DEFAULT_DEV_MIN_OFF_TIME = 60
DEFAULT_DEV_RESIDUAL_POWER = 100

# ── Device defaults: Startup Detection ───────────────────────────
DEFAULT_DEV_SD_POWER_THRESHOLD = 5
DEFAULT_DEV_SD_DETECTION_TIME = 5
DEFAULT_DEV_SD_STANDBY_POWER = 3
# Between standby and the start threshold: the finish check is strict
# (power < finish), so a threshold at standby is never reached by an idle
# device, and one above the start threshold re-detects a finished machine.
# See devices.sd_finish_threshold().
DEFAULT_DEV_SD_FINISH_POWER = 4
DEFAULT_DEV_SD_FINISH_TIME = 600
DEFAULT_DEV_SD_MAX_RUNTIME = 10800
# 0: the "finished" push is sent at the program finish (as before 1.18).
DEFAULT_DEV_SD_OFF_POWER = 0

# ── Battery modes ────────────────────────────────────────────────
MODE_NORMAL = "normal"
MODE_LOW_SOC = "low_soc"
MODE_CHARGING = "charging"

# ── Device states ────────────────────────────────────────────────
DEVICE_ACTIVE_STATES = ("on", "running", "manual_override")
# Published when the device's switch is unavailable/unknown: AURUM cannot
# tell whether it is on, so it sends no commands and allocates no power.
DEVICE_STATE_UNAVAILABLE = "unavailable"

# ── Input health (hub sensors) ───────────────────────────────────
INPUT_OK = "ok"
INPUT_UNAVAILABLE = "unavailable"   # missing / unavailable / not a number
INPUT_STALE = "stale"               # no new reading within sensor_timeout

# ── Startup Detection states ─────────────────────────────────────
SD_STATE_STANDBY = "standby"
SD_STATE_DETECTED = "detected"
SD_STATE_WAITING = "waiting"
SD_STATE_RUNNING = "running"
SD_STATE_DONE = "done"

# ── Deficit tolerance timers ────────────────────────────────────
DEFAULT_EXCESS_DEFICIT_TOLERANCE = 60   # seconds
DEFAULT_SOC_GRID_DEFICIT_TOLERANCE = 90  # seconds


# ── Auto-switch entity ID helpers ────────────────────────────────
def override_entity_id(slug: str) -> str:
    """Return the deterministic entity_id for the manual override switch."""
    return f"switch.aurum_{slug}_override"


def muss_heute_entity_id(slug: str) -> str:
    """Return the deterministic entity_id for the 'must run today' switch."""
    return f"switch.aurum_{slug}_muss_heute"


def disable_entity_id(slug: str) -> str:
    """Return the deterministic entity_id for the 'disable' (force-off) switch."""
    return f"switch.aurum_{slug}_disable"


# ── Per-device unique_ids (keyed on the stable device id, v1.19) ──
# Entry-scoped entities: f"{entry_id}_{device id}{suffix}".
DEVICE_UID_SUFFIXES = (
    "", "_power", "_runtime", "_energy", "_active", "_soc_threshold",
    "_max_price", "_pv_power_threshold", "_deadline", "_program_duration")
# Switches: f"aurum_{device id}_{suffix}".
SWITCH_UID_SUFFIXES = ("override", "muss_heute", "disable")


def device_unique_ids(entry_id: str, uid: str) -> set[str]:
    """Every unique_id one device's entities have."""
    return ({f"{entry_id}_{uid}{s}" for s in DEVICE_UID_SUFFIXES}
            | {f"aurum_{uid}_{s}" for s in SWITCH_UID_SUFFIXES})
