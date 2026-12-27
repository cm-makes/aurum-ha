"""
AURUM – DataUpdateCoordinator
===============================
Orchestrates the update cycle:
  Energy → Battery → Devices → Publish → Persist
"""

import logging
import traceback
from datetime import datetime, timedelta

from homeassistant.core import HomeAssistant
from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)

from .const import DOMAIN
from .hass_bridge import HassAccess
from .modules.energy import EnergyManager
from .modules.battery import BatteryManager
from .modules.budget import BudgetManager
from .modules.devices import DeviceManager
from .modules.pricing import PricingManager
from .modules.advisor import AdvisorManager
from .modules.base_load import BaseLoadSampler
from .modules.entity_check import MissingEntityCheck, describe, format_missing
from .modules import program_learning
from .modules.helpers import CSVLogger, get_float
from .modules.persistence import PersistenceManager

_LOGGER = logging.getLogger(__name__)

# Inputs whose failure puts AURUM into safe mode and raises a repair issue.
# A failed PV reading already counts as 0 W (the safe value), and many
# inverters go unavailable every night, so PV gets no repair issue.
_ISSUE_INPUTS = ("grid", "battery_charge", "battery_discharge", "soc")


def summarize_cached_states(states):
    """devices_on, device_power_total and cheap_grid_active from a cached
    device_states list (odd cycles). Must agree with what DeviceManager
    publishes on even cycles: an 'unavailable' switch is not on."""
    inactive = ("off", "", "unavailable", "standby", "done", "waiting")

    def is_on(d):
        # switch_on is published by DeviceManager; the startup
        # placeholders don't have it.
        if "switch_on" in d:
            return bool(d["switch_on"])
        return d.get("state") not in inactive

    devices_on = sum(1 for d in states if is_on(d))
    power = sum(d.get("power", 0) for d in states)
    cheap = any(
        d.get("scheduling_reason") == "cheap_grid" and is_on(d)
        for d in states)
    return devices_on, power, cheap


def budget_day_state_is_stale(saved_at, now):
    """True when restored budget day values (trajectory anchor, PV-counter
    midnight snapshot) belong to an earlier calendar day or to an unknown
    date. Learned values are not affected."""
    return saved_at is None or saved_at.date() < now.date()


def initial_device_states(devices):
    """Placeholder device_states published until the first device cycle.

    The counters come from the restored state: the energy sensors are
    TOTAL_INCREASING, and publishing 0 until the first device cycle made
    the recorder count today's energy twice after every restart/reload.
    """
    return [
        {
            "name": dev["name"],
            "slug": dev["slug"],
            "id": dev["id"],
            "state": "off",
            "power": 0,
            "runtime_today_s": round(dev.get("runtime_today_s", 0)),
            "energy_today_wh": round(dev.get("energy_today_wh", 0.0), 1),
            "sd_state": dev.get("sd_state", ""),
            "price_mode": dev.get("price_mode", "solar_only"),
            # The sensor platform creates the program sensor from this.
            "program_learning": program_learning.published(dev),
        }
        for dev in devices
    ]


class AurumCoordinator(DataUpdateCoordinator):
    """AURUM coordinator – orchestrates all modules every N seconds."""

    STARTUP_GRACE_CYCLES = 6  # 6 × 15s = 90s sensor warmup
    # After the grace, startup waits at most this long for the grid meter
    # and the SOC sensor. Then AURUM runs with the fail-safe input
    # handling (energy.py) instead of waiting forever.
    STARTUP_MAX_WAIT_S = 300
    # A failed hub input becomes an HA repair issue after this long.
    ISSUE_DELAY_S = 900
    # The check for configured entities that no longer exist waits for
    # Home Assistant to be running, at most this long after cycle 1.
    ENTITY_CHECK_MAX_WAIT_S = 3600
    # System clock vs Home Assistant's time zone: a difference this large
    # is a time zone mismatch, not a slow cycle.
    TZ_TOLERANCE_S = 300

    def __init__(self, hass: HomeAssistant, config_entry: ConfigEntry):
        """Initialize coordinator and all modules."""
        self.config = {**config_entry.data, **config_entry.options}
        self.config_entry = config_entry

        update_interval = self.config.get("update_interval", 15)

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=update_interval),
        )

        # ── Bridge: adapts HA Core APIs to simple interface ────────
        self.bridge = HassAccess(hass)

        # ── State ──────────────────────────────────────────────────
        self.cycle = 0
        self.device_states: list[dict] = []
        self._last_daily_reset: int = -1  # day of year
        self._first_cycle_at = None   # wall clock of cycle 1
        self._in_startup = True       # latched off when startup ends
        # repair issue id -> (translation_key, placeholders)
        self._issues: dict = {}
        # Configured entities that no longer exist (repair issue).
        self.entity_check = MissingEntityCheck(self.config)

        # ── Create modules ─────────────────────────────────────────
        self.energy = EnergyManager(self.bridge, self.config)
        self.battery = BatteryManager(self.bridge, self.config)
        # Budget module: optional – only active when pv_forecast_entity set
        self.budget = (
            BudgetManager(self.bridge, self.config)
            if self.config.get("pv_forecast_entity") else None)
        self.devices = DeviceManager(self.bridge, self.config)
        self.pricing = PricingManager(self.bridge, self.config)
        self.devices.pricing = self.pricing  # expose to device manager
        self.advisor = AdvisorManager(self.bridge, self.config)
        self.persistence = PersistenceManager(self.bridge, self.config)
        # Learns the budget's hourly household load (used with a budget).
        self.base_load = BaseLoadSampler(self.config)
        if self.budget and not self.base_load.enabled:
            _LOGGER.info(
                "AURUM budget: household load is not learned (%s), the "
                "budget assumes %s W per hour",
                self.base_load.disabled_reason,
                self.budget.avg_consumption_w)

        # ── Daily adaptation tracking ──────────────────────────────
        self._last_adapt_day: int = -1          # day of year for 17:00 adapt
        self._last_weather_learning_hour: int = -1  # hour for hourly learning

        # ── Device state cache (used on odd cycles) ────────────────
        self._cached_device_states: list[dict] = []
        # False after a failed device step until the next good one: odd
        # cycles then reuse a stale cache (see Step 3).
        self._device_step_ok = True

        # ── CSV loggers (initialized in async_setup) ───────────────
        self.action_csv = None

    async def async_setup(self):
        """Async initialization: restore state, init CSV."""
        config = self.config

        def _init_io():
            self.action_csv = CSVLogger(
                self.bridge,
                self.hass.config.path("aurum_actions.csv"),
                ['timestamp', 'device', 'action', 'excess',
                 'battery_soc', 'reason'],
                config.get("action_csv_max_lines", 5000))
            self.devices.action_csv = self.action_csv

            try:
                budget_state = self.persistence.restore(self.devices)
                _LOGGER.info("AURUM state restored")
                if self.budget and budget_state:
                    try:
                        self.budget.restore_state(budget_state)
                        _LOGGER.info("AURUM budget state restored")
                        # The trajectory anchor and the PV-counter midnight
                        # snapshot belong to the day they were saved; after
                        # a restart across midnight yesterday's anchor set
                        # the budget to 0 W for the whole day. Learned
                        # values (safety factor, weather) are kept.
                        saved_at = self.persistence.last_saved_at
                        now = datetime.now()
                        if budget_day_state_is_stale(saved_at, now):
                            self.budget.daily_reset()
                            _LOGGER.info(
                                "AURUM budget: state from %s, day values "
                                "reset", saved_at or "unknown date")
                        # The restored day values belong to today now: a
                        # startup that ends after midnight must still run
                        # the midnight reset (it was skipped while this was
                        # -1 on the first cycle).
                        self._last_daily_reset = now.timetuple().tm_yday
                    except Exception as be:
                        _LOGGER.warning("Budget state restore failed: %s", be)
            except Exception as e:
                _LOGGER.warning("State restore failed (fresh start): %s", e)

        await self.hass.async_add_executor_job(_init_io)

        # Pre-populate device_states for entity setup (restored counters).
        self.device_states = initial_device_states(self.devices.devices)
        # Seed the odd-cycle cache with the placeholders: the first
        # post-startup cycle is odd (grace=6 → cycle 7), and an empty
        # cache would make the advisor report "idle – no devices" for
        # one cycle on every restart even with devices configured.
        self._cached_device_states = list(self.device_states)

    async def async_save_state(self):
        """Write the state file now (executor). Never raises."""
        try:
            await self.hass.async_add_executor_job(
                self.persistence.save, self.devices, self.budget)
            return True
        except Exception as e:
            _LOGGER.warning("State save failed: %s", e)
            return False

    async def async_shutdown(self):
        """Save state, then run base coordinator teardown."""
        if await self.async_save_state():
            _LOGGER.info("AURUM state saved on shutdown")
        self._clear_repair_issues()
        # Let the base DataUpdateCoordinator cancel its refresh timer,
        # unsubscribe the EVENT_HOMEASSISTANT_STOP listener and shut down the
        # debouncer. Skipping this leaked one bus listener per reload.
        await super().async_shutdown()

    # ══════════════════════════════════════════════════════════════
    #  MAIN UPDATE LOOP
    # ══════════════════════════════════════════════════════════════

    def _run_advisor(self, shared):
        """Fill shared["advisor"] – a pure summary that must never raise
        into the control loop. Invoked from the update loop's finally
        block so it covers every return path."""
        try:
            shared["advisor"] = self.advisor.update(shared)
        except Exception as e:
            _LOGGER.warning("Advisor error: %s", e)

    def _learn_base_load(self, shared):
        """Sample the household load without AURUM's devices (after the
        device step, which sets device_power_total). At each hour
        boundary the finished hour goes into the budget's consumption
        profile, so a restart loses at most the hour in progress. Never
        raises into the control loop."""
        try:
            finished = self.base_load.sample(shared)
            if finished:
                self.budget.update_consumption_profile(
                    {"hourly_consumption_w": finished})
        except Exception as e:  # noqa: BLE001 – learning is best effort
            _LOGGER.warning("Base load error: %s", e)

    def _grid_ready(self):
        """The grid meter reports a number."""
        grid = self.config.get("grid_power_entity")
        return bool(grid) and get_float(self.bridge, grid, None) is not None

    def _entities_ready(self):
        """The grid meter (and the SOC sensor, when configured) report a
        number. Without the SOC wait, a slow cloud SOC integration made
        every restart run on an unknown SOC."""
        if not self._grid_ready():
            return False
        soc = self.config.get("battery_soc_entity")
        if soc and get_float(self.bridge, soc, None) is None:
            return False
        return True

    def _is_startup(self, now):
        """Startup guard: the grace cycles, then until the sensors are
        ready, at most STARTUP_MAX_WAIT_S. Latched off once it ends, so a
        sensor that fails later is handled by the fail-safe logic.

        Returns (startup_mode, ready)."""
        if not self._in_startup:
            return False, True
        ready = self._entities_ready()
        if self._first_cycle_at is None:
            self._first_cycle_at = now
        waited = (now - self._first_cycle_at).total_seconds()
        if self.cycle <= self.STARTUP_GRACE_CYCLES or (
                not ready and waited < self.STARTUP_MAX_WAIT_S):
            return True, ready
        self._in_startup = False
        if not ready:
            _LOGGER.warning(
                "AURUM: grid or SOC sensor still not available after %d s "
                "– starting in fail-safe mode", int(waited))
        return False, ready

    def _ha_running(self):
        """Home Assistant has finished starting (CoreState.running).
        hass.is_running also counts STARTING, while integrations are
        still loading."""
        state = getattr(self.hass, "state", None)
        return str(getattr(state, "value", state)).lower() == "running"

    def _check_missing_entities(self, shared):
        """Check that the entities in the config exist (entity_check.py)
        and publish the confirmed missing ones in
        shared["missing_entities"]. Checks start once Home Assistant is
        running (at most ENTITY_CHECK_MAX_WAIT_S after cycle 1): at setup
        the integrations behind the plugs and sensors are still loading.
        Each change is logged once. Never raises into the control loop."""
        check = self.entity_check
        try:
            now = shared["now"]
            waited = ((now - self._first_cycle_at).total_seconds()
                      if self._first_cycle_at else 0)
            if ((self._ha_running()
                    or waited >= self.ENTITY_CHECK_MAX_WAIT_S)
                    and check.due(now)):
                before = check.missing_entities()
                if check.check(
                        lambda e: self.bridge.get_state(e) is not None,
                        now):
                    new = [r for r in check.missing
                           if r["entity"] not in before]
                    back = before - check.missing_entities()
                    if new:
                        _LOGGER.warning(
                            "AURUM: configured entities not found (renamed "
                            "or removed?), select the current ones in "
                            "Configure: %s",
                            "; ".join(describe(r, code=False) for r in new))
                    if back:
                        _LOGGER.info(
                            "AURUM: configured entities found again: %s",
                            ", ".join(sorted(back)))
        except Exception as e:  # noqa: BLE001 – the check is best effort
            _LOGGER.debug("AURUM entity check failed: %s", e)
        shared["missing_entities"] = list(check.missing)

    def _input_issue_held(self, fault, now):
        """A failed hub input whose entity does not exist belongs in the
        missing-entities issue ("not found"). Hold back its input_* issue
        while the entity check may still report it: the check starts only
        once Home Assistant is running and confirms CONFIRM_S later, so
        Repairs would otherwise show "unavailable" for a few minutes
        before "not found" replaces it.

        The hold ends CONFIRM_S + 2 * CHECK_INTERVAL_S after the fault
        began or after the check first ran (before that: its latest
        start, ENTITY_CHECK_MAX_WAIT_S after cycle 1), whichever is
        later. A check that runs on time has reported the entity by then,
        so the input_* issue still appears if the check does not run."""
        try:
            check = self.entity_check
            entity = fault.get("entity")
            since = fault.get("since")
            if (since is None
                    or entity not in {r["entity"] for r in check.refs}
                    or self.bridge.get_state(entity) is not None):
                return False
            first = check.first_check
            if first is None:
                if self._first_cycle_at is None:
                    return False
                first = self._first_cycle_at + timedelta(
                    seconds=self.ENTITY_CHECK_MAX_WAIT_S)
            held_s = check.CONFIRM_S + 2 * check.CHECK_INTERVAL_S
            return (now - max(since, first)).total_seconds() < held_s
        except Exception:  # noqa: BLE001 – never hold on an error
            return False

    def _update_repair_issues(self, shared):
        """Raise an HA repair issue for a hub input that has failed for
        ISSUE_DELAY_S, and one listing the configured entities that no
        longer exist (shared["missing_entities"]). Each is deleted when
        the cause is gone. Best effort: never raises into the control
        loop."""
        try:
            from homeassistant.helpers import issue_registry as ir
        except ImportError:
            return
        try:
            now = shared["now"]
            missing = shared.get("missing_entities") or []
            missing_ids = {ref["entity"] for ref in missing}
            wanted = {}
            for fault in shared.get("input_faults") or []:
                if fault.get("input") not in _ISSUE_INPUTS:
                    continue
                # A sensor that no longer exists is in the missing-entities
                # issue: one issue per cause, worded "not found".
                if fault.get("entity") in missing_ids:
                    continue
                since = fault.get("since")
                if (since is None or (now - since).total_seconds()
                        < self.ISSUE_DELAY_S):
                    continue
                issue_id = f"input_{fault['input']}"
                # Delays an issue, never withdraws one already shown.
                if (issue_id not in self._issues
                        and self._input_issue_held(fault, now)):
                    continue
                wanted[issue_id] = (
                    f"input_{fault['status']}",
                    {"entity": fault["entity"] or "?"})
            tz_issue = self._timezone_mismatch(now)
            if tz_issue:
                wanted["timezone_mismatch"] = ("timezone_mismatch", tz_issue)
            if missing:
                # The placeholder is not translated by HA: AURUM writes
                # the field labels in the HA language.
                lang = getattr(self.bridge, "language", "en") or "en"
                wanted["missing_entities"] = (
                    "missing_entities",
                    {"entities": format_missing(missing, lang)})
            for issue_id in list(self._issues):
                if issue_id not in wanted:
                    ir.async_delete_issue(self.hass, DOMAIN, issue_id)
                    del self._issues[issue_id]
            for issue_id, key in wanted.items():
                if self._issues.get(issue_id) == key:
                    continue
                translation_key, placeholders = key
                ir.async_create_issue(
                    self.hass, DOMAIN, issue_id,
                    is_fixable=False,
                    is_persistent=False,
                    severity=ir.IssueSeverity.WARNING,
                    translation_key=translation_key,
                    translation_placeholders=placeholders,
                )
                self._issues[issue_id] = key
        except Exception as e:  # noqa: BLE001 – issues are best effort
            _LOGGER.debug("AURUM repair issue update failed: %s", e)

    def _timezone_mismatch(self, now):
        """Placeholders for the timezone issue, or None.

        AURUM's clock is the system's local time (datetime.now()); deadlines,
        cheap periods and day resets read it. A container without TZ runs
        on UTC while Home Assistant shows its own time zone, and every time
        of day is then off by hours. The difference is rounded to a quarter
        of an hour, so the placeholders (and the issue) don't change every
        cycle.
        """
        try:
            from homeassistant.util import dt as dt_util
            ha_now = dt_util.now().replace(tzinfo=None)
        except Exception:  # noqa: BLE001
            return None
        diff_s = (now - ha_now).total_seconds()
        if abs(diff_s) < self.TZ_TOLERANCE_S:
            return None
        quarters = round(abs(diff_s) / 900)
        sign = "+" if diff_s > 0 else "-"
        return {
            "difference": f"{sign}{quarters // 4}:{(quarters % 4) * 15:02d} h",
            "time_zone": str(getattr(self.hass.config, "time_zone", "?")),
        }

    def _clear_repair_issues(self):
        """Delete every repair issue this coordinator raised."""
        if not self._issues:
            return
        try:
            from homeassistant.helpers import issue_registry as ir
            for issue_id in list(self._issues):
                ir.async_delete_issue(self.hass, DOMAIN, issue_id)
        except Exception as e:  # noqa: BLE001
            _LOGGER.debug("AURUM repair issue cleanup failed: %s", e)
        self._issues = {}

    async def _async_update_data(self):
        """Orchestrate: Energy → Battery → Devices → Persist."""
        self.cycle += 1
        shared = {"now": datetime.now(), "cycle": self.cycle}
        try:
            # ── Startup guard ──────────────────────────────────────
            startup_mode, _ready = self._is_startup(shared["now"])
            if startup_mode and self.cycle == 1 and not self._grid_ready():
                _LOGGER.info("AURUM: Waiting for sensors...")

            # ── Step 1: Energy sensors ─────────────────────────────
            # Also during startup: warms the EMAs, and a sensor that is not
            # reporting yet gets its health, so AURUM's mirror sensors are
            # unavailable instead of a live-looking 0 W.
            try:
                self.energy.update(shared)
            except Exception as e:
                _LOGGER.warning("Energy error: %s", e)

            if startup_mode:
                shared["battery_mode"] = "startup"
                shared["devices_on"] = 0
                shared["excess"] = shared.get("excess", 0)
                return shared

            self._check_missing_entities(shared)
            self._update_repair_issues(shared)

            # ── Step 2: Battery mode ───────────────────────────────
            try:
                self.battery.update(shared)
            except Exception as e:
                _LOGGER.warning("Battery error: %s", e)

            # ── Step 2b: PV forecast budget (optional) ─────────────
            if self.budget:
                try:
                    self.budget.update(shared)
                    now = shared["now"]
                    adapt_day = now.timetuple().tm_yday
                    current_hour = now.hour

                    # Hourly: weather factor learning (daytime only)
                    if (current_hour != self._last_weather_learning_hour
                            and 6 <= current_hour <= 20):
                        self.budget.update_weather_learning(shared)
                        self._last_weather_learning_hour = current_hour

                    # The consumption profile is fed at each hour boundary
                    # (step 4b), not here: it needs this cycle's device power.

                    # Daily: safety-factor adaptation at 17:00
                    # Use a 5-minute window so a larger configured
                    # update_interval can't step over a 60s window
                    # and skip the daily adaptation. _last_adapt_day still
                    # guards against running it more than once per day.
                    if (current_hour == 17 and now.minute < 5
                            and adapt_day != self._last_adapt_day):
                        self.budget.adapt_safety_factor(shared)
                        self._last_adapt_day = adapt_day
                except Exception as e:
                    _LOGGER.warning("Budget error: %s", e)

            # ── Daily reset ───────────────────────────────────────
            # Per-device reset at each device's configured day_start_hour
            # (checked every cycle; each device resets at its own boundary).
            self.devices.daily_reset(shared["now"])

            # Budget learned-state reset stays aligned to the calendar day
            # (midnight): it is a global, forecast-driven quantity.
            today = shared["now"].timetuple().tm_yday
            if today != self._last_daily_reset:
                if self._last_daily_reset >= 0 and self.budget:
                    self.budget.daily_reset()
                    _LOGGER.info("AURUM: Budget daily reset")
                self._last_daily_reset = today

            # ── Step 2c: Pricing (optional) ───────────────────────
            if self.pricing.active:
                try:
                    self.pricing.update(shared)
                    self.pricing.snapshot(shared)
                except Exception as e:
                    _LOGGER.warning("Pricing error: %s", e)

            # ── Step 3: Device control (every 2nd cycle) ───────────
            if self.cycle % 2 == 0:
                try:
                    await self.hass.async_add_executor_job(
                        self.devices.update, shared)
                    self._cached_device_states = shared.get(
                        "device_states", [])
                    self._device_step_ok = True
                except Exception as e:
                    self._device_step_ok = False
                    _LOGGER.warning("Devices error: %s", e)
            else:
                shared["device_states"] = self._cached_device_states
                # Derive the summary from cached states so the binary
                # sensor doesn't flap on odd cycles.
                (shared["devices_on"], shared["device_power_total"],
                 shared["cheap_grid_active"]) = summarize_cached_states(
                    self._cached_device_states)
                if not self._device_step_ok:
                    # The cache is from before the failing device step:
                    # the base-load sampler must not learn from it.
                    shared["base_load_device_data_stale"] = True

            # ── Step 4: Update device_states cache ─────────────────
            # Keep the previous list when the device step failed: an empty
            # list dropped every per-device sensor (energy too) to 0.
            if "device_states" in shared:
                self.device_states = shared["device_states"]

            # ── Step 4b: Household base load (budget only) ─────────
            if self.budget:
                self._learn_base_load(shared)

            # ── Step 5: CSV flush ──────────────────────────────────
            if self.action_csv and self.cycle % 2 == 0:
                try:
                    await self.hass.async_add_executor_job(
                        self.action_csv.flush)
                except Exception as e:
                    _LOGGER.warning("CSV flush error: %s", e)

            # ── Step 6: State persistence (every 5 min) ────────────
            if self.cycle % 20 == 0:
                try:
                    await self.hass.async_add_executor_job(
                        self.persistence.save, self.devices, self.budget)
                except Exception as e:
                    _LOGGER.warning("Persistence error: %s", e)

            return shared

        except Exception as e:
            _LOGGER.error("AURUM update error: %s\n%s",
                          e, traceback.format_exc())
            raise UpdateFailed(f"Update failed: {e}") from e
        finally:
            # ── Advisor (decision transparency) ────────────────────
            # Single exit point: runs on EVERY return path (startup
            # early-returns, main path, future guards) so no new
            # early-return can forget it. Mutates the shared dict that
            # is being returned; the advisor itself handles the startup
            # snapshot and never raises into the control loop.
            self._run_advisor(shared)
