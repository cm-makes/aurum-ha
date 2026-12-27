"""
AURUM – Persistence Manager
=============================
JSON-based state save/restore with atomic writes.
Persists device runtimes, startup detection state, and control state.
"""

import json
import logging
import os
import tempfile
from datetime import datetime, timedelta

from . import program_learning

_LOGGER = logging.getLogger(__name__)

# Fields that are datetime objects (save as ISO string, restore as datetime)
_DATETIME_FIELDS = (
    "on_since", "last_on", "last_off",
    "sd_detected_at", "sd_waiting_since", "sd_running_since",
    "sd_lockout_until", "sd_power_above_since", "sd_power_below_since",
    # The run whose expected peak was measured: a restart during the
    # program must not bring its start reserve back.
    "sd_peak_run",
    # When muss_heute was armed: the deadline is the first HH:MM after it.
    # Without it, a restart re-anchored the deadline to the restart time.
    "_mh_since",
    # A "finished" push held back until the machine is really off: sent
    # after the restart instead of lost.
    "sd_notify_since",
)

# Fields that are simple values (save/restore as-is)
_VALUE_FIELDS = (
    "runtime_today_s", "energy_today_wh", "total_switches",
    "sd_state", "managed_on", "force_started",
    # Why a running device was started (cheap_grid / solar_pv / ...).
    # Without it a cheap-grid or PV-gate run was treated as a plain
    # surplus run after a restart and shed. Cleared below if the switch
    # is off.
    "_scheduling_reason",
    "sd_rearm_pending",
    # Runtime counted for the running program (the 'finished' push). Not
    # zeroed at a day rollover: the program goes on across the boundary.
    "sd_run_runtime_s",
    "_mh_runtime_base",
    # Last seen muss_heute state: without it, an arm made after the last
    # save (or right after a restart) was not seen as a new job.
    "_mh_prev",
    # Run condition latch (restart margin): without it, a restart reopened
    # the band and a tank cooling from 55 to 53 was heated again at once.
    # Not zeroed at a day rollover: it follows the sensor, not the day.
    "_cond_latch",
    "sd_notify_runtime_s",
    "sd_notify_reason",
    # Learned programs and the run being recorded (program_learning.py).
    # Not zeroed at a day rollover.
    "sd_learned_runs",
    "sd_learn_run",
    "sd_learn_open",
    "sd_learn_skip",
)

# 1.1.0 keyed each device by its name, 1.2.0 (v1.19) by its stable id.
STATE_VERSION = "1.2.0"


def _version(text):
    """'1.2.0' -> (1, 2, 0); anything unreadable -> (0,)."""
    try:
        return tuple(int(p) for p in str(text).split("."))
    except (TypeError, ValueError):
        return (0,)


def _saved_for(state, dev):
    """The saved dict of one device, or None.

    A 1.2.0 file is read by id only: a new device named like the id of a
    renamed one ("pool") must not get that device's counters. An older
    file is read by name, once; the next save writes it by id.
    """
    if _version(state.get("_meta", {}).get("version")) >= _version(
            STATE_VERSION):
        saved = state.get(dev.get("id"))
    else:
        saved = state.get(dev["name"])
    return saved if isinstance(saved, dict) else None


class PersistenceManager:
    """Save and restore AURUM state to JSON file."""

    def __init__(self, hass, config):
        self.hass = hass
        config_dir = hass.config_path
        self.state_file = config.get(
            "state_file",
            os.path.join(str(config_dir), "aurum_state.json"))
        # When the restored file was written (None: no file, no stamp).
        # The coordinator uses it to drop yesterday's budget day state.
        self.last_saved_at = None

    def save(self, devices, budget=None):
        """Save device state (and optional budget state) to JSON (atomic write)."""
        now = datetime.now()
        state = {
            "_meta": {
                "saved_at": now.isoformat(),
                "saved_date": now.strftime("%Y-%m-%d"),
                # 1.2.0: devices keyed by their stable id (v1.19), before
                # by name. See _saved_for.
                "version": STATE_VERSION,
            },
        }

        for dev in devices.devices:
            dev_state = {}

            # Save datetime fields as ISO strings
            for field in _DATETIME_FIELDS:
                val = dev.get(field)
                dev_state[field] = val.isoformat() if val else None

            # Save simple value fields
            for field in _VALUE_FIELDS:
                dev_state[field] = dev.get(field)

            state[dev["id"]] = dev_state

        # Save budget learned state (safety factor, weather observations, etc.)
        if budget is not None:
            try:
                state["_budget"] = budget.get_state_for_save()
            except Exception as e:
                _LOGGER.warning("Budget state save failed: %s", e)

        # Atomic write: write to temp file, then rename
        tmp_path = None
        try:
            dir_name = os.path.dirname(self.state_file)
            fd, tmp_path = tempfile.mkstemp(
                dir=dir_name, suffix=".tmp")
            with os.fdopen(fd, 'w') as f:
                json.dump(state, f, indent=2)
            os.replace(tmp_path, self.state_file)
        except Exception as e:
            _LOGGER.warning("State save failed: %s", e)
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def restore(self, devices):
        """Restore device state from JSON."""
        if not os.path.exists(self.state_file):
            _LOGGER.info("No state file found – fresh start")
            return

        try:
            with open(self.state_file, 'r') as f:
                state = json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            _LOGGER.warning("State file corrupt, starting fresh: %s", e)
            return

        # Per-device daily-cycle rollover check. Each device's "day" ends at
        # its own day_start_hour (default 0 = midnight), so we compare the
        # save timestamp against that device's current cycle boundary rather
        # than a single global calendar day — otherwise a restart in the
        # pre-boundary window (e.g. 03:00 for a 09:00 device) would wrongly
        # zero runtime that still belongs to the ongoing cycle.
        saved_at_str = state.get("_meta", {}).get("saved_at")
        saved_at = None
        if saved_at_str:
            try:
                saved_at = datetime.fromisoformat(saved_at_str)
            except (ValueError, TypeError):
                saved_at = None
        self.last_saved_at = saved_at
        now = datetime.now()

        def _cycle_start(dev):
            hour = int(dev.get("day_start_hour", 0) or 0)
            cs = now.replace(hour=hour, minute=0, second=0, microsecond=0)
            if cs > now:
                cs -= timedelta(days=1)
            return cs

        for dev in devices.devices:
            name = dev["name"]
            # Anchor the reset boundary so coordinator.daily_reset(now) won't
            # immediately re-reset right after a restart.
            cycle_start = _cycle_start(dev)
            dev["_last_reset"] = cycle_start

            saved = _saved_for(state, dev)
            if saved is None:
                continue

            # This device's cycle rolled over iff the save predates its
            # current boundary (day_start_hour aware).
            rolled_over = (saved_at is None) or (saved_at < cycle_start)
            if rolled_over:
                _LOGGER.info(
                    "AURUM: %s daily cycle rolled over since save (%s) — "
                    "resetting counters", name, saved_at_str or "unknown")

            # Restore simple value fields
            for field in _VALUE_FIELDS:
                if field in saved:
                    if rolled_over and field in ("runtime_today_s",
                                                 "energy_today_wh",
                                                 "total_switches",
                                                 "_mh_runtime_base"):
                        dev[field] = 0
                    elif rolled_over and field == "force_started":
                        # Same as daily_reset: forced immunity must not
                        # survive the day boundary (audit #4).
                        dev[field] = False
                    else:
                        dev[field] = saved[field]

            program_learning.sanitize(dev)

            # Restore datetime fields
            for field in _DATETIME_FIELDS:
                val = saved.get(field)
                if val:
                    try:
                        dev[field] = datetime.fromisoformat(val)
                    except (ValueError, TypeError):
                        dev[field] = None
                else:
                    dev[field] = None

            # Safety: if sd_state is "running" but sd_running_since
            # is missing, reset to standby (prevents crash)
            if dev.get("sd_state") == "running" and not dev.get(
                    "sd_running_since"):
                _LOGGER.warning(
                    "AURUM: %s was 'running' but no timestamp, "
                    "resetting to standby", name)
                dev["sd_state"] = "standby"
                dev["force_started"] = False

            # Same for "waiting" state
            if dev.get("sd_state") == "waiting" and not dev.get(
                    "sd_waiting_since"):
                _LOGGER.warning(
                    "AURUM: %s was 'waiting' but no timestamp, "
                    "resetting to standby", name)
                dev["sd_state"] = "standby"

            # Quiet and standby timers covered HA's downtime, which nobody
            # observed: a finish or a detection must be seen again.
            dev["sd_power_below_since"] = None
            dev["sd_power_above_since"] = None

            # Same for "detected" state
            if dev.get("sd_state") == "detected":
                dev["sd_state"] = "standby"
                _LOGGER.info(
                    "AURUM: %s was 'detected' at restart, "
                    "resetting to standby", name)

        # ── HELIOS pattern: verify against actual HA switch state ────
        # Saved state may be stale — always cross-check with real switch
        # (DeviceManager._apply_switch_crosscheck). At boot the switch is
        # often still unavailable (integration not connected yet): reading
        # that as OFF made an AURUM-managed device a "manual override"
        # once it reported ON. Keep the saved state then; DeviceManager
        # cross-checks on the first cycle the switch reports.
        now = datetime.now()
        for dev in devices.devices:
            dev["_runtime_tick"] = None
            # 'unknown' is deferred too: MQTT switches report it until
            # their retained state arrives.
            raw = self.hass.get_state(dev["switch_entity"])
            if raw is None or raw in ("unavailable", "unknown"):
                dev["_switch_recheck"] = True
                if dev.get("on_since"):
                    dev["_runtime_tick"] = now
                continue
            saved = _saved_for(state, dev)
            devices._apply_switch_crosscheck(
                dev, raw == "on", now,
                keep_managed=isinstance(saved, dict)
                and "managed_on" in saved)

        _LOGGER.info("AURUM state restored from %s", self.state_file)
        return state.get("_budget")  # return budget state for coordinator
