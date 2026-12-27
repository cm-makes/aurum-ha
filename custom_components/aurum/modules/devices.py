"""
AURUM – Device Manager
=======================
Priority-based surplus distribution to household devices.
Supports hysteresis, debounce, min on/off times, deficit tolerance,
switch penalty, startup detection with WAITING state, SD preemption,
and priority-based shedding.

Ported 1:1 from HELIOS logic (without thermal model, comfort temps, TRV).
"""

import logging
from datetime import datetime, timedelta

from . import program_learning
from .helpers import (
    device_id, get_float, get_power_w, get_state_safe, slugify)
from ..const import (
    CONF_DEVICES,
    MODE_NORMAL,
    MODE_CHARGING,
    SD_STATE_STANDBY,
    SD_STATE_DETECTED,
    SD_STATE_WAITING,
    SD_STATE_RUNNING,
    DEFAULT_DEV_NOMINAL_POWER,
    DEFAULT_DEV_PRIORITY,
    DEFAULT_DEV_SOC_THRESHOLD,
    DEFAULT_DEV_HYSTERESIS_ON,
    DEFAULT_DEV_HYSTERESIS_OFF,
    DEFAULT_DEV_DEBOUNCE_ON,
    DEFAULT_DEV_DEBOUNCE_OFF,
    DEFAULT_DEV_MIN_ON_TIME,
    DEFAULT_DEV_MIN_OFF_TIME,
    DEFAULT_DEV_RESIDUAL_POWER,
    DEFAULT_DEV_SD_FINISH_POWER,
    DEFAULT_EXCESS_DEFICIT_TOLERANCE,
    DEFAULT_SOC_GRID_DEFICIT_TOLERANCE,
    SCHED_REASON_SURPLUS_AVAILABLE,
    SCHED_REASON_EXCESS_SUFFICIENT,
    SCHED_REASON_CHEAP_GRID,
    SCHED_REASON_SOLAR_PV,
    PRICE_MODE_CHEAP_GRID,
    PRICE_MODE_CHEAP_GRID_SOC,
    override_entity_id,
    muss_heute_entity_id,
    disable_entity_id,
    DEVICE_STATE_UNAVAILABLE,
)

_LOGGER = logging.getLogger(__name__)

# Surplus used for decisions while the surplus is unknown (grid meter or a
# battery power sensor failed, see energy.py): a deficit no device can
# start on and every surplus run is shed for after debounce_off. Never
# logged or published.
_BLIND_DEFICIT_W = -1_000_000.0

# Pending turn-off reasons that do not depend on the measured deficit: the
# shedding stage executes them even when the meter shows no import. Other
# reasons (excess_deficit, soc_grid_deficit, price_no_longer_cheap) stay
# deficit-limited, so a price-ended device that surplus still covers keeps
# running instead of an off/on.
_FORCED_STOP_REASONS = frozenset({"pv_below_threshold"})

# A device reserves surplus for itself while it debounces (see update())
# only while its starts take. After this many AURUM starts within the
# window that were seen off on the next cycle (broken relay, tripped
# overpower protection, an automation switching it straight back off, a
# switch stuck at 'unknown'), it reserves nothing until it is seen on or
# the failures are older than the window. Otherwise it kept re-arming and
# held every lower-priority device back for good.
_RESERVE_MAX_FAILED_STARTS = 2
_FAILED_START_WINDOW = timedelta(hours=1)
# How long a device may reserve surplus without starting (see _reserve).
_RESERVE_MAX_CLAIM = timedelta(minutes=15)

# User-facing push/persistent notification texts. The HA config-flow
# strings live in strings.json/translations, but these runtime
# notifications are emitted from control-loop code, so they carry their
# own small EN/DE table. English is the default/fallback; German is used
# when the HA UI language is German.
_NOTIFY_STRINGS = {
    "runtime_target_reached": {
        "en": "⏱️ {name}: daily runtime reached ({minutes} min) – switched off",
        "de": "⏱️ {name}: Tageslaufzeit erreicht ({minutes} min) – ausgeschaltet",
    },
    "sd_detected": {
        "en": "🔍 {name} detected – waiting for PV surplus",
        "de": "🔍 {name} erkannt – wartet auf PV-Überschuss",
    },
    "deadline_start": {
        "en": "⚠️ {name} started by deadline (grid power)",
        "de": "⚠️ {name} per Deadline gestartet (Netzstrom)",
    },
    "device_disabled": {
        "en": "🚫 {name} disabled – switched off and removed from control",
        "de": "🚫 {name} deaktiviert – ausgeschaltet und aus der Steuerung",
    },
    "sd_running": {
        "en": "▶️ {name} is running now (PV surplus)",
        "de": "▶️ {name} läuft jetzt (PV-Überschuss)",
    },
    "sd_finished": {
        "en": "✅ {name} finished! Runtime: {minutes} min ({reason})",
        "de": "✅ {name} fertig! Laufzeit: {minutes} min ({reason})",
    },
    "preempt": {
        "en": "⚡ {victims} off → room for {name}",
        "de": "⚡ {victims} aus → Platz für {name}",
    },
    "power_watch_retry": {
        "en": ("⚠️ {name} draws no power: on since {since} ({minutes} min), "
               "{power} W instead of at least {threshold} W. AURUM switches "
               "it off once and on again if it is still wanted."),
        "de": ("⚠️ {name} zieht keinen Strom: seit {since} an ({minutes} "
               "min), {power} W statt mindestens {threshold} W. AURUM "
               "schaltet einmal aus und wieder ein, wenn es weiter "
               "gebraucht wird."),
    },
    "power_watch_fault": {
        "en": ("⚠️ {name} still draws no power: on since {since} "
               "({minutes} min), {power} W instead of at least {threshold} "
               "W. Please check the device (mode, thermostat, fuse)."),
        "de": ("⚠️ {name} zieht weiter keinen Strom: seit {since} an "
               "({minutes} min), {power} W statt mindestens {threshold} W. "
               "Bitte das Gerät prüfen (Modus, Thermostat, Sicherung)."),
    },
}

# How far above the standby power a finish threshold that was not chosen on
# purpose is raised (see sd_finish_threshold).
_SD_FINISH_MARGIN_W = 1

# Finish threshold the config flow stored up to 1.16.3 for every device
# whose user left the field alone (with the same 3 W standby default).
_SD_OLD_DEFAULT_FINISH_W = 3

# Finish thresholds the config flow stores for a user who leaves the field
# alone: the old default and the current one.
_SD_STORED_DEFAULT_FINISH_W = (
    _SD_OLD_DEFAULT_FINISH_W, DEFAULT_DEV_SD_FINISH_POWER)

# "Finished" push at the real off (sd_off_power): the power must stay
# below it this long, and the push waits at most this long after the
# program finish. Dishwashers dry on for 13-39 min at about 3 W.
_SD_OFF_HOLD_S = 20
_SD_OFF_MAX_WAIT_S = 3600

# Power watch (opt-in, regular devices with a power sensor): a device AURUM
# switched on must reach max(_PW_MIN_W, _PW_SHARE x nominal) at least once
# within _PW_GRACE_S, seen in _PW_MIN_SAMPLES readings. Once reached the
# start is confirmed: a thermostat cycling to 0 W later never counts.
# Measured in HELIOS on 7 heaters (583 starts): power came within 31 s,
# cloud plugs included. One retry per incident; an incident ends when the
# device draws power again, or after _PW_INCIDENT_S.
_PW_GRACE_S = 180
_PW_SHARE = 0.25
_PW_MIN_W = 5
_PW_MIN_SAMPLES = 2
_PW_INCIDENT_S = 12 * 3600
_PW_RETRY_REASON = "power_watch_retry"

# Start reserve of a program that has just started (see
# _sd_start_reserve_w): held for at most this long after the start ...
_SD_START_RESERVE_S = 1800
# ... or until the measured power has reached this share of the expected
# peak (the nominal power) once.
_SD_PEAK_REACHED_SHARE = 0.9
# While a start reserve is held and for this long after its release,
# starts that respect it also check the measured surplus: the smoothed one
# falls by only alpha_up (0.2) of a drop per 15 s reading, so it has taken
# in about 93 % of a heating that has just begun after 180 s.
_SD_RESERVE_SETTLE_S = 180


def _sd_finish_not_chosen(standby_w, finish_w):
    """True for a finish threshold the user did not pick on purpose.

    - Equal to a standby power of 3 W or more: the old 3 W / 3 W default,
      or a pair raised together as the old help text said ("Usually same
      as standby"). An equal pair below the old default (2 W / 2 W) can
      only come from lowering both on purpose, so it is kept.
    - A stored default (3 W or 4 W) left alone while the standby power was
      raised above it.
    """
    if finish_w == standby_w:
        return standby_w >= _SD_OLD_DEFAULT_FINISH_W
    return finish_w < standby_w and finish_w in _SD_STORED_DEFAULT_FINISH_W


def sd_finish_threshold(standby_w, finish_w, start_w):
    """Program-finished threshold that startup detection uses (W).

    The finish check is strict (power < threshold), so a threshold at the
    standby power is never reached by a machine idling at its standby: only
    Max runtime ends the program, hours late. Up to 1.16.3 the default and
    the help text put it exactly there (3 W for 3 W standby). Only values
    that were not chosen on purpose (_sd_finish_not_chosen) are raised, to
    1 W above standby: enough for a meter that reads a little above the
    entered standby (3.2-3.4 W for 3 W), but no further, because the wider
    the band, the more quiet program phases (dishwasher drying) pass for
    the end.

    Any other value at or below standby is used as set. It comes from a
    deliberate edit, typically for a machine that really idles lower than
    the entered standby (a plug that does not count its own draw idles at
    about 0.5 W) and whose drying phase ended the program too early.
    Raising it would bring that back, and the following pump-out would be
    detected as a new program and its plug cut. Kept as set, it at worst
    leaves the end to Max runtime, as before.

    It never exceeds the start threshold: a finished machine idling between
    the two would be detected as a new program at once and its plug cut.
    """
    if _sd_finish_not_chosen(standby_w, finish_w):
        finish_w = standby_w + _SD_FINISH_MARGIN_W
    return min(finish_w, start_w)


class DeviceManager:
    """Manage priority-based device switching (HELIOS-compatible logic)."""

    def __init__(self, hass, config):
        self.hass = hass
        self.config = config
        self.action_csv = None
        self.notifications = None  # Set by coordinator if available
        self.pricing = None  # Set by coordinator if pricing module active

        # UI language for runtime notifications ("en" fallback).
        self.lang = getattr(hass, "language", "en") or "en"

        # Fail-safe flags of the current cycle (set in update()).
        self._surplus_blind = False
        self._soc_unknown = False
        # A start reserve is held or was released less than
        # _SD_RESERVE_SETTLE_S ago (_update_sd_start_reserves).
        self._reserve_settling = False
        self._reserve_released_recently = False
        # When AURUM last switched a device on (_turn_on): the smoothed
        # surplus shows that load only after a few minutes.
        self._last_start_at = None

        # Global settings
        self.excess_deficit_tolerance = config.get(
            "excess_deficit_tolerance", DEFAULT_EXCESS_DEFICIT_TOLERANCE)
        self.soc_grid_deficit_tolerance = config.get(
            "soc_grid_deficit_tolerance", DEFAULT_SOC_GRID_DEFICIT_TOLERANCE)

        # Load device configs
        self.devices = []
        for dev_cfg in config.get(CONF_DEVICES, []):
            self.devices.append(self._init_device(dev_cfg))

        # Sort by priority (highest first)
        self.devices.sort(key=lambda d: d["priority"], reverse=True)

    def _init_device(self, cfg):
        """Initialize a device from config dict."""
        name = cfg.get("name", "Unknown")
        sd_start = cfg.get("sd_power_threshold", 5)
        sd_standby = cfg.get("sd_standby_power", 3)
        # The config flow stores every SD field, so devices set up with the
        # old 3 W default keep it: correct it here, not only for new ones.
        sd_finish_cfg = cfg.get("sd_finish_power", sd_standby)
        sd_finish = sd_finish_threshold(sd_standby, sd_finish_cfg, sd_start)
        if cfg.get("startup_detection"):
            self._log_sd_thresholds(
                name, sd_standby, sd_finish_cfg, sd_finish, sd_start)
        return {
            # Identity
            "name": name,
            "slug": slugify(name),
            # Stable across renames: unique_ids and the state file use it.
            "id": device_id(cfg),

            # Entities
            "switch_entity": cfg.get("switch_entity"),
            "power_entity": cfg.get("power_entity"),

            # Parameters
            "nominal_power": max(1, cfg.get(
                "nominal_power", DEFAULT_DEV_NOMINAL_POWER)),
            "priority": cfg.get("priority", DEFAULT_DEV_PRIORITY),
            "soc_threshold": cfg.get(
                "soc_threshold", DEFAULT_DEV_SOC_THRESHOLD),
            "hysteresis_on": cfg.get(
                "hysteresis_on", DEFAULT_DEV_HYSTERESIS_ON),
            "hysteresis_off": cfg.get(
                "hysteresis_off", DEFAULT_DEV_HYSTERESIS_OFF),
            "debounce_on": cfg.get("debounce_on", DEFAULT_DEV_DEBOUNCE_ON),
            "debounce_off": cfg.get("debounce_off", DEFAULT_DEV_DEBOUNCE_OFF),
            "min_on_time": cfg.get("min_on_time", DEFAULT_DEV_MIN_ON_TIME),
            "min_off_time": cfg.get("min_off_time", DEFAULT_DEV_MIN_OFF_TIME),

            # Behavior
            "interruptible": cfg.get("interruptible", True),
            "manual_override_entity": cfg.get("manual_override_entity"),
            "muss_heute_entity": cfg.get("muss_heute_entity"),
            "disable_entity": cfg.get("disable_entity"),
            "residual_power": cfg.get(
                "residual_power", DEFAULT_DEV_RESIDUAL_POWER),

            # Run condition (optional prerequisite, e.g. boiler temp < 55)
            "condition_entity": cfg.get("condition_entity"),
            "condition_op": cfg.get("condition_op", "below"),
            "condition_value": cfg.get("condition_value"),
            # Restart margin (thermostat band), 0 = strict compare.
            "condition_margin": cfg.get("condition_margin", 0),
            # The condition whose limit the reading reached and has not
            # left by the margin yet ([entity, op, limit]), or None. See
            # _condition_met.
            "_cond_latch": None,

            # Price-aware scheduling
            "price_mode": cfg.get("price_mode", "solar_only"),
            "max_price": cfg.get("max_price", 0),

            # PV-power gate: raw PV >= threshold + SOC ok → run on solar,
            # bypassing the budget cap. 0 = disabled (backward compatible).
            "pv_power_threshold": cfg.get("pv_power_threshold", 0),

            # Deadline scheduling
            "deadline": cfg.get("deadline"),           # "HH:MM" or None
            "estimated_runtime": cfg.get("estimated_runtime", 0),  # minutes
            "stop_after_runtime": cfg.get("stop_after_runtime", False),
            "force_started": False,
            "_scheduling_reason": None,
            # "Must run today" as a job: runtime_today_s when muss_heute was
            # switched on. Only runtime after that counts towards the job.
            "_mh_runtime_base": 0,
            "_mh_prev": None,      # last seen muss_heute state (edge detect)
            "_mh_since": None,     # when muss_heute was armed (deadline anchor)

            # Daily-reset hour for the runtime/energy counters (0-23).
            # 0 = midnight (default). See const.CONF_DEV_DAY_START_HOUR.
            "day_start_hour": int(cfg.get("day_start_hour", 0) or 0),
            "_last_reset": None,   # datetime of this device's last reset

            # Startup detection
            "startup_detection": cfg.get("startup_detection", False),
            "sd_state": "",
            "sd_power_threshold": sd_start,
            "sd_detection_time": cfg.get("sd_detection_time", 5),
            "sd_max_runtime": cfg.get("sd_max_runtime", 10800),
            "sd_standby_power": sd_standby,
            "sd_finish_power": sd_finish,
            "sd_finish_time": cfg.get("sd_finish_time", 600),
            "sd_min_runtime": cfg.get("sd_min_runtime", 300),
            # Power below which the machine is really off. Above 0 (and
            # with a power sensor) the "finished" push is held back from
            # the program finish until then (_sd_check_finished_push).
            "sd_off_power": float(cfg.get("sd_off_power") or 0),
            # The held-back push: program finish time, runtime, reason.
            "sd_notify_since": None,
            "sd_notify_runtime_s": None,
            "sd_notify_reason": None,
            "_sd_off_below_since": None,
            "sd_detected_at": None,
            "sd_waiting_since": None,
            "sd_running_since": None,
            "sd_lockout_until": None,
            "sd_power_above_since": None,
            "sd_power_below_since": None,
            # Program learning (program_learning.py): the finished runs,
            # the run being recorded, whether the end of the last one is
            # still open (sd_off_power), and why the last was not learned.
            "sd_learned_runs": [],
            "sd_learn_run": None,
            "sd_learn_open": None,
            "sd_learn_skip": None,
            # Runtime counted for the current program, as in runtime_today_s
            # (the 'finished' push reports it). None: not tracked (a run
            # restored from an older state file); the push then falls back
            # to the time since sd_running_since.
            "sd_run_runtime_s": None,
            # Set when a program is finished by max_runtime while it still
            # draws power. Blocks re-detection until the power has stayed
            # at standby for sd_finish_time, so the still-running program
            # is not detected as a new start and paused mid-cycle.
            "sd_rearm_pending": False,
            "_sd_rearm_below_since": None,
            # Start reserve: sd_running_since of the run whose expected
            # peak has been measured (None: not yet), the watts this
            # machine keeps free this cycle, when it last released one,
            # and whether this device's start is held back by another
            # machine's reserve.
            "sd_peak_run": None,
            "_sd_start_reserve_w": 0.0,
            "_sd_reserve_released_at": None,
            "_start_reserve_hold": False,

            # Runtime & energy state
            "on_since": None,
            "last_on": None,
            "last_off": None,
            "runtime_today_s": 0,
            "energy_today_wh": 0.0,
            "total_switches": 0,
            "_runtime_tick": None,

            # Surplus tracking
            "excess_since": None,          # When excess first became sufficient
            "_excess_deficit_since": None,  # Deficit tolerance timer
            "_soc_grid_deficit_since": None,  # SOC grid deficit timer
            "_pv_gate_low_since": None,     # PV-gate release tolerance timer
            "_switch_times": [],            # Recent switch timestamps
            "_pending_off": None,           # Deferred turn-off reason
            "_cached_on": False,            # Cached is_on state for shedding
            "_start_unconfirmed": False,    # 'on' sent, not yet seen on
            "_failed_starts": [],           # Starts next seen off (times)
            "_reserve_since": None,         # First cycle of the current claim
            "_reserve_last": None,          # Last reserving cycle
            "_reserve_lapsed_at": None,     # When the claim lapsed

            # Power watch (_power_watch). _pw_since: when AURUM switched
            # the device on and the start is not confirmed yet (None: not
            # watching).
            "power_watch": bool(cfg.get("power_watch", False)),
            # Cheap-grid starts and runs continue at the battery reserve.
            "ignore_low_soc": bool(cfg.get("ignore_low_soc", False)),
            "_pw_since": None,
            "_pw_samples": 0,
            "_pw_fault": False,
            "_pw_incident_since": None,
            "_pw_notified": False,
            "_pw_retry_done": False,
            "_pw_retry_pending": False,

            # Manual override
            "managed_on": False,

            # The switch could not be read (unavailable at restore, or
            # during a cycle): the control state is kept and cross-checked
            # against the switch on the first cycle it reports again.
            "_switch_recheck": False,
        }

    def _log_sd_thresholds(self, name, standby, finish_cfg, finish, start):
        """One log line per setup for a startup-detection device whose
        finish threshold AURUM changes or whose thresholds look off; none
        for a consistent config."""
        if standby >= start:
            # The standby power is what to fix: a machine idling there is
            # above the start threshold and detected as a new program, and
            # no finish threshold is both above standby and not above the
            # start threshold.
            msg = (f"standby {standby:g} W must be below the start "
                   f"threshold {start:g} W")
            if finish != finish_cfg:
                msg += (f", using finish threshold {finish:g} W instead of "
                        f"{finish_cfg:g} W")
        elif finish_cfg > start:
            msg = (f"finish threshold {finish_cfg:g} W must not be above "
                   f"the start threshold {start:g} W, using {finish:g} W")
        elif finish != finish_cfg:
            msg = (f"finish threshold {finish_cfg:g} W is not above standby "
                   f"{standby:g} W, so a machine idling at its standby never "
                   f"finishes: using {finish:g} W")
        elif finish <= standby:
            relation = "is below" if finish < standby else "equals"
            msg = (f"finish threshold {finish:g} W {relation} standby "
                   f"{standby:g} W, kept as set: a program counts as "
                   f"finished only once the power stays below {finish:g} W")
        else:
            return
        self.hass.log(f"AURUM SD [{name}]: {msg}")

    # ══════════════════════════════════════════════════════════════
    #  MAIN UPDATE (HELIOS-compatible)
    # ══════════════════════════════════════════════════════════════

    def update(self, shared):
        """Main device control loop (ported from HELIOS)."""
        now = shared["now"]
        excess = shared.get("excess_for_devices", 0)        # EMA (turn-on)
        excess_raw = shared.get("excess_raw_for_devices", 0)  # RAW (turn-off)
        battery_soc = shared.get("battery_soc", -1)
        battery_mode = shared.get("battery_mode", MODE_NORMAL)

        # SOC unknown (sensor configured but down, see energy.py): starts
        # treat it as below every device threshold, so nothing new uses
        # the battery. Running devices are not shed on SOC grounds (an
        # unknown SOC is not a low one): soc_off = -1 skips those checks.
        self._soc_unknown = battery_soc is None
        if self._soc_unknown:
            battery_soc = 0.0
        soc_off = -1 if self._soc_unknown else battery_soc

        # Raw PV generation (W) for the pv_power_threshold gate. Stashed on
        # self so _should_turn_on / _should_turn_off can read it without
        # threading it through every call site.
        self._pv_power_now = shared.get("pv_power", 0)

        # Grid-only excess: how much PV is being exported to grid right now.
        # Used as fallback when battery SOC is below device threshold —
        # device is allowed to run on genuine export even without full surplus.
        # Positive = exporting to grid (= usable), negative = importing.
        grid_excess = -shared.get("grid_power_ema_asym", 0)
        # The same, as measured now (starts while a start reserve settles).
        grid_excess_raw = -shared.get("grid_power_raw", -grid_excess)

        # Fail-safe: grid meter or a battery power sensor failed, so the
        # surplus is unknown. Decisions see a deficit instead: nothing
        # starts on surplus and devices AURUM started on surplus are shed
        # after debounce_off. Price grants, deadline starts, the PV gate
        # and running programs don't depend on the surplus and continue.
        # excess/excess_raw keep the published values for the action log.
        self._surplus_blind = bool(shared.get("surplus_blind"))
        dec_excess, dec_excess_raw = excess, excess_raw
        if self._surplus_blind:
            dec_excess = dec_excess_raw = _BLIND_DEFICIT_W
            grid_excess = grid_excess_raw = _BLIND_DEFICIT_W

        # PV Budget cap: maximum power AURUM may allocate to devices today.
        # None when budget module is not active.
        device_budget_w = shared.get("device_budget_w")

        # Start reserves of programs that have just started. Before any
        # start of this cycle (a start in this cycle is newly_allocated),
        # and also at the battery reserve, so a peak is seen there too.
        self._update_sd_start_reserves(now)

        # Record running programs here, before any branch: at the battery
        # reserve and under the override they are to be learned too.
        self._observe_programs(now)

        # ── Emergency: battery charging → turn off everything ────
        if battery_mode == MODE_CHARGING:
            for dev in self.devices:
                # Manual override → AURUM must not touch the device in ANY
                # cycle, including this emergency (contract of the override
                # switch). Keeps externally-driven cycles (e.g. an
                # anti-legionella boost above the run-condition threshold)
                # from being killed when SOC drops to min_soc.
                if self._is_manual_override(dev):
                    if self._switch_state(dev) is None:
                        # Unreachable plug: nothing observed, as in the
                        # normal loop (time nobody saw must not finish or
                        # detect a program).
                        self._restart_sd_timers(dev)
                        if dev.get("_runtime_tick") or dev.get("on_since"):
                            dev["_runtime_tick"] = now
                        continue
                    was_on = self._is_device_on(dev)
                    if was_on and dev["on_since"] is None:
                        dev["on_since"] = now
                    if dev["startup_detection"]:
                        # Keep watching at the reserve too (the observer
                        # never switches): a program run under override
                        # here was cut or paused on release before.
                        actual_power, power_known = (
                            self._read_device_power(dev) if was_on
                            else (0, True))
                        if was_on and dev["sd_state"] == SD_STATE_RUNNING:
                            self._accumulate_runtime(dev, now, actual_power)
                        self._sd_observe_override(
                            dev, was_on, actual_power, now, excess,
                            battery_soc, power_known=power_known)
                    else:
                        self._restart_sd_timers(dev)
                    continue
                # Opted in and a cheap price applies right now: the device
                # runs on grid, which the reserve doesn't protect against.
                if self._reserve_exempt(dev, soc_off):
                    self._cheap_grid_at_reserve(dev, now, excess, battery_soc)
                    continue
                # The SD state machine is skipped this cycle: quiet and
                # detection time must be observed again afterwards.
                self._restart_sd_timers(dev)
                # SD devices in standby: keep Shelly ON (3-5W)
                if (dev["startup_detection"]
                        and dev["sd_state"] in ("", SD_STATE_STANDBY)):
                    continue
                # SD running: don't interrupt program
                if (dev["startup_detection"]
                        and dev["sd_state"] == SD_STATE_RUNNING):
                    if not self._is_device_on(dev):
                        # Plug off at the reserve: not runtime either.
                        dev["_runtime_tick"] = now
                    continue
                if self._is_device_on(dev):
                    self._turn_off(dev, now, excess, battery_soc,
                                   "battery_charging")
            self._publish_device_states(shared, battery_soc)
            return

        # ── Control each device (priority-ordered) ───────────────
        available_excess = excess
        devices_on = 0
        newly_allocated = 0.0
        # Priority reservation: (priority, W) of every off device that is
        # waiting out its debounce toward a surplus start this cycle, with
        # the surplus that start needs (_start_need_w). Lower-priority
        # devices see the surplus minus these watts for their own surplus
        # start. Without it a device with a shorter debounce_on further
        # down started first, its load pushed the surplus below the higher
        # device's need and reset that device's timer, so the higher device
        # never started. A device whose start is blocked for another reason
        # (budget cap, min_off_time, run condition, runtime target, SOC,
        # disabled, override) or whose starts don't take does not reserve,
        # so it cannot strand surplus.
        reservations = []

        # Surplus for starts that respect start reserves: while one is held
        # or settling, the lower of the smoothed and the measured surplus.
        # A program's reserve shrinks with what it draws at once, but the
        # smoothed surplus takes minutes to show that draw: right after the
        # heating began it still read the power the heating now takes, so
        # with a short debounce a second machine started on it.
        start_excess, start_grid = dec_excess, grid_excess
        settled_excess = min(dec_excess, dec_excess_raw)
        settled_grid = min(grid_excess, grid_excess_raw)
        if self._reserve_settling:
            start_excess, start_grid = settled_excess, settled_grid
        # The same lag after any start: a higher-priority device has just
        # been switched on (its reservation ended with the start), but the
        # smoothed surplus still reads the power it now takes, so a lower
        # device with a short debounce started on it. For the settle time
        # every surplus start uses the lower of smoothed and measured.
        recent_start = (
            self._last_start_at is not None
            and (now - self._last_start_at).total_seconds()
            < _SD_RESERVE_SETTLE_S)
        if recent_start:
            start_excess, start_grid = settled_excess, settled_grid
        free_excess, free_grid = (
            (settled_excess, settled_grid)
            if recent_start or self._reserve_released_recently
            else (dec_excess, grid_excess))
        # Highest priority among the devices held back by a start reserve
        # this cycle (devices run highest first, so the first one): the
        # reserved surplus is its claim, so interruptible devices of
        # strictly lower priority respect the reserve too. Equal
        # priorities don't hold each other back, as for the reservations.
        claimed_prio = None
        # A program with a power sensor has started this cycle. It holds a
        # start reserve from the next cycle on, so waiting programs don't
        # switch devices off for themselves meanwhile.
        program_started = False

        for dev in self.devices:
            # When muss_heute was armed: the deadline means the first
            # HH:MM after that moment, so "by 07:00" armed at 21:00 is
            # tomorrow morning, not a missed deadline (all device types).
            # Tracked even while the plug is offline: the arm time is the
            # user's, not the device's.
            self._track_deadline_anchor(dev, now)
            switch = self._switch_state(dev)
            if switch is None:
                # Switch unavailable or missing (plug offline, integration
                # not loaded): AURUM cannot tell whether the device is on.
                # Send no command (HA drops it anyway), allocate no power,
                # count no runtime (the tick moves with the clock), and keep
                # the SD state. Quiet/standby timers restart: time nobody
                # observed must not finish or detect a program.
                dev["_cached_on"] = False
                dev["_pending_off"] = None
                self._restart_sd_timers(dev)
                # Nobody saw the start: the power watch has no verdict.
                dev["_pw_since"] = None
                dev["excess_since"] = None
                dev["_excess_deficit_since"] = None
                dev["_soc_grid_deficit_since"] = None
                dev["_pv_gate_low_since"] = None
                if dev.get("_runtime_tick") or dev.get("on_since"):
                    dev["_runtime_tick"] = now
                dev["_switch_recheck"] = True
                continue
            if dev.get("_switch_recheck"):
                if self.hass.get_state(dev["switch_entity"]) == "unknown":
                    # Not a real reading yet (an MQTT switch reloading):
                    # keep the run and the pending check. The device is
                    # handled as off meanwhile, so a start can still be
                    # commanded; the clock moves without counting runtime.
                    if dev.get("_runtime_tick") or dev.get("on_since"):
                        dev["_runtime_tick"] = now
                else:
                    self._apply_switch_crosscheck(
                        dev, switch == "on", now, keep_managed=True)
            was_on = switch == "on"
            dev["_cached_on"] = was_on
            # A start AURUM sent that is seen off on the next cycle did not
            # take. Seen on, the device's starts work: forget the failures.
            # Only the latest ones count (a cheap-grid start is retried
            # every cycle).
            if was_on:
                dev["_failed_starts"] = []
            elif dev["_start_unconfirmed"]:
                dev["_failed_starts"] = (dev["_failed_starts"] + [now])[
                    -_RESERVE_MAX_FAILED_STARTS:]
            dev["_start_unconfirmed"] = False
            actual_power, power_known = (
                self._read_device_power(dev) if was_on else (0, True))
            if not was_on:
                # Seen off: the start the power watch waited for is over.
                dev["_pw_since"] = None
            if dev["startup_detection"]:
                self._sd_check_finished_push(
                    dev, now, actual_power, power_known)

            # Accumulate runtime + energy (SD: only count RUNNING state)
            if was_on:
                if (not dev["startup_detection"]
                        or dev["sd_state"] == SD_STATE_RUNNING):
                    self._accumulate_runtime(dev, now, actual_power)
            elif (dev["startup_detection"]
                    and dev["sd_state"] == SD_STATE_RUNNING):
                # Plug off mid-run: the off time is not runtime. The finish
                # accumulates from the last tick, so without this it added
                # the whole off span to the runtime and the finished push.
                dev["_runtime_tick"] = now

            # ── 0a. "Must run today" job bookkeeping (regular devices) ──
            # The job is the estimated_runtime counted from when muss_heute
            # was switched on. Once done, muss_heute auto-resets (with or
            # without stop_after_runtime). A deadline force-start keeps its
            # shedding immunity only while the job is open: before 1.15.4 a
            # forced device stayed on grid until the next daily reset and
            # muss_heute never reset, so it repeated every day.
            if not dev["startup_detection"]:
                mh_on = self._track_muss_heute(dev)
                if mh_on and self._muss_heute_job_done(dev):
                    self._reset_muss_heute(dev)
                    mh_on = False
                if dev["force_started"] and not mh_on:
                    dev["force_started"] = False

            # ── 0. Disable (force-off) → hard kill-switch ───────
            # Beats manual override, deadline and PV logic. Keeps the
            # device off every cycle until the disable switch is cleared.
            if self._is_disabled(dev):
                dev["_pending_off"] = None
                self._restart_sd_timers(dev)
                if was_on:
                    self._turn_off(dev, now, excess, battery_soc,
                                   "device_disabled")
                    self._notify(
                        self._t("device_disabled", name=dev['name']),
                        tag=f"aurum_disable_{dev['name']}")
                continue

            # ── 1. Manual override → skip device ────────────────
            # No switch command. Startup detection keeps watching the
            # power, so a program run under override is not cut on release.
            if self._is_manual_override(dev):
                # Release timers start over after the override.
                dev["_pv_gate_low_since"] = None
                # The user's device now: no verdict, no retry.
                dev["_pw_since"] = None
                if was_on:
                    dev["_pending_off"] = None
                    if dev["on_since"] is None:
                        dev["on_since"] = now
                    devices_on += 1
                if dev["startup_detection"]:
                    self._sd_observe_override(
                        dev, was_on, actual_power, now, excess,
                        battery_soc, power_known=power_known)
                else:
                    self._restart_sd_timers(dev)
                continue

            # ── 1b. Device on but not managed → track, apply turn-off logic ──
            # Only skip when override switch is explicitly ON (block 1).
            # A manually-started device still gets evaluated for turn-off
            # (e.g. battery protection, insufficient surplus) so AURUM can
            # shed it like any other device when needed.
            if was_on and not dev["managed_on"]:
                if dev["on_since"] is None:
                    dev["on_since"] = now
                # Fall through to step 2/3 for turn-off evaluation

            # ── 1c. Runtime target reached → enforce stop ────────
            # Direct turn-off, NOT via _pending_off: the shedding stage
            # only acts when there is a power deficit, but the runtime
            # stop must also fire at full PV surplus. SD devices are
            # handled inside the state machine (block new starts, never
            # interrupt a RUNNING program mid-cycle).
            if (not dev["startup_detection"]
                    and self._runtime_target_reached(dev)):
                if was_on:
                    on_s = ((now - dev["on_since"]).total_seconds()
                            if dev["on_since"] else None)
                    if on_s is not None and on_s < dev["min_on_time"]:
                        # Respect min_on_time (relay/compressor protection);
                        # stop on a later tick.
                        dev["_pending_off"] = None
                        devices_on += 1
                        continue
                    self._turn_off(dev, now, excess, battery_soc,
                                   "runtime_target_reached")
                    dev["_pending_off"] = None
                    target_min = dev.get("estimated_runtime", 0)
                    self._notify(
                        self._t("runtime_target_reached",
                                name=dev['name'], minutes=target_min),
                        tag=f"aurum_runtime_{dev['name']}")
                    self._reset_muss_heute(dev)
                continue

            # ── 1d. Run condition not met → stop / block start ───
            # Optional prerequisite (e.g. boiler temp below limit).
            # Blocks ALL start paths (surplus, cheap grid, deadline)
            # and stops a running device once min_on_time is honored.
            # The restart margin only holds back starts: a device that is
            # already on inside the band runs on up to the limit, like a
            # thermostat, and is evaluated as usual below.
            # Non-interruptible devices are never stopped mid-run, but
            # they won't be restarted while the condition is unmet.
            # SD devices are handled inside the state machine (block
            # new starts, never interrupt a RUNNING program).
            if (not dev["startup_detection"]
                    and not self._condition_met(dev)
                    and (not was_on
                         or self._condition_limit_reached(dev))):
                if was_on:
                    if not dev["interruptible"]:
                        devices_on += 1
                        continue
                    on_s = ((now - dev["on_since"]).total_seconds()
                            if dev["on_since"] else None)
                    if on_s is not None and on_s < dev["min_on_time"]:
                        dev["_pending_off"] = None
                        devices_on += 1
                        continue
                    self._turn_off(dev, now, excess, battery_soc,
                                   "condition_not_met")
                    dev["_pending_off"] = None
                continue

            # ── 2. Startup detection devices ─────────────────────
            if dev["startup_detection"]:
                sd_turnon = (start_excess - newly_allocated
                             - self._reserved_w(reservations, dev))
                counted, sd_new = self._handle_startup_detection(
                    dev, sd_turnon, battery_soc, actual_power, now, excess,
                    power_known=power_known,
                    start_reserve_w=self._start_reserve_for(dev),
                    program_started=program_started)
                if sd_new > 0:
                    newly_allocated += sd_new
                    if dev["power_entity"]:
                        program_started = True
                if dev["_start_reserve_hold"] and claimed_prio is None:
                    claimed_prio = dev["priority"]
                if counted:
                    devices_on += 1
                elif (dev["sd_state"] == SD_STATE_WAITING
                        and dev["excess_since"] is not None
                        and self._sd_surplus_ok(dev, sd_turnon, battery_soc)):
                    # Waiting program debouncing toward its surplus start
                    # (runtime target and run condition clear the timer).
                    self._reserve(reservations, dev, now)
                continue

            # ── 3. Regular devices ───────────────────────────────
            soc_threshold = dev["soc_threshold"]

            if was_on:
                if self._power_watch(dev, now, actual_power, power_known,
                                     excess, battery_soc):
                    # Switched off for its one retry.
                    dev["_pending_off"] = None
                    continue
                devices_on += 1
                if self._surplus_blind and not dev["managed_on"]:
                    # Started by the user: with the meter down there is no
                    # evidence of a deficit, so leave it running.
                    dev["_pending_off"] = None
                    continue
                # RAW excess for turn-off (fast response to clouds)
                turnoff_excess = dec_excess_raw - newly_allocated

                should_off = self._should_turn_off(
                    dev, turnoff_excess, soc_off,
                    soc_threshold, now)
                dev["_pending_off"] = should_off
            else:
                # Seen off (also when switched off at the wall): a release
                # timer from the last run must not skip the next debounce.
                dev["_pv_gate_low_since"] = None
                # A non-interruptible device could not be switched off
                # again when a program that has just started begins to
                # heat, so the surplus that program still needs is not
                # free for it (_sd_start_reserve_w). An interruptible one
                # may use it: it is shed like any other device when the
                # heating comes, and respecting the reserve would leave
                # the surplus unused for up to 30 min whenever a program
                # never reaches its nominal power (a cold wash). Not when
                # a device of higher priority is held back by the reserve:
                # nobody preempts a regular device, so whoever takes the
                # reserved surplus keeps it after the release, and the
                # higher one would wait for the rest of the run.
                respects_reserve = (not dev["interruptible"]
                                    or (claimed_prio is not None
                                        and claimed_prio > dev["priority"]))
                if respects_reserve:
                    reserve_w = self._start_reserve_for(dev)
                    base, base_grid = start_excess, start_grid
                else:
                    reserve_w = 0.0
                    base, base_grid = free_excess, free_grid
                # Surplus that higher-priority devices reserve while they
                # debounce. Only surplus starts read it: cheap-grid,
                # PV-gate and deadline starts don't depend on the surplus.
                reserved = self._reserved_w(reservations, dev)
                # EMA excess for turn-on (stable, prevents flapping)
                turnon_excess = base - newly_allocated - reserve_w - reserved
                # Grid-only fallback for SOC-below-threshold case
                turnon_grid = (base_grid - newly_allocated - reserve_w
                               - reserved)

                # ── Deadline force-start: bypass budget cap + surplus ──
                # When muss_heute is ON and the deadline window is reached,
                # start the device on grid regardless of PV surplus.
                if self._deadline_urgent(dev, now):
                    self._turn_on(dev, now, excess, battery_soc,
                                  "deadline_forced")
                    dev["force_started"] = True
                    newly_allocated += dev["nominal_power"]
                    available_excess -= dev["nominal_power"]
                    devices_on += 1
                    self._notify(
                        self._t("deadline_start", name=dev['name']),
                        tag=f"aurum_deadline_{dev['name']}")
                    continue

                # ── Budget cap: don't allocate beyond today's budget ──
                # Exception: when SOC < threshold the device runs on
                # grid export anyway (no battery used), so budget doesn't
                # apply in that case.
                in_grid_only_mode = (
                    battery_soc >= 0 and battery_soc < soc_threshold)
                # PV gate runs on genuine solar by explicit user intent —
                # exempt it from the budget cap (which reserves solar for
                # battery charging), same as the grid-only case.
                pv_gate = self._pv_gate_ok(dev, battery_soc, soc_threshold)
                # A price-granted (cheap_grid) start runs on grid, not on
                # solar, so the PV budget has no say either. Without this
                # exemption the after-sunset budget (0 W, not None) capped
                # every cheap_grid device overnight unless its OWN SOC had
                # dropped below its OWN soc_threshold — so a cautious low
                # threshold silently disabled cheap-grid runs while a high
                # one enabled them. Found by @psecker in #25.
                price_grant = self._price_grant(
                    dev, battery_soc, soc_threshold)
                budget_cap = (
                    device_budget_w is not None
                    and not in_grid_only_mode
                    and not pv_gate
                    and not price_grant
                    and newly_allocated + dev["nominal_power"] > device_budget_w
                )
                if budget_cap:
                    if not dev.get("_budget_cap_logged"):
                        _LOGGER.debug(
                            "%s: budget cap reached "
                            "(allocated=%.0fW budget=%.0fW)",
                            dev["name"], newly_allocated, device_budget_w)
                        dev["_budget_cap_logged"] = True
                    dev["excess_since"] = None
                    continue

                dev["_budget_cap_logged"] = False
                should_on = self._should_turn_on(
                    dev, turnon_excess, turnon_grid, battery_soc,
                    soc_threshold, now, reserve_w=reserve_w)
                if dev["_start_reserve_hold"] and claimed_prio is None:
                    claimed_prio = dev["priority"]

                if should_on:
                    # _should_turn_on may have granted the start via
                    # cheap grid (it sets _scheduling_reason). Preserve
                    # that reason — otherwise _turn_on overwrites it with
                    # "surplus_available" and the cheap-grid hold in
                    # _should_turn_off no longer recognises the device,
                    # causing night-time on/off ping-pong.
                    reason = dev.get("_scheduling_reason") or \
                        SCHED_REASON_SURPLUS_AVAILABLE
                    self._turn_on(dev, now, excess, battery_soc, reason)
                    newly_allocated += dev["nominal_power"]
                    available_excess -= dev["nominal_power"]
                    devices_on += 1
                else:
                    # Clear excess timer if not enough surplus
                    needed = (dev["nominal_power"] + dev["hysteresis_on"]
                              + dev["residual_power"])
                    # The PV gate debounces on its own timer (excess_since)
                    # and is independent of the surplus: wiping it here
                    # meant the gate could never start a device whose
                    # surplus was short, its documented purpose.
                    if turnon_excess < needed and not pv_gate:
                        dev["excess_since"] = None
                    # Debouncing toward a surplus start: reserve. The PV
                    # gate debounces independently of the surplus, so a
                    # lower device's load cannot reset it: no reservation.
                    if not pv_gate and self._surplus_debounce_pending(
                            dev, turnon_excess, turnon_grid, battery_soc,
                            soc_threshold, now):
                        self._reserve(reservations, dev, now)

        # ── Priority-based shedding ──────────────────────────────
        candidates = []
        for dev in self.devices:
            reason = dev.get("_pending_off")
            if reason and dev.get("_cached_on"):
                candidates.append(dev)

        if candidates:
            # Sort by priority ascending (lowest shed first)
            candidates.sort(key=lambda d: d["priority"])

            deficit = -(dec_excess_raw - newly_allocated)

            # Stage 0: stops decided by the device's own rule act whatever
            # the meter shows. The PV-gate release (PV below its threshold,
            # or SOC below the device's threshold) used to wait for a visible
            # deficit, so a gated pool pump kept running while the battery
            # fed it and the meter showed no import (audit #5). Their power
            # counts as freed before any deficit victim is picked.
            forced = [(dev, self._get_device_power(dev))
                      for dev in candidates
                      if dev["_pending_off"] in _FORCED_STOP_REASONS]
            victims = [dev for dev in candidates
                       if dev["_pending_off"] not in _FORCED_STOP_REASONS]

            # The deficit is measured (excess_raw), so account freed power
            # by each victim's *actual* draw (falling back to nominal when
            # no power sensor is configured). This keeps the basis consistent
            # with the deficit and with _preempt_for_sd — using nominal here
            # would over-/under-shed for modulating loads (e.g. heat pumps).
            # Stage 1: greedy pick until deficit is covered.
            planned = []
            freed = sum(power_w for _dev, power_w in forced)
            for dev in victims:
                if freed >= deficit:
                    break
                power_w = self._get_device_power(dev)
                planned.append((dev, power_w))
                freed += power_w

            # Stage 2: drop redundant victims (smallest-power first) so
            # we don't over-shed when a larger victim alone covers the
            # deficit.
            if len(planned) > 1 and freed > deficit:
                planned.sort(key=lambda x: x[1])
                i = 0
                while i < len(planned):
                    p = planned[i][1]
                    if freed - p >= deficit:
                        planned.pop(i)
                        freed -= p
                    else:
                        i += 1
                # Re-sort by priority ascending for deterministic shed order.
                planned.sort(key=lambda x: x[0]["priority"])

            # Stage 3: actually turn off the selected devices (forced stops
            # always; Stage 2 only ever drops deficit victims).
            planned = sorted(forced + planned,
                             key=lambda x: x[0]["priority"])
            for dev, _power_w in planned:
                self._turn_off(dev, now, excess, battery_soc,
                               dev["_pending_off"])
                devices_on -= 1

        self._publish_device_states(shared, battery_soc)

    # ══════════════════════════════════════════════════════════════
    #  SHOULD TURN ON / OFF (HELIOS-compatible)
    # ══════════════════════════════════════════════════════════════

    def _condition_met(self, dev):
        """Optional run condition: entity below/above threshold.

        E.g. water heater only while sensor.boiler_temp is below 55.
        Returns True when no condition is configured. An unavailable
        sensor also returns True (fail-open): a broken temp sensor must
        not permanently strand the device — the regular surplus logic
        still applies either way.

        Restart margin (thermostat band): once the reading has reached the
        limit, the condition stays unmet until the reading is back past
        the limit by condition_margin. 'below 55' with margin 3 is unmet
        from 55 on and met again below 52 ('above' mirrored), so a reading
        that dips to 54.9 no longer restarts the device. Margin 0 releases
        the latch with the first met reading: the strict compare.

        The latch follows the readings only, not the switch, so every
        caller of a cycle (start paths, block 1d, the WAITING state, the
        published flag) gets the same answer, and it keeps tracking under
        Manual override. While the sensor is unavailable it is kept as is:
        nothing was observed, and a sensor that drops out for a moment
        must not reopen the band. It is persisted with the condition it
        belongs to, so a restart keeps the band and an edited sensor,
        operator or limit starts without a latch.

        The band holds back starts only. A device that is already on
        inside it keeps running up to the limit, like a thermostat: block
        1d stops it only once _condition_limit_reached.
        """
        reading = self._condition_reading(dev)
        if reading is None:
            return True
        current, limit, above = reading
        key = [dev["condition_entity"], "above" if above else "below", limit]
        if (current <= limit) if above else (current >= limit):
            dev["_cond_latch"] = key
            return False
        if dev.get("_cond_latch") == key:
            margin = max(0.0, float(dev.get("condition_margin") or 0))
            restart = limit + margin if above else limit - margin
            if (current <= restart) if above else (current >= restart):
                return False
        dev["_cond_latch"] = None
        return True

    def _condition_reading(self, dev):
        """(reading, limit, above) of the run condition, or None when no
        condition is configured or its sensor is unavailable."""
        entity = dev.get("condition_entity")
        value = dev.get("condition_value")
        if not entity or value is None:
            return None
        current = get_float(self.hass, entity, default=None)
        if current is None:
            return None
        return (current, float(value),
                dev.get("condition_op", "below") == "above")

    def _condition_limit_reached(self, dev):
        """True when the run-condition sensor reads at or past its limit
        (the strict compare, without the restart margin). False without
        a condition or while the sensor is unavailable.

        Only this stops a device that is on. Inside the band it keeps
        running up to the limit, whether it was switched on by hand, left
        on when Manual override ended, started while the sensor was
        unavailable, or found on after a restart restored an older latch.
        Stopping it there would only add the on/off cycle the band is
        meant to avoid.
        """
        reading = self._condition_reading(dev)
        if reading is None:
            return False
        current, limit, above = reading
        return current <= limit if above else current >= limit

    def _runtime_target_reached(self, dev):
        """True when stop_after_runtime is set and today's runtime
        has reached the estimated_runtime target."""
        if not dev.get("stop_after_runtime"):
            return False
        target_min = dev.get("estimated_runtime", 0)
        if not target_min or target_min <= 0:
            return False
        return dev["runtime_today_s"] >= target_min * 60

    def _track_muss_heute(self, dev):
        """Read muss_heute and snapshot the runtime on its OFF→ON edge.

        Runtime accrued before the switch was turned on (an earlier load,
        or the previous day_start_hour cycle) does not count towards the
        job. The first observation after a start (prev None) is not an
        edge: the persisted base is kept.
        """
        mh_on = self._is_muss_heute(dev)
        if mh_on and dev.get("_mh_prev") is False:
            dev["_mh_runtime_base"] = dev["runtime_today_s"]
        dev["_mh_prev"] = mh_on
        return mh_on

    def _track_deadline_anchor(self, dev, now):
        """Remember when muss_heute was armed (None while it is off).

        The first observation after a restart without a saved value
        counts as the arm time.
        """
        if self._is_muss_heute(dev):
            if not dev.get("_mh_since"):
                dev["_mh_since"] = now
        else:
            dev["_mh_since"] = None

    def _deadline_due(self, dev, now, hour, minute):
        """The deadline the current muss_heute job is due by.

        The first HH:MM after the moment muss_heute was armed. Before
        1.17.1 it was always today's HH:MM, so a dishwasher armed at
        21:00 with "ready by 07:00" counted as late and started on grid
        at once.
        """
        anchor = dev.get("_mh_since") or now
        due = anchor.replace(hour=hour, minute=minute, second=0,
                             microsecond=0)
        if due <= anchor:
            due += timedelta(days=1)
        return due

    def _muss_heute_job_runtime_s(self, dev):
        """Runtime counted towards the current muss_heute job."""
        return max(0, dev["runtime_today_s"] - dev.get("_mh_runtime_base", 0))

    def _muss_heute_job_done(self, dev):
        """True when the job has reached estimated_runtime. False without
        a runtime target (nothing to measure)."""
        target_min = dev.get("estimated_runtime", 0) or 0
        if target_min <= 0:
            return False
        return self._muss_heute_job_runtime_s(dev) >= target_min * 60

    def _price_grant(self, dev, battery_soc, soc_threshold):
        """True when a cheap-grid start is currently granted for this device.

        Single definition of the price-based start condition, shared by
        _should_turn_on (the grant itself) and the budget cap in update()
        (which must not block it: a price-granted start runs on grid, not
        on solar, so the PV budget – which reserves solar for battery
        charging – has no say). cheap_grid_soc additionally requires SOC
        at/above the device soc_threshold; unknown SOC (<0) is treated as
        OK, matching the existing grant semantics.
        """
        if dev.get("price_mode") not in (
                PRICE_MODE_CHEAP_GRID, PRICE_MODE_CHEAP_GRID_SOC):
            return False
        if not self.pricing or self.pricing.should_run_on_grid(dev) is not True:
            return False
        return (
            dev.get("price_mode") != PRICE_MODE_CHEAP_GRID_SOC
            or battery_soc < 0
            or battery_soc >= soc_threshold
        )

    def _reserve_exempt(self, dev, battery_soc):
        """True when the battery-reserve shutoff leaves this device alone.

        Opt-in per device (*Ignore battery reserve*), regular devices only
        (a startup-detection program never starts on price by itself), and
        only while the price grant holds: when the cheap period ends, the
        device is stopped by the reserve like any other.
        """
        return bool(
            dev.get("ignore_low_soc")
            and not dev["startup_detection"]
            and self._price_grant(dev, battery_soc, dev["soc_threshold"]))

    def _cheap_grid_at_reserve(self, dev, now, excess, battery_soc):
        """Cheap-grid control of an exempt device at the battery reserve.

        Starts it like a price grant does (no surplus, budget or SOC
        involved), keeps it on, and stops it once its runtime target is
        reached or its run condition fails. Disable still wins.
        """
        dev["_pending_off"] = None
        dev["_pv_gate_low_since"] = None
        switch = self._switch_state(dev)
        if switch is None:
            dev["_cached_on"] = False
            dev["_switch_recheck"] = True
            if dev.get("_runtime_tick") or dev.get("on_since"):
                dev["_runtime_tick"] = now
            return
        was_on = switch == "on"
        dev["_cached_on"] = was_on
        if self._is_disabled(dev):
            if was_on:
                self._turn_off(dev, now, excess, battery_soc,
                               "device_disabled")
            return
        if was_on:
            if dev["on_since"] is None:
                dev["on_since"] = now
            actual_power, _ = self._read_device_power(dev)
            self._accumulate_runtime(dev, now, actual_power)
            if (self._runtime_target_reached(dev)
                    or not self._condition_met(dev)):
                self._turn_off(dev, now, excess, battery_soc,
                               "battery_charging")
            return
        if not self._start_blocked(dev, now):
            self._turn_on(dev, now, excess, battery_soc,
                          SCHED_REASON_CHEAP_GRID)

    def _pv_gate_ok(self, dev, battery_soc, soc_threshold):
        """True when the raw-PV gate is satisfied for this device.

        Enabled per device via pv_power_threshold > 0. Grants a run when
        actual PV generation is at/above the threshold AND the battery is
        at/above the device soc_threshold. Independent of computed surplus
        and the daily budget, so a device can run on a sunny day even when
        house load eats the surplus and AURUM would otherwise reserve solar
        for battery charging. SOC unknown (<0) fails safe → gate closed.
        """
        threshold = dev.get("pv_power_threshold") or 0
        if threshold <= 0:
            return False
        if battery_soc < 0 or battery_soc < soc_threshold:
            return False
        return self._pv_power_now >= threshold

    def _start_blocked(self, dev, now):
        """True while something other than the surplus keeps a regular
        device from starting: daily runtime target reached, run condition
        not met (e.g. boiler already hot), or min_off_time not over yet
        (don't turn back on too quickly)."""
        if self._runtime_target_reached(dev):
            return True
        if not self._condition_met(dev):
            return True
        return bool(dev["last_off"]
                    and (now - dev["last_off"]).total_seconds()
                    < dev["min_off_time"])

    def _surplus_covers(self, dev, available_excess, available_grid_excess,
                        battery_soc, soc_threshold):
        """True when the surplus covers a surplus start of a regular device
        (nominal + hysteresis_on + residual_power).

        Below the device's SOC threshold (HELIOS-compatible) only genuine
        grid export counts (PV surplus going to grid), not battery
        discharge.
        """
        if battery_soc >= 0 and battery_soc < soc_threshold:
            eff_excess = available_grid_excess
        else:
            eff_excess = available_excess
        return eff_excess >= self._start_need_w(dev)

    @staticmethod
    def _start_need_w(dev):
        """Surplus a surplus start needs: nominal + hysteresis_on, plus
        residual_power for a regular device (a waiting startup-detection
        program's test does not add it). Also what such a device reserves
        while it debounces: reserving only its nominal power let a lower
        device with a smaller margin start first and still leave too
        little for it."""
        need = dev["nominal_power"] + dev["hysteresis_on"]
        if not dev["startup_detection"]:
            need += dev["residual_power"]
        return need

    def _surplus_debounce_pending(self, dev, available_excess,
                                  available_grid_excess, battery_soc,
                                  soc_threshold, now):
        """True while an off regular device waits only for its surplus
        debounce: its timer runs, the surplus covers its start this cycle
        and nothing else blocks the start. Such a device reserves its
        start need for itself (see update())."""
        return (dev["excess_since"] is not None
                and not self._start_blocked(dev, now)
                and self._surplus_covers(
                    dev, available_excess, available_grid_excess,
                    battery_soc, soc_threshold))

    def _reserve(self, reservations, dev, now):
        """Reserve dev's start need for the lower-priority devices of this
        cycle, unless _RESERVE_MAX_FAILED_STARTS of its starts within
        _FAILED_START_WINDOW did not take."""
        cutoff = now - _FAILED_START_WINDOW
        dev["_failed_starts"] = [
            t for t in dev["_failed_starts"] if t > cutoff]
        if len(dev["_failed_starts"]) >= _RESERVE_MAX_FAILED_STARTS:
            return
        # A debounce that clouds reset again and again never completes:
        # its claim lapses after _RESERVE_MAX_CLAIM of reserving (or three
        # debounces, if longer) and comes back after a start, or an hour
        # after the lapse, so it can't strand surplus all day. Short
        # resets count toward it; a claim that stopped for longer than a
        # debounce starts over, so an early stray claim doesn't use it up.
        debounce = timedelta(
            seconds=dev["debounce_on"] * self._get_switch_penalty(dev, now))
        lapsed = dev.get("_reserve_lapsed_at")
        if lapsed is not None:
            if now - lapsed < _FAILED_START_WINDOW:
                return
            dev["_reserve_lapsed_at"] = None
            dev["_reserve_since"] = None
        since, last = dev.get("_reserve_since"), dev.get("_reserve_last")
        if since is None or last is None or now - last > max(
                debounce, timedelta(minutes=2)):
            dev["_reserve_since"] = since = now
        dev["_reserve_last"] = now
        if now - since > max(_RESERVE_MAX_CLAIM, 3 * debounce):
            dev["_reserve_lapsed_at"] = now
            return
        reservations.append((dev["priority"], self._start_need_w(dev)))

    @staticmethod
    def _reserved_w(reservations, dev):
        """Watts that devices of strictly higher priority have reserved
        this cycle. Equal priorities do not reserve against each other."""
        return sum(watts for prio, watts in reservations
                   if prio > dev["priority"])

    def _should_turn_on(self, dev, available_excess, available_grid_excess,
                        battery_soc, soc_threshold, now, reserve_w=0.0):
        """Check if device should be turned on. Returns True/False.

        reserve_w: start reserves of other programs, already taken off
        both excess values; only used to tell the Advisor that they are
        what holds the device back.
        """
        # Runtime target reached, run condition not met, or min_off_time
        if self._start_blocked(dev, now):
            return False

        # ── Price-aware: cheap grid power allows immediate turn-on ──
        # No debounce needed: electricity prices change on 15-min/hourly
        # intervals, not per-second like PV surplus. React immediately.
        # cheap_grid_soc additionally requires SOC >= soc_threshold before
        # a price-based start is granted; below threshold it falls through
        # to the PV-gate/surplus checks below (same as solar_only).
        if self._price_grant(dev, battery_soc, soc_threshold):
            dev["_scheduling_reason"] = SCHED_REASON_CHEAP_GRID
            return True

        # ── PV-power gate: raw solar above threshold + healthy SOC ──
        # Runs on actual PV generation regardless of computed surplus, so a
        # sunny day starts the device even when house load hides the surplus.
        # Still debounced (like the surplus path) to ride out passing clouds.
        if self._pv_gate_ok(dev, battery_soc, soc_threshold):
            penalty = self._get_switch_penalty(dev, now)
            if dev["excess_since"] is None:
                dev["excess_since"] = now
                return False
            elapsed = (now - dev["excess_since"]).total_seconds()
            if elapsed < dev["debounce_on"] * penalty:
                return False
            dev["_scheduling_reason"] = SCHED_REASON_SOLAR_PV
            return True

        # Enough excess? (nominal + hysteresis_on + residual_power)
        if not self._surplus_covers(dev, available_excess,
                                    available_grid_excess, battery_soc,
                                    soc_threshold):
            dev["_start_reserve_hold"] = (
                reserve_w > 0 and self._surplus_covers(
                    dev, available_excess + reserve_w,
                    available_grid_excess + reserve_w, battery_soc,
                    soc_threshold))
            return False

        # Debounce: excess must persist for debounce_on * penalty seconds
        penalty = self._get_switch_penalty(dev, now)
        if dev["excess_since"] is None:
            dev["excess_since"] = now
            return False

        elapsed = (now - dev["excess_since"]).total_seconds()
        if elapsed < dev["debounce_on"] * penalty:
            return False

        return True

    def _should_turn_off(self, dev, available_excess, battery_soc,
                         soc_threshold, now):
        """Check if device should be turned off. Returns reason or None."""
        # Non-interruptible devices never turn off via surplus logic
        if not dev["interruptible"]:
            return None

        # Force-started devices: never turn off via surplus logic
        if dev["force_started"]:
            return None

        # Min on-time protection
        if dev["on_since"]:
            on_duration = (now - dev["on_since"]).total_seconds()
            if on_duration < dev["min_on_time"]:
                return None

        # ── Price-aware: turn off when price is no longer cheap ──
        # If device was started because of cheap grid power and the price
        # has since risen above the threshold, turn off immediately.
        # This prevents running on expensive grid power after a price jump.
        # Only act when the price is *known* to be expensive (False); when
        # the sensor is unavailable (None) we hold state to avoid oscillation.
        if (dev.get("_scheduling_reason") == SCHED_REASON_CHEAP_GRID
                and self.pricing
                and self.pricing.should_run_on_grid(dev) is False):
            return "price_no_longer_cheap"

        # ── PV-power gate release: solar dropped or SOC fell ──
        # Mirror of the pv_power_threshold turn-on. Hold while PV stays
        # within hysteresis_off of the on-threshold and SOC is healthy;
        # otherwise stop once the shortfall persists for debounce_off.
        # Takes precedence over the generic SOC/excess-deficit blocks below
        # so a gated device stops on falling sun even while surplus remains.
        if dev.get("_scheduling_reason") == SCHED_REASON_SOLAR_PV:
            threshold = dev.get("pv_power_threshold") or 0
            off_level = max(0, threshold - dev["hysteresis_off"])
            soc_ok = battery_soc < 0 or battery_soc >= soc_threshold
            if self._pv_power_now >= off_level and soc_ok:
                dev["_pv_gate_low_since"] = None
                return None
            if dev["_pv_gate_low_since"] is None:
                dev["_pv_gate_low_since"] = now
                return None
            elapsed = (now - dev["_pv_gate_low_since"]).total_seconds()
            if elapsed < dev["debounce_off"]:
                return None
            dev["_pv_gate_low_since"] = None
            # Executed whatever the meter shows (_FORCED_STOP_REASONS). With
            # a large real surplus the surplus path may start the device
            # again after min_off_time; a "carried by surplus" shortcut was
            # tried and kept battery-fed devices running (audit #5).
            return "pv_below_threshold"

        # SOC below threshold: turn off if deficit persists
        # Uses per-device debounce_off as tolerance (same semantics).
        if battery_soc >= 0 and battery_soc < soc_threshold:
            if available_excess < -dev["hysteresis_off"]:
                if dev["_soc_grid_deficit_since"] is None:
                    dev["_soc_grid_deficit_since"] = now
                    return None
                elapsed = (
                    now - dev["_soc_grid_deficit_since"]).total_seconds()
                if elapsed < dev["debounce_off"]:
                    return None
                dev["_soc_grid_deficit_since"] = None
                return "soc_grid_deficit"
            dev["_soc_grid_deficit_since"] = None

        # ── Price-aware: keep running on cheap grid even without surplus ──
        # If the device is running on cheap grid power, don't turn it off
        # just because there's an excess deficit. We intentionally use grid.
        # `should_run_on_grid` is True when cheap and None when the price
        # sensor is unavailable – in both cases we hold (only a known-
        # expensive price, handled above, drops the cheap_grid grant).
        # cheap_grid_soc: only hold while SOC is at/above soc_threshold —
        # once it drops below, the price grant no longer applies and the
        # device falls through to the generic excess-deficit check below,
        # same as a solar_only device would.
        if (dev.get("_scheduling_reason") == SCHED_REASON_CHEAP_GRID
                and self.pricing
                and self.pricing.should_run_on_grid(dev) is not False):
            price_soc_ok = (
                dev.get("price_mode") != PRICE_MODE_CHEAP_GRID_SOC
                or battery_soc < 0
                or battery_soc >= soc_threshold
            )
            if price_soc_ok:
                dev["_excess_deficit_since"] = None
                return None

        # Excess deficit: turn off if deficit persists for debounce_off seconds.
        # Switch penalty multiplies the threshold to protect relays.
        if available_excess < -dev["hysteresis_off"]:
            penalty = self._get_switch_penalty(dev, now)
            if dev["_excess_deficit_since"] is None:
                dev["_excess_deficit_since"] = now
                return None

            elapsed = (
                now - dev["_excess_deficit_since"]).total_seconds()
            if elapsed < dev["debounce_off"] * penalty:
                return None

            dev["_excess_deficit_since"] = None
            return "excess_deficit"

        # No deficit: clear timer
        dev["_excess_deficit_since"] = None
        return None

    def _get_switch_penalty(self, dev, now):
        """Return debounce multiplier based on recent switch frequency.

        Protects relays and prevents oscillation.
        2+ switches/hour -> 1.5x, 4+ -> 2.0x, 6+ -> 3.0x debounce.
        """
        cutoff = now - timedelta(hours=1)
        dev["_switch_times"] = [
            t for t in dev["_switch_times"] if t > cutoff]
        count = len(dev["_switch_times"])
        if count > 6:
            return 3.0
        if count > 4:
            return 2.0
        if count > 2:
            return 1.5
        return 1.0

    # ══════════════════════════════════════════════════════════════
    #  STARTUP DETECTION STATE MACHINE (HELIOS-compatible)
    #  States: STANDBY → DETECTED → WAITING → RUNNING → STANDBY
    # ══════════════════════════════════════════════════════════════

    def _handle_startup_detection(self, dev, turnon_excess,
                                  battery_soc, actual_power, now, excess,
                                  power_known=True, start_reserve_w=0.0,
                                  program_started=False):
        """Handle startup detection state machine.

        power_known is False while the configured power sensor is
        unavailable: actual_power is then the nominal fallback, which must
        not be read as a program start (STANDBY) or as a program still
        drawing power (RUNNING). _sd_observe_override also passes False
        for a RUNNING program whose plug the user switched off while it
        drew power: 0 W there is an interruption, not standby.

        start_reserve_w: the start reserves of other programs, which are
        not free for a surplus start in WAITING (_sd_start_reserve_w).
        program_started: another program with a power sensor has started
        this cycle; its reserve holds this one from the next cycle on, so
        it preempts nobody now either.

        Returns (counted_as_on, newly_started_power).
        """
        sd_state = dev["sd_state"]
        soc_threshold = dev["soc_threshold"]

        if not sd_state:
            dev["sd_state"] = SD_STATE_STANDBY
            sd_state = SD_STATE_STANDBY

        # ── STANDBY: Shelly ON, device in standby, monitor power ─
        if sd_state == SD_STATE_STANDBY:
            # Ensure Shelly is ON for detection
            if not self._is_device_on(dev):
                self.hass.turn_on(dev["switch_entity"])
                dev["managed_on"] = True
                dev["on_since"] = now
                # The plug was off, so any program still running after a
                # max_runtime finish has been cut already: nothing to hold.
                dev["sd_rearm_pending"] = False
                dev["_sd_rearm_below_since"] = None
            elif dev["on_since"] is None:
                # Already ON (e.g. restored after HA restart) — anchor
                # on_since so min_on_time protection works.
                dev["on_since"] = now

            if not power_known:
                # No reading: detect nothing; detection and re-arm quiet
                # time must be observed again afterwards.
                dev["_sd_rearm_below_since"] = None
                dev["sd_power_above_since"] = None
                return False, 0

            if self._sd_rearm_held(dev, actual_power, now):
                return False, 0

            elapsed = self._sd_start_seen(dev, actual_power, now)
            if elapsed is None:
                return False, 0
            # Program start detected! A finish still held back is sent
            # first: this program's pushes would come before it otherwise.
            self._sd_check_finished_push(
                dev, now, actual_power, power_known, new_run=True)
            self.hass.log(
                f"AURUM SD [{dev['name']}]: Program detected "
                f"({actual_power:.0f}W for {elapsed:.0f}s)")
            dev["sd_state"] = SD_STATE_DETECTED
            dev["sd_detected_at"] = now
            sd_state = SD_STATE_DETECTED  # fall through
            self._notify(
                self._t("sd_detected", name=dev['name']),
                tag=f"aurum_sd_{dev['name']}")

        # ── DETECTED: Turn OFF immediately → WAITING (transient) ─
        if sd_state == SD_STATE_DETECTED:
            # Standby-monitoring time must NOT count as program runtime.
            # During STANDBY the Shelly is on (device drawing standby power)
            # but _runtime_tick is deliberately never advanced; without this
            # anchor the pause _turn_off would accumulate the whole standby
            # span (via the on_since fallback in _accumulate_runtime) into
            # runtime_today_s and could trip _runtime_target_reached before
            # the program ever runs on PV. SD runtime only accrues in RUNNING.
            dev["_runtime_tick"] = now
            self._turn_off(dev, now, excess, battery_soc,
                           "sd_pause_program")
            dev["sd_state"] = SD_STATE_WAITING
            dev["sd_waiting_since"] = now
            dev["excess_since"] = None
            self.hass.log(
                f"AURUM SD [{dev['name']}]: Paused, "
                f"waiting for PV excess")
            return False, 0

        # ── WAITING: Device OFF, wait for PV excess + SOC ────────
        if sd_state == SD_STATE_WAITING:
            nominal = dev["nominal_power"]

            # Enforce switch-off every cycle while waiting.
            # Shelly may have restored its ON state after an HA restart
            # ("restore last state" behaviour). Without this guard the
            # machine keeps running even though AURUM is waiting for surplus.
            if self._is_device_on(dev):
                self._turn_off(dev, now, excess, battery_soc,
                               "sd_waiting_enforce_off")
            # A start half-seen under Manual override must be seen again.
            dev["sd_power_above_since"] = None

            # Runtime target reached: stay paused for the rest of the
            # day — blocks both deadline force-start and excess start.
            if self._runtime_target_reached(dev):
                dev["excess_since"] = None
                return False, 0

            # Run condition not met (e.g. boiler already hot): block
            # both deadline force-start and excess start. A RUNNING
            # program is never interrupted by the condition.
            if not self._condition_met(dev):
                dev["excess_since"] = None
                return False, 0

            # Deadline check: force start if past latest_start
            if self._deadline_urgent(dev, now):
                self.hass.log(
                    f"AURUM SD [{dev['name']}]: Deadline start "
                    f"(grid power)")
                self._turn_on(dev, now, excess, battery_soc,
                              "deadline_forced")
                dev["sd_state"] = SD_STATE_RUNNING
                dev["sd_running_since"] = now
                dev["sd_run_runtime_s"] = 0
                dev["sd_lockout_until"] = now + timedelta(
                    seconds=dev["sd_max_runtime"])
                dev["excess_since"] = None
                dev["force_started"] = True
                self._notify(
                    self._t("deadline_start", name=dev['name']),
                    tag=f"aurum_sd_{dev['name']}")
                return True, nominal

            # PV excess check. What other programs that have just started
            # still need for their heating is not free (the deadline start
            # above runs on grid anyway and ignores it).
            needed = nominal + dev["hysteresis_on"]
            soc_ok = battery_soc < 0 or battery_soc >= soc_threshold
            free_excess = turnon_excess - start_reserve_w
            if self._sd_surplus_ok(dev, free_excess, battery_soc):
                # Debounce: conditions must persist
                if dev["excess_since"] is None:
                    dev["excess_since"] = now
                    return False, 0
                elapsed = (
                    now - dev["excess_since"]).total_seconds()
                if elapsed < dev["debounce_on"]:
                    return False, 0

                # Excess sufficient + debounce passed → start
                self._turn_on(dev, now, excess, battery_soc,
                              "excess_sufficient")
                dev["sd_state"] = SD_STATE_RUNNING
                dev["sd_running_since"] = now
                dev["sd_run_runtime_s"] = 0
                dev["sd_lockout_until"] = now + timedelta(
                    seconds=dev["sd_max_runtime"])
                dev["excess_since"] = None
                dev["force_started"] = False
                dev["_scheduling_reason"] = SCHED_REASON_EXCESS_SUFFICIENT
                reserved = (f" - {start_reserve_w:.0f}W reserved"
                            if start_reserve_w > 0 else "")
                self.hass.log(
                    f"AURUM SD [{dev['name']}]: Started "
                    f"(excess={turnon_excess:.0f}W{reserved} >= "
                    f"{needed:.0f}W needed)")
                self._notify(
                    self._t("sd_running", name=dev['name']),
                    tag=f"aurum_sd_{dev['name']}")
                return True, nominal
            else:
                if start_reserve_w > 0 or program_started:
                    # Another program's heating is still to come: power
                    # freed by switching devices off now would go to it,
                    # not to this one. No preemption until its reserve is
                    # released (so nothing is switched off for a start the
                    # reserve then blocks); after that it uses the
                    # measured power. A program started this cycle holds
                    # its reserve from the next cycle on.
                    dev["_start_reserve_hold"] = (
                        soc_ok and turnon_excess >= needed)
                    dev["excess_since"] = None
                    return False, 0
                # Try preemption before giving up
                freed = self._preempt_for_sd(
                    dev, needed, turnon_excess, battery_soc,
                    soc_threshold, now, excess)
                if freed > 0:
                    return False, 0
                dev["excess_since"] = None
                return False, 0

        # ── RUNNING: Program active (lockout) ────────────────────
        if sd_state == SD_STATE_RUNNING:
            running_since = dev["sd_running_since"]
            runtime_s = (
                (now - running_since).total_seconds()
                if running_since else 0)

            # A) Safety max: force finish
            max_expired = (
                now >= dev["sd_lockout_until"]
                if dev["sd_lockout_until"] else False)

            # B) Smart finish: power < finish_power for finish_time.
            # Without a reading the quiet timer restarts: finish_time must
            # be observed, not assumed. Only max_runtime can end the
            # program meanwhile.
            if not power_known:
                dev["sd_power_below_since"] = None
            smart_finish = False
            if power_known and runtime_s >= dev["sd_min_runtime"]:
                if actual_power < dev["sd_finish_power"]:
                    if dev["sd_power_below_since"] is None:
                        dev["sd_power_below_since"] = now
                    below_s = (
                        now - dev["sd_power_below_since"]
                    ).total_seconds()
                    if below_s >= dev["sd_finish_time"]:
                        smart_finish = True
                else:
                    dev["sd_power_below_since"] = None

            if smart_finish or max_expired:
                reason = "smart_finish" if smart_finish else "max_runtime"
                # Report the runtime counted for this program, not the time
                # since its start: the off time of an interruption under
                # Manual override is not program runtime.
                self._accumulate_runtime(dev, now)
                run_s = dev.get("sd_run_runtime_s")
                runtime_min = int(
                    (runtime_s if run_s is None else run_s) / 60)
                self.hass.log(
                    f"AURUM SD [{dev['name']}]: Program complete "
                    f"({reason}, {actual_power:.0f}W, "
                    f"{runtime_min}min)")
                quiet_since = dev.get("sd_power_below_since")
                self._learn_program(dev, reason)
                self._sd_reset(dev)
                # Only a max_runtime finish can leave the program running.
                # A smart finish has already seen sd_finish_time at standby,
                # so the next program must be detected at once (back-to-back
                # loads). Without a power sensor the reading is the nominal
                # fallback and could never drop, so never hold there. The
                # hold does not trust the single reading at the finish tick
                # (it may land in a drum pause): quiet time already observed
                # while running seeds it, so a program that really ended is
                # released no later than a smart finish would have been.
                dev["sd_rearm_pending"] = bool(
                    max_expired and not smart_finish
                    and dev.get("power_entity"))
                dev["_sd_rearm_below_since"] = (
                    quiet_since
                    if (dev["sd_rearm_pending"]
                        and actual_power <= dev["sd_power_threshold"])
                    else None)
                dev["on_since"] = None
                dev["_runtime_tick"] = None
                run_total_s = runtime_s if run_s is None else run_s
                if dev["sd_off_power"] > 0 and dev.get("power_entity"):
                    # Some machines dry on at a few watts: report the
                    # finish when the machine is really off.
                    dev["sd_notify_since"] = now
                    dev["sd_notify_runtime_s"] = run_total_s
                    dev["sd_notify_reason"] = reason
                    dev["_sd_off_below_since"] = None
                else:
                    self._sd_send_finished(dev, run_total_s, reason)
                self._reset_muss_heute(dev)
                return False, 0

            # Still running
            return True, 0

        return False, 0

    @staticmethod
    def _sd_surplus_ok(dev, turnon_excess, battery_soc):
        """True when surplus (nominal + hysteresis_on) and SOC allow a
        waiting program to start. Unknown SOC (<0) counts as OK."""
        soc_ok = battery_soc < 0 or battery_soc >= dev["soc_threshold"]
        return soc_ok and (
            turnon_excess >= DeviceManager._start_need_w(dev))

    def _sd_observe_override(self, dev, was_on, actual_power, now, excess,
                             battery_soc, power_known=True):
        """Startup detection while the Manual override is on: AURUM sends
        no switch command, but keeps watching the power.

        A frozen state machine cut the user's program on release: WAITING
        enforced the plug off, STANDBY read the running program as a new
        start and paused it, and a program that had ended meanwhile kept
        the plug off until the next surplus. So a program drawing more than
        sd_power_threshold for sd_detection_time is adopted as RUNNING (no
        pause, no push), and its finish is detected as usual. After the
        release an adopted program runs untouched until it finishes.
        """
        state = dev["sd_state"] or SD_STATE_STANDBY
        dev["sd_state"] = state
        if state == SD_STATE_RUNNING:
            # Quiet time is being observed: the last reading was below the
            # finish threshold (any reading above it clears the timer).
            quiet = dev["sd_power_below_since"] is not None
            if not was_on:
                # The plug is off: the off time is never runtime. Switched
                # off while the program drew power (e.g. to add laundry),
                # the run is interrupted, not finished: the off time is no
                # quiet time either, so only max_runtime can end the run
                # meanwhile, and switching the plug back on continues it.
                # Switched off while already quiet (the program has ended,
                # e.g. unplugged after unloading), the quiet time keeps
                # counting toward sd_finish_time, so the end is detected as
                # usual. A pause at the appliance and then a plug-off reads
                # the same way.
                dev["_runtime_tick"] = now
            # Finish detection only: the RUNNING branch never switches.
            self._handle_startup_detection(
                dev, 0, battery_soc, actual_power, now, excess,
                power_known=power_known and (was_on or quiet))
            return
        if not was_on or not power_known or not dev.get("power_entity"):
            # Nothing to observe. Without a power sensor the reading is the
            # nominal fallback: a plug that is on would be adopted as a
            # program, run after phantom run. With the plug off, a program
            # still running after a max_runtime finish has been cut: the
            # hold ends.
            if not was_on:
                dev["sd_rearm_pending"] = False
            self._restart_sd_timers(dev)
            return
        if (state == SD_STATE_STANDBY
                and self._sd_rearm_held(dev, actual_power, now)):
            return
        if self._sd_start_seen(dev, actual_power, now) is None:
            return
        # STANDBY: started at the appliance. WAITING: the user switched the
        # plug on and the paused program resumed. Either way it is running.
        self.hass.log(
            f"AURUM SD [{dev['name']}]: Program running under manual "
            f"override ({actual_power:.0f}W), tracked as running")
        dev["sd_state"] = SD_STATE_RUNNING
        dev["sd_detected_at"] = None
        dev["sd_waiting_since"] = None
        dev["sd_running_since"] = now
        dev["sd_run_runtime_s"] = 0
        dev["sd_lockout_until"] = now + timedelta(
            seconds=dev["sd_max_runtime"])
        dev["sd_power_above_since"] = None
        dev["sd_power_below_since"] = None
        dev["excess_since"] = None
        # Started by the user, not by AURUM: no deadline immunity, and no
        # stale surplus reason (the Advisor shows plain "running").
        dev["force_started"] = False
        dev["_scheduling_reason"] = None
        # Standby time before the start is not program runtime.
        dev["_runtime_tick"] = now

    def _sd_rearm_held(self, dev, actual_power, now):
        """True while a max_runtime finish blocks the next detection.

        Finished by max_runtime while still drawing power (eco programmes
        run 3.5-4 h, the default max is 3 h): wait until the power has
        stayed at standby for sd_finish_time, the same criterion as a smart
        finish, before detecting the next program. Otherwise the
        still-running program is re-detected and paused mid-cycle.
        """
        if dev.get("sd_rearm_pending") and not dev.get("power_entity"):
            # Power sensor removed while a hold was pending (restored
            # from persistence): the nominal fallback can never drop.
            dev["sd_rearm_pending"] = False
            dev["_sd_rearm_below_since"] = None
        if not dev.get("sd_rearm_pending"):
            return False
        dev["sd_power_above_since"] = None
        if actual_power > dev["sd_power_threshold"]:
            dev["_sd_rearm_below_since"] = None
            return True
        if dev.get("_sd_rearm_below_since") is None:
            dev["_sd_rearm_below_since"] = now
            return True
        below_s = (now - dev["_sd_rearm_below_since"]).total_seconds()
        if below_s < dev["sd_finish_time"]:
            return True
        dev["sd_rearm_pending"] = False
        dev["_sd_rearm_below_since"] = None
        return False

    def _sd_start_seen(self, dev, actual_power, now):
        """Seconds above sd_power_threshold once that has lasted
        sd_detection_time (a program start), else None."""
        if actual_power <= dev["sd_power_threshold"]:
            dev["sd_power_above_since"] = None
            return None
        if dev["sd_power_above_since"] is None:
            dev["sd_power_above_since"] = now
        elapsed = (now - dev["sd_power_above_since"]).total_seconds()
        if elapsed < dev["sd_detection_time"]:
            return None
        return elapsed

    def _restart_sd_timers(self, dev):
        """The SD state machine did not observe this cycle: quiet, standby
        and re-arm time must be seen again, not assumed."""
        dev["_sd_rearm_below_since"] = None
        dev["sd_power_below_since"] = None
        dev["sd_power_above_since"] = None

    def _sd_reset(self, dev):
        """Reset all SD state fields to standby."""
        dev["sd_state"] = SD_STATE_STANDBY
        dev["sd_detected_at"] = None
        dev["sd_waiting_since"] = None
        dev["sd_lockout_until"] = None
        dev["sd_power_above_since"] = None
        dev["sd_power_below_since"] = None
        dev["sd_running_since"] = None
        dev["sd_run_runtime_s"] = None
        dev["force_started"] = False

    def _learn_max_gap_s(self):
        """Readings further apart than this leave time unobserved. The
        devices are read every second update cycle; one may be missed."""
        return max(program_learning.MIN_MAX_GAP_S,
                   4 * (self.config.get("update_interval") or 0))

    def _observe_programs(self, now):
        """Record this cycle's power of every running program."""
        for dev in self.devices:
            if not program_learning.applies(dev):
                continue
            if dev["sd_state"] != SD_STATE_RUNNING:
                dev["sd_learn_run"] = None
                continue
            switch = self._switch_state(dev)
            on = None if switch is None else switch == "on"
            watts, known = self._read_device_power(dev)
            program_learning.observe(
                dev, now, on, watts if known else None,
                self._learn_max_gap_s())

    def _learn_program(self, dev, reason):
        """A program has finished: learn its duration, energy and shape."""
        if not program_learning.applies(dev):
            return
        run = program_learning.finish(dev, reason)
        if run is None:
            self.hass.log(
                f"AURUM SD [{dev['name']}]: program not learned "
                f"({dev['sd_learn_skip']})")
            return
        self.hass.log(
            f"AURUM SD [{dev['name']}]: program learned "
            f"({run['min']:.0f} min, {run['wh']} Wh, "
            f"{len(dev['sd_learned_runs'])} runs)")

    def _update_sd_start_reserves(self, now):
        """Refresh each program's start reserve for this cycle, clear last
        cycle's 'held back by a reserve' flags, and set _reserve_settling
        while a reserve is held or was released less than
        _SD_RESERVE_SETTLE_S ago (the smoothed surplus lags behind)."""
        settling = released_recently = False
        for dev in self.devices:
            dev["_start_reserve_hold"] = False
            held = dev["_sd_start_reserve_w"]
            reserve = self._sd_start_reserve_w(dev, now)
            dev["_sd_start_reserve_w"] = reserve
            if held > 0 and reserve <= 0:
                dev["_sd_reserve_released_at"] = now
            released = dev["_sd_reserve_released_at"]
            just_released = (
                released is not None
                and (now - released).total_seconds() < _SD_RESERVE_SETTLE_S)
            if reserve > 0 or just_released:
                settling = True
            if just_released:
                released_recently = True
        self._reserve_settling = settling
        # Only right after a release does the smoothed surplus still hold
        # the heating that just began; interruptible devices that may use
        # the reserve settle then, not for the whole hold (single raw dips
        # would reset their debounce for up to 30 min).
        self._reserve_released_recently = released_recently

    def _sd_start_reserve_w(self, dev, now):
        """Watts a program that has just started keeps free for its
        heating (0 for any other device).

        A washer takes in water at about 25 W for several minutes before
        it heats at about 2 kW. Its surplus looked free meanwhile, so a
        second machine started on it, and minutes later both heated from
        the grid or the battery; neither can be stopped mid-program. So a
        RUNNING program keeps (expected peak - measured power) free until
        it has drawn _SD_PEAK_REACHED_SHARE of the expected peak once, for
        at most _SD_START_RESERVE_S after its start (a cold wash never
        reaches the peak). The expected peak is the nominal power.

        No reserve without a power sensor (the peak can never be seen) or
        while the plug is off (nothing comes until it is on again). A plug
        that is unreachable (or reports no state) and a power sensor that
        fails before the peak was seen keep the whole peak reserved: a
        relay keeps its state through a WiFi dropout, so the program goes
        on, and nothing shows whether its heating has come.
        """
        if (not dev["startup_detection"]
                or dev["sd_state"] != SD_STATE_RUNNING
                or not dev["power_entity"]):
            return 0.0
        since = dev.get("sd_running_since")
        if (since is None
                or (now - since).total_seconds() >= _SD_START_RESERVE_S
                or dev.get("sd_peak_run") == since):
            return 0.0
        switch = self.hass.get_state(dev["switch_entity"])
        if switch == "off":
            return 0.0
        peak = float(dev["nominal_power"])
        if switch != "on":
            return peak
        watts, known = self._read_device_power(dev)
        if not known:
            return peak
        watts = max(0.0, watts)
        if watts >= _SD_PEAK_REACHED_SHARE * peak:
            dev["sd_peak_run"] = since
            return 0.0
        return peak - watts

    def _start_reserve_for(self, dev):
        """Start reserves of the other programs (W): not free for a
        surplus start of dev."""
        return sum(d["_sd_start_reserve_w"] for d in self.devices
                   if d is not dev)

    def _preempt_for_sd(self, sd_device, needed_w, turnon_excess,
                        battery_soc, soc_threshold, now, excess):
        """Preempt lower-priority devices to free up excess for SD device.

        Returns watts freed.
        """
        if self._surplus_blind:
            # Surplus unknown: shedding others cannot be shown to help.
            return 0
        if battery_soc >= 0 and battery_soc < soc_threshold:
            return 0

        deficit = needed_w - turnon_excess
        if deficit <= 0:
            return 0

        candidates = []
        for dev in self.devices:
            if dev["name"] == sd_device["name"]:
                continue
            if not dev.get("_cached_on", False):
                continue
            if not dev["managed_on"]:
                continue  # switched on by the user, don't preempt
            if self._is_manual_override(dev):
                continue  # Manual override: AURUM never switches it
            if not dev["interruptible"]:
                continue  # non-interruptible, don't preempt
            if dev["force_started"] or (
                    dev.get("_scheduling_reason") == SCHED_REASON_CHEAP_GRID
                    and self.pricing
                    and self.pricing.should_run_on_grid(dev) is not False
                    and (dev.get("price_mode") != PRICE_MODE_CHEAP_GRID_SOC
                         or battery_soc < 0
                         or battery_soc >= dev["soc_threshold"])):
                # Runs on grid on purpose (deadline, cheap tariff still
                # granted): what it frees is grid power, not surplus for
                # the program (audit #6, e.g. a night-tariff water heater).
                # A cheap-grid run whose cheap period has ended keeps its
                # label while surplus carries it, so the live grant decides.
                continue
            if dev["priority"] >= sd_device["priority"]:
                continue
            if (dev["startup_detection"]
                    and dev["sd_state"] == SD_STATE_RUNNING):
                continue
            if dev["on_since"]:
                on_s = (now - dev["on_since"]).total_seconds()
                if on_s < dev["min_on_time"]:
                    continue
            actual_w = self._get_device_power(dev)
            candidates.append((dev, actual_w))

        if not candidates:
            return 0

        # Shed only when the candidates together cover the deficit (as
        # HELIOS does). Shedding less cannot start the program: the victims
        # came back on after min_off_time and were shed again each time
        # their min_on_time ended, an off/on every few minutes for hours.
        if sum(power_w for _dev, power_w in candidates) < deficit:
            return 0

        candidates.sort(key=lambda x: x[0]["priority"])

        # ── Stage 1: greedy shed in priority-ascending order ─────
        # Build a victim list until the accumulated freed power meets
        # the deficit. This mirrors HELIOS behaviour.
        planned = []
        freed = 0
        for dev, power_w in candidates:
            if freed >= deficit:
                break
            planned.append((dev, power_w))
            freed += power_w

        # ── Stage 2: remove redundant victims to minimise over-shed ──
        # If the greedy pass over-shot the deficit (e.g. shed A=500W
        # + B=800W for a 1000W deficit → 1300W freed, over by 300W),
        # try to drop victims that are now redundant. Iterate smallest
        # power first so we keep the biggest useful contribution and
        # unshed the most granular ones.
        if len(planned) > 1 and freed > deficit:
            planned.sort(key=lambda x: x[1])  # smallest power first
            i = 0
            while i < len(planned):
                _dev, p = planned[i]
                if freed - p >= deficit:
                    planned.pop(i)
                    freed -= p
                else:
                    i += 1
            # Re-sort by priority ascending for deterministic shed order.
            planned.sort(key=lambda x: x[0]["priority"])

        # ── Stage 3: actually turn off the selected victims ──────
        victims = []
        for dev, power_w in planned:
            self._turn_off(dev, now, excess, battery_soc,
                           f"preempt_for_{sd_device['name']}")
            victims.append(f"{dev['name']}({power_w:.0f}W)")

        if victims:
            self.hass.log(
                f"AURUM PREEMPT: {', '.join(victims)} OFF "
                f"for {sd_device['name']} "
                f"(needs {needed_w:.0f}W, freed {freed:.0f}W)")
            self._notify(
                self._t("preempt",
                        victims=', '.join(victims),
                        name=sd_device['name']),
                tag=f"aurum_preempt_{sd_device['name']}")
        return freed

    # ══════════════════════════════════════════════════════════════
    #  DEVICE STATE HELPERS
    # ══════════════════════════════════════════════════════════════

    def _is_device_on(self, dev):
        """Check if device switch is currently on."""
        state = get_state_safe(self.hass, dev["switch_entity"])
        return state == "on"

    def _switch_state(self, dev):
        """'on', 'off', or None when the switch is unavailable or missing
        (AURUM cannot reach it). 'unknown' counts as off, as before 1.16:
        some switches (MQTT without retained state, assumed-state RF) only
        report a state once they have been commanded."""
        state = self.hass.get_state(dev["switch_entity"])
        if state is None or state == "unavailable":
            return None
        return "on" if state == "on" else "off"

    def _apply_switch_crosscheck(self, dev, is_on, now, keep_managed=False):
        """Align restored control state with the real switch.

        Called by PersistenceManager.restore, or on the first cycle the
        switch reports after it could not be read. OFF → nothing is
        running. ON → keep who started it (keep_managed: the saved or
        current managed_on), so a device the user switched on stays the
        user's after a restart; without a saved state it counts as
        AURUM's (pre-1.16 behaviour).
        """
        dev["_switch_recheck"] = False
        if is_on:
            if not keep_managed:
                dev["managed_on"] = True
            # Only restore on_since for SD devices if in running state
            sd_ok = (
                not dev.get("startup_detection")
                or dev.get("sd_state") == SD_STATE_RUNNING)
            if not sd_ok:
                dev["on_since"] = None
            elif not dev.get("on_since"):
                # Device is on but no timestamp saved → use now
                dev["on_since"] = now
        else:
            dev["managed_on"] = False
            dev["on_since"] = None
            dev["_runtime_tick"] = None
            dev["_scheduling_reason"] = None
        # Count runtime from now (or from the restore, for a deferred
        # check: the device was on while the switch was unavailable).
        if dev.get("on_since") and dev.get("_runtime_tick") is None:
            dev["_runtime_tick"] = now

    def _read_device_power(self, dev):
        """(watts, known): the power reading, or the nominal fallback with
        known=False while a configured power sensor is unavailable."""
        if dev["power_entity"]:
            watts = get_power_w(self.hass, dev["power_entity"], None)
            if watts is None:
                return dev["nominal_power"], False
            return watts, True
        return dev["nominal_power"], True

    def _get_device_power(self, dev):
        """Read current power or fall back to nominal."""
        if dev["power_entity"]:
            return get_power_w(self.hass, dev["power_entity"],
                               dev["nominal_power"])
        return dev["nominal_power"]

    def _turn_on(self, dev, now, excess, soc,
                 reason=SCHED_REASON_SURPLUS_AVAILABLE):
        """Turn a device on."""
        self.hass.turn_on(dev["switch_entity"])
        self._last_start_at = now
        dev["_reserve_since"] = None
        dev["_reserve_last"] = None
        dev["_reserve_lapsed_at"] = None
        dev["on_since"] = now
        dev["last_on"] = now
        dev["_runtime_tick"] = now
        dev["total_switches"] += 1
        dev["managed_on"] = True
        # Checked on the next cycle: seen off there, the start did not take.
        dev["_start_unconfirmed"] = True
        # A plain turn-on is NOT a forced start: clear any stale force-started
        # immunity so the device stays sheddable (SOC/surplus protection).
        # Deadline force-starts re-set force_started=True right after calling
        # _turn_on (see the "deadline_forced" callers), so this is safe.
        dev["force_started"] = False
        dev["_scheduling_reason"] = reason
        dev["excess_since"] = None
        dev["_excess_deficit_since"] = None
        dev["_soc_grid_deficit_since"] = None
        # A stale PV-gate release timer would skip debounce_off on the next
        # run, now that the release is executed without a deficit.
        dev["_pv_gate_low_since"] = None
        dev["_switch_times"].append(now)
        if self._pw_applies(dev):
            dev["_pw_since"] = now
            dev["_pw_samples"] = 0
        self._log_action(dev, "ON", excess, soc, reason)

    def _turn_off(self, dev, now, excess, soc, reason):
        """Turn a device off."""
        self.hass.turn_off(dev["switch_entity"])
        self._accumulate_runtime(dev, now)
        dev["on_since"] = None
        dev["last_off"] = now
        dev["_runtime_tick"] = None
        dev["managed_on"] = False
        dev["_start_unconfirmed"] = False
        dev["force_started"] = False
        dev["excess_since"] = None
        dev["_excess_deficit_since"] = None
        dev["_soc_grid_deficit_since"] = None
        dev["_pv_gate_low_since"] = None
        # Clear scheduling reason so the next turn-on decision starts fresh.
        # Without this, a stale "cheap_grid" reason can cause AURUM to treat
        # a later manually-started device as a cheap-grid device and apply
        # price-based turn-off logic against the user's wishes.
        dev["_scheduling_reason"] = None
        dev["_switch_times"].append(now)
        self._log_action(dev, "OFF", excess, soc, reason)

    def _deadline_urgent(self, dev, now):
        """Check if device must start now to meet its deadline.

        Returns True if: time_remaining < estimated_runtime + buffer.
        For a machine under startup detection the learned program duration
        counts when it is longer, or when none is configured.
        If muss_heute_entity is configured, deadline only applies
        when muss_heute is ON. Without muss_heute entity, deadline
        always applies (backward compatible).
        """
        deadline_str = dev.get("deadline")
        est_runtime = program_learning.planned_runtime_min(dev)
        if not deadline_str or not est_runtime:
            return False

        # Deadline force-start only when muss_heute is active.
        # _is_muss_heute() checks both the native auto-created switch
        # (switch.aurum_{slug}_muss_heute) and the optional legacy entity.
        # This guard always runs so a device with only a deadline set
        # does NOT get force-started every day without the user enabling
        # muss_heute explicitly.
        if not self._is_muss_heute(dev):
            return False

        # Regular devices: only the job runtime still missing counts, so a
        # device that already ran on PV since muss_heute was switched on is
        # not force-started on grid. SD devices are excluded: their deadline
        # is about the pending program, and muss_heute resets when it
        # finishes.
        runtime_needed = est_runtime * 60
        if not dev.get("startup_detection"):
            runtime_needed -= self._muss_heute_job_runtime_s(dev)
            if dev.get("stop_after_runtime"):
                # The daily cap (block 1c) stops the run once the daily
                # total reaches the target, so start no earlier than that
                # remainder needs. A cap already reached blocks today's run
                # (1c); the open job then carries over to the next cycle.
                daily_left = est_runtime * 60 - dev["runtime_today_s"]
                if daily_left > 0:
                    runtime_needed = min(runtime_needed, daily_left)
            if runtime_needed <= 0:
                return False

        try:
            parts = deadline_str.split(":")
            deadline_hour = int(parts[0])
            deadline_min = int(parts[1]) if len(parts) > 1 else 0

            deadline_today = self._deadline_due(
                dev, now, deadline_hour, deadline_min)

            if now >= deadline_today:
                # Deadline already passed but device not yet started:
                # force-start immediately (better late than never).
                # Once force_started=True this won't re-trigger.
                if not dev.get("force_started"):
                    return True
                return False

            time_remaining = (deadline_today - now).total_seconds()
            buffer = 300  # 5 min safety buffer

            return time_remaining <= (runtime_needed + buffer)
        except (ValueError, IndexError, AttributeError, TypeError):
            return False

    def _accumulate_runtime(self, dev, now, power_w=0):
        """Accumulate runtime and energy for device."""
        tick = dev.get("_runtime_tick") or dev.get("on_since")
        if tick:
            elapsed = max(0, (now - tick).total_seconds())
            dev["runtime_today_s"] += elapsed
            dev["energy_today_wh"] += power_w * elapsed / 3600
            # The program's own count, unaffected by the daily reset.
            if (dev.get("sd_state") == SD_STATE_RUNNING
                    and dev.get("sd_run_runtime_s") is not None):
                dev["sd_run_runtime_s"] += elapsed
        dev["_runtime_tick"] = now

    def _publish_device_states(self, shared, battery_soc):
        """Publish device states to shared dict."""
        device_states = []
        devices_on = 0
        total_power = 0
        for dev in self.devices:
            switch = self._switch_state(dev)
            is_on = switch == "on"
            # unmeasured: why "power" is not a reading, or None.
            if is_on:
                power, known = self._read_device_power(dev)
                # Nominal power (no or a failed power sensor) is a guess.
                if not dev["power_entity"]:
                    unmeasured = "on without a power sensor"
                elif not known:
                    unmeasured = "on, power sensor unavailable"
                else:
                    unmeasured = None
            else:
                # Off draws nothing; an unreachable switch may be on.
                power = 0
                unmeasured = (
                    "switch unavailable or missing" if switch is None
                    else None)
            # SD devices: always use sd_state as authoritative state.
            # In WAITING the Shelly is OFF but the state is still "waiting",
            # not "off". Non-SD devices use the physical switch state.
            if switch is None:
                state = DEVICE_STATE_UNAVAILABLE
            elif dev["startup_detection"] and dev["sd_state"]:
                state = dev["sd_state"]
            elif is_on:
                if not dev["managed_on"]:
                    state = "manual_override"
                else:
                    state = "on"
            else:
                state = "off"
            if is_on:
                devices_on += 1
                total_power += power

            device_states.append({
                "name": dev["name"],
                "slug": dev["slug"],
                "id": dev["id"],
                "state": state,
                "power": round(power, 1),
                "runtime_today_s": round(dev["runtime_today_s"]),
                "energy_today_wh": round(dev["energy_today_wh"], 1),
                "sd_state": dev.get("sd_state", ""),
                "soc_threshold": dev["soc_threshold"],
                "priority": dev["priority"],
                "force_started": dev.get("force_started", False),
                "interruptible": dev["interruptible"],
                "scheduling_reason": dev.get("_scheduling_reason"),
                "price_mode": dev.get("price_mode", "solar_only"),
                "max_price": dev.get("max_price", 0),
                "stop_after_runtime": dev.get("stop_after_runtime", False),
                "runtime_target_reached": self._runtime_target_reached(dev),
                # Physical switch state, so odd-cycle summaries count the
                # same devices as this cycle (an SD device in 'waiting' is
                # off; an 'unavailable' one is unknown).
                "switch_on": is_on,
                # "power" is a reading, not the nominal guess: the
                # base-load sampler learns only from measured cycles, and
                # its diagnostics name the reason.
                "power_measured": unmeasured is None,
                "power_unmeasured": unmeasured,
                # Authoritative off-reasons for the advisor: the manager
                # knows WHY a device is off; consumers must not re-derive.
                "disabled": self._is_disabled(dev),
                "condition_met": self._condition_met(dev),
                # The surplus would start it, but a program that has just
                # started still needs it for its heating.
                "start_reserve_hold": dev["_start_reserve_hold"],
                # None: no power watch; else checking / ok / no_power.
                "power_watch": self._pw_status(dev),
                "ignore_low_soc": dev["ignore_low_soc"],
                # None: nothing is learned for this device.
                "program_learning": program_learning.published(dev),
            })

        shared["device_states"] = device_states
        shared["devices_on"] = devices_on
        shared["device_power_total"] = round(total_power, 1)

        # Expose a global "cheap grid active" flag so external automations
        # (e.g. battery discharge block, inverter mode switch) can react
        # when AURUM is intentionally consuming grid power at low prices.
        # True if any device is currently ON with scheduling_reason=cheap_grid.
        shared["cheap_grid_active"] = any(
            d.get("_scheduling_reason") == SCHED_REASON_CHEAP_GRID
            and self._is_device_on(d)
            for d in self.devices
        )

    # ══════════════════════════════════════════════════════════════
    #  "FINISHED" PUSH AT THE REAL OFF (sd_off_power)
    # ══════════════════════════════════════════════════════════════

    def _sd_send_finished(self, dev, runtime_s, reason):
        self._notify(
            self._t("sd_finished", name=dev["name"],
                    minutes=int(runtime_s / 60), reason=reason),
            tag=f"aurum_sd_{dev['name']}")

    def _sd_check_finished_push(self, dev, now, actual_power, power_known,
                                new_run=False):
        """Send a held-back "finished" push once the machine is off.

        Sent when the power has stayed below sd_off_power for
        _SD_OFF_HOLD_S (the runtime in the push then runs up to that
        moment), after _SD_OFF_MAX_WAIT_S at the latest, and at once when
        the next program starts. A missing reading does not count as off.
        """
        since = dev.get("sd_notify_since")
        if since is None:
            return
        age_s = (now - since).total_seconds()
        runtime_s = dev.get("sd_notify_runtime_s") or 0
        cause = None
        if new_run or dev["sd_state"] not in ("", SD_STATE_STANDBY):
            cause = "next program"
        elif age_s >= _SD_OFF_MAX_WAIT_S:
            cause = "wait time over"
        elif power_known and actual_power < dev["sd_off_power"]:
            below = dev.get("_sd_off_below_since")
            if below is None:
                below = dev["_sd_off_below_since"] = now
            if (now - below).total_seconds() >= _SD_OFF_HOLD_S:
                cause = "off"
                runtime_s += (below - since).total_seconds()
                if self._is_device_on(dev):
                    # Off by itself, not because the plug was switched off.
                    program_learning.real_off(
                        dev, below, (below - since).total_seconds(),
                        self._learn_max_gap_s())
        else:
            dev["_sd_off_below_since"] = None
        if cause is None:
            return
        reason = dev.get("sd_notify_reason") or "smart_finish"
        dev["sd_notify_since"] = None
        dev["sd_notify_runtime_s"] = None
        dev["sd_notify_reason"] = None
        dev["_sd_off_below_since"] = None
        dev["sd_learn_open"] = None
        self.hass.log(
            f"AURUM SD [{dev['name']}]: finished push ({cause}, "
            f"{age_s / 60:.0f} min after the program finish)")
        self._sd_send_finished(dev, runtime_s, reason)

    # ══════════════════════════════════════════════════════════════
    #  POWER WATCH (opt-in)
    # ══════════════════════════════════════════════════════════════

    @staticmethod
    def _pw_applies(dev):
        """Only for regular devices with a power sensor: a machine under
        startup detection rightly draws standby power while it waits."""
        return bool(dev.get("power_watch") and dev.get("power_entity")
                    and not dev.get("startup_detection"))

    @staticmethod
    def _pw_threshold_w(dev):
        return max(_PW_MIN_W, _PW_SHARE * dev["nominal_power"])

    def _pw_status(self, dev):
        if not self._pw_applies(dev):
            return None
        if dev["_pw_fault"]:
            return "no_power"
        if dev["_pw_since"] is not None:
            return "checking"
        return "ok"

    @staticmethod
    def _pw_close_incident(dev):
        dev["_pw_fault"] = False
        dev["_pw_incident_since"] = None
        dev["_pw_notified"] = False
        dev["_pw_retry_done"] = False
        dev["_pw_retry_pending"] = False

    def _power_watch(self, dev, now, actual_power, power_known, excess,
                     battery_soc):
        """Check that a device AURUM switched on draws power.

        Returns True when it has just switched the device off for its one
        retry (the normal logic switches it on again after min_off_time
        if it is still wanted). A missing reading gives no verdict.
        """
        if not self._pw_applies(dev):
            return False
        incident = dev["_pw_incident_since"]
        if (incident is not None
                and (now - incident).total_seconds() >= _PW_INCIDENT_S):
            self._pw_close_incident(dev)
        since = dev["_pw_since"]
        if since is None or not power_known:
            return False
        threshold = self._pw_threshold_w(dev)
        if actual_power >= threshold:
            dev["_pw_since"] = None
            if dev["_pw_incident_since"] is not None:
                self.hass.log(
                    f"AURUM power watch [{dev['name']}]: draws power again "
                    f"({actual_power:.0f} W)")
                self._pw_close_incident(dev)
            return False
        dev["_pw_samples"] += 1
        elapsed = (now - since).total_seconds()
        if elapsed < _PW_GRACE_S or dev["_pw_samples"] < _PW_MIN_SAMPLES:
            return False

        # The start did not take: judged, until AURUM switches it on again.
        dev["_pw_since"] = None
        dev["_pw_fault"] = True
        after_retry = dev["_pw_retry_pending"]
        dev["_pw_retry_pending"] = False
        if dev["_pw_incident_since"] is None:
            dev["_pw_incident_since"] = now
        will_retry = not dev["_pw_retry_done"]
        _LOGGER.warning(
            "AURUM power watch: %s on for %.0f s, %.0f W < %.0f W%s",
            dev["name"], elapsed, actual_power, threshold,
            " (after the retry)" if after_retry else "")
        if not dev["_pw_notified"] or after_retry:
            dev["_pw_notified"] = True
            self._notify(
                self._t("power_watch_retry" if will_retry
                        else "power_watch_fault",
                        name=dev["name"], since=since.strftime("%H:%M"),
                        minutes=max(1, round(elapsed / 60)),
                        power=f"{actual_power:.0f}",
                        threshold=f"{threshold:.0f}"),
                tag=f"aurum_power_watch_{dev['slug']}")
        if not will_retry:
            return False
        dev["_pw_retry_done"] = True
        dev["_pw_retry_pending"] = True
        self._turn_off(dev, now, excess, battery_soc, _PW_RETRY_REASON)
        return True

    def _is_manual_override(self, dev):
        """Check if manual override is active for this device.

        Returns True if the native switch OR the legacy entity is ON.
        Both are checked independently – either being ON is sufficient.
        """
        slug = dev["slug"]
        # Native switch (auto-created by AURUM)
        if self.hass.get_state(override_entity_id(slug)) == "on":
            return True
        # Legacy fallback (user-configured input_boolean)
        legacy = dev.get("manual_override_entity")
        if legacy:
            try:
                return self.hass.get_state(legacy) == "on"
            except Exception:
                pass
        return False

    def _is_disabled(self, dev):
        """Check if the per-device disable (force-off) switch is active.

        Returns True if the native switch OR the legacy entity is ON.
        Used as a hard kill-switch, checked before manual override and
        PV logic. Graceful: False if the entity is missing/unavailable.
        """
        slug = dev["slug"]
        # Native switch (auto-created by AURUM)
        if self.hass.get_state(disable_entity_id(slug)) == "on":
            return True
        # Legacy fallback (user-configured input_boolean)
        legacy = dev.get("disable_entity")
        if legacy:
            try:
                return self.hass.get_state(legacy) == "on"
            except Exception:
                pass
        return False

    def _is_muss_heute(self, dev):
        """Check if 'must run today' is active for this device.

        Returns True if the native switch OR the legacy entity is ON.
        Both are checked independently – either being ON is sufficient.
        """
        slug = dev["slug"]
        # Native switch (auto-created by AURUM)
        if self.hass.get_state(muss_heute_entity_id(slug)) == "on":
            return True
        # Legacy fallback (user-configured input_boolean)
        legacy = dev.get("muss_heute_entity")
        if legacy:
            try:
                return self.hass.get_state(legacy) == "on"
            except Exception:
                pass
        return False

    def _reset_muss_heute(self, dev):
        """Auto-reset muss_heute to OFF after program completion.

        Turns off both the native switch and any legacy entity.
        """
        slug = dev["slug"]
        # AURUM switched it off itself: record that, so a re-arm before the
        # next device cycle is still seen as a new job (OFF→ON edge).
        dev["_mh_prev"] = False
        # A re-arm before the next cycle is a new job with its own deadline.
        dev["_mh_since"] = None
        # 1. Reset native switch
        try:
            native_id = muss_heute_entity_id(slug)
            if self.hass.get_state(native_id) == "on":
                self.hass.turn_off(native_id)
                _LOGGER.debug(
                    "AURUM: %s muss_heute -> OFF (program complete)",
                    dev["name"])
        except Exception as e:
            _LOGGER.warning(
                "Error resetting native muss_heute for %s: %s",
                dev["name"], e)
        # 2. Reset legacy entity if configured
        legacy = dev.get("muss_heute_entity")
        if legacy:
            try:
                if self.hass.get_state(legacy) == "on":
                    self.hass.turn_off(legacy)
            except Exception as e:
                _LOGGER.warning(
                    "Error resetting legacy muss_heute for %s: %s",
                    dev["name"], e)

    def _t(self, key, **kwargs):
        """Localize a runtime-notification string for the HA UI language.
        Falls back to English when the language or key is missing."""
        variants = _NOTIFY_STRINGS.get(key, {})
        template = variants.get(self.lang) or variants.get("en", key)
        try:
            return template.format(**kwargs)
        except (KeyError, IndexError):
            return template

    def _notify(self, message, tag=None, throttle_key=None, importance=None):
        """Send notification via HA persistent_notification + optional mobile push.

        Uses persistent_notification.create for broad compatibility.
        If notify_service is configured (e.g. 'notify.mobile_app_your_phone'),
        also sends a mobile push notification.
        """
        # ── Persistent notification (always) ──
        try:
            kwargs = {
                "message": message,
                "title": "AURUM",
            }
            if tag:
                kwargs["notification_id"] = tag
            self.hass.call_service(
                "persistent_notification/create", **kwargs)
        except Exception:
            pass  # best-effort

        # ── Mobile push (if configured) ──
        notify_svc = self.config.get("notify_service", "")
        if notify_svc:
            try:
                # notify_service can be "notify.mobile_app_your_phone"
                # or just "mobile_app_your_phone"
                svc = notify_svc if "/" in notify_svc else f"notify/{notify_svc}"
                push_kwargs = {
                    "message": message,
                    "title": "AURUM",
                }
                if tag:
                    push_kwargs["data"] = {"tag": tag}
                self.hass.call_service(svc, **push_kwargs)
            except Exception:
                pass  # best-effort

    def _log_action(self, dev, action, excess, soc, reason):
        """Log a device action to CSV."""
        if self.action_csv:
            self.action_csv.log_row([
                datetime.now().isoformat(),
                dev["name"],
                action,
                round(excess, 1),
                round(soc, 1) if soc >= 0 else "n/a",
                reason,
            ])

    def _reset_device_counters(self, dev):
        """Zero a single device's daily counters."""
        self.hass.log(
            f"AURUM daily {dev['name']}: "
            f"{dev['runtime_today_s'] / 60:.1f} min, "
            f"{dev['energy_today_wh'] / 1000:.3f} kWh")
        # An open "must run today" job keeps the runtime it already has:
        # base = -done, so job runtime = 0 - base = done after the reset.
        job_s = (self._muss_heute_job_runtime_s(dev)
                 if self._is_muss_heute(dev) else 0)
        dev["runtime_today_s"] = 0
        dev["_mh_runtime_base"] = -job_s
        dev["energy_today_wh"] = 0.0
        dev["total_switches"] = 0
        dev["_switch_times"] = []
        # Keep the reason of a device that is running across the boundary
        # (cheap-grid / PV-gate holds would otherwise be lost and the device
        # shed and restarted at midnight). Off devices start fresh.
        # Only a switch known to be off: an unreachable one is checked when
        # it reports again (_switch_recheck).
        if self._switch_state(dev) == "off":
            dev["_scheduling_reason"] = None
        # Force-started immunity must not survive the daily reset; a device
        # that was deadline-forced yesterday should be sheddable again today.
        dev["force_started"] = False

    def daily_reset(self, now=None):
        """Reset per-device daily counters at each device's day-start hour.

        Call every cycle with ``now``. Each device resets only when the
        current time crosses its own ``day_start_hour`` boundary (default
        0 = midnight). On the first call after startup the boundary is just
        recorded (no reset), matching the previous midnight behaviour.

        ``now=None`` resets every device unconditionally (used by tests and
        simulations that drive the reset explicitly).
        """
        if now is None:
            for dev in self.devices:
                self._reset_device_counters(dev)
            return

        for dev in self.devices:
            hour = dev.get("day_start_hour", 0) or 0
            cycle_start = now.replace(
                hour=int(hour), minute=0, second=0, microsecond=0)
            if cycle_start > now:
                cycle_start -= timedelta(days=1)
            last = dev.get("_last_reset")
            if last is None:
                dev["_last_reset"] = cycle_start
                continue
            if cycle_start > last:
                self._reset_device_counters(dev)
                dev["_last_reset"] = cycle_start
