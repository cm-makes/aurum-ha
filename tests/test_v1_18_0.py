"""v1.18.0: "finished" at the real off, power watch, time zone check.

1. Dishwashers dry on for 13-39 min at about 3 W after the last heating.
   That is below the finish threshold, so the "finished" push came while
   the machine was still drying. With sd_off_power the push waits until
   the power drops below it (the machine is really off).
2. Power watch (opt-in): a device AURUM switched on that never draws power
   is reported and switched off and on once.
3. A system clock that differs from Home Assistant's time zone (Docker
   without TZ) raises a repair issue: every time of day would be off.
"""

import sys
import types
from datetime import datetime, timedelta

import pytest

from custom_components.aurum.const import (
    MODE_NORMAL,
    SD_STATE_RUNNING,
    SD_STATE_STANDBY,
    muss_heute_entity_id,
)

SW = "switch.test_device"
PW = "sensor.test_device_power"
MH = muss_heute_entity_id("test_device")
TICK = 30
T0 = datetime(2026, 12, 19, 10, 0, 0)


def shared(now, excess=0):
    return {
        "now": now,
        "excess_for_devices": excess,
        "excess_raw_for_devices": excess,
        "grid_power_ema_asym": -excess,
        "battery_soc": 80,
        "battery_mode": MODE_NORMAL,
        "device_budget_w": None,
    }


def run(hass, mgr, start, end, power, excess=0):
    t = start
    while t < end:
        hass.states[PW] = str(power(t) if callable(power) else power)
        mgr.update(shared(t, excess))
        t += timedelta(seconds=TICK)
    return t


def pushes(hass, word):
    return [kw["message"] for svc, kw in hass.services
            if svc == "persistent_notification/create"
            and word in kw["message"]]


# ══════════════════════════════════════════════════════════════════
#  1. "Finished" at the real off
# ══════════════════════════════════════════════════════════════════


def dishwasher(make_manager, make_device, hass, **kw):
    cfg = dict(power_entity=PW, nominal_power=2000, startup_detection=True,
               sd_power_threshold=5, sd_standby_power=3, sd_finish_power=4,
               sd_finish_time=600, sd_max_runtime=10800)
    cfg.update(kw)
    mgr = make_manager([make_device(**cfg)])
    dev = mgr.devices[0]
    dev["sd_state"] = SD_STATE_RUNNING
    dev["sd_running_since"] = T0
    dev["sd_run_runtime_s"] = 0
    dev["sd_lockout_until"] = T0 + timedelta(seconds=10800)
    dev["on_since"] = T0
    dev["_runtime_tick"] = T0
    dev["managed_on"] = True
    hass.states[SW] = "on"
    return mgr, dev


def program(t):
    """60 min heating and washing, 30 min drying at 3 W, then off."""
    minutes = (t - T0).total_seconds() / 60
    if minutes < 60:
        return 1800
    if minutes < 90:
        return 3
    return 0.3


class TestFinishedAtRealOff:
    def test_default_pushes_at_the_program_finish(
            self, hass, make_manager, make_device):
        mgr, dev = dishwasher(make_manager, make_device, hass)
        run(hass, mgr, T0, T0 + timedelta(minutes=75), program)
        # 10 min below 4 W: finished while still drying.
        assert dev["sd_state"] == SD_STATE_STANDBY
        assert len(pushes(hass, "finished")) == 1

    def test_off_power_waits_for_the_real_off(
            self, hass, make_manager, make_device):
        mgr, dev = dishwasher(make_manager, make_device, hass,
                              sd_off_power=1)
        run(hass, mgr, T0, T0 + timedelta(minutes=89), program)
        # Program finished (muss_heute, standby), push still held back.
        assert dev["sd_state"] == SD_STATE_STANDBY
        assert pushes(hass, "finished") == []
        run(hass, mgr, T0 + timedelta(minutes=89),
            T0 + timedelta(minutes=92), program)
        sent = pushes(hass, "finished")
        assert len(sent) == 1
        # The runtime runs to the real off (90 min), not to the finish.
        assert "Runtime: 90 min" in sent[0]
        assert dev["sd_notify_since"] is None

    def test_off_power_also_resets_muss_heute_at_the_finish(
            self, hass, make_manager, make_device):
        mgr, dev = dishwasher(make_manager, make_device, hass,
                              sd_off_power=1)
        hass.states[MH] = "on"
        run(hass, mgr, T0, T0 + timedelta(minutes=75), program)
        assert hass.states[MH] == "off"

    def test_push_after_an_hour_at_the_latest(
            self, hass, make_manager, make_device):
        mgr, dev = dishwasher(make_manager, make_device, hass,
                              sd_off_power=1)
        # Never drops below 1 W (stays at 3 W standby).
        power = lambda t: 1800 if t < T0 + timedelta(minutes=60) else 3
        run(hass, mgr, T0, T0 + timedelta(minutes=125), power)
        assert pushes(hass, "finished") == []
        run(hass, mgr, T0 + timedelta(minutes=125),
            T0 + timedelta(minutes=132), power)
        assert len(pushes(hass, "finished")) == 1

    def test_missing_reading_is_not_off(
            self, hass, make_manager, make_device):
        mgr, dev = dishwasher(make_manager, make_device, hass,
                              sd_off_power=1)
        run(hass, mgr, T0, T0 + timedelta(minutes=75), program)
        run(hass, mgr, T0 + timedelta(minutes=75),
            T0 + timedelta(minutes=80), "unavailable")
        assert pushes(hass, "finished") == []

    def test_next_program_sends_it_first(
            self, hass, make_manager, make_device):
        mgr, dev = dishwasher(make_manager, make_device, hass,
                              sd_off_power=1, sd_detection_time=5)
        run(hass, mgr, T0, T0 + timedelta(minutes=75), program)
        assert pushes(hass, "finished") == []
        # Still at 3 W, then the next program starts at 1800 W.
        run(hass, mgr, T0 + timedelta(minutes=75),
            T0 + timedelta(minutes=77), 1800)
        msgs = [kw["message"] for svc, kw in hass.services
                if svc == "persistent_notification/create"]
        finished = [i for i, m in enumerate(msgs) if "finished" in m]
        assert len(finished) == 1
        assert finished[0] == len(msgs) - 2   # right before "detected"

    def test_without_power_sensor_nothing_is_held(
            self, hass, make_manager, make_device):
        mgr, dev = dishwasher(make_manager, make_device, hass,
                              power_entity=None, sd_off_power=1,
                              sd_max_runtime=600)
        dev["sd_lockout_until"] = T0 + timedelta(seconds=600)
        run(hass, mgr, T0, T0 + timedelta(minutes=12), 0)
        assert len(pushes(hass, "finished")) == 1

    def test_held_push_survives_a_restart(self):
        from custom_components.aurum.modules.persistence import (
            _DATETIME_FIELDS, _VALUE_FIELDS)
        assert "sd_notify_since" in _DATETIME_FIELDS
        assert {"sd_notify_runtime_s", "sd_notify_reason"} <= set(
            _VALUE_FIELDS)


# ══════════════════════════════════════════════════════════════════
#  2. Power watch
# ══════════════════════════════════════════════════════════════════


def heater(make_manager, make_device, **kw):
    cfg = dict(power_entity=PW, nominal_power=2000, power_watch=True,
               debounce_on=30, min_off_time=60, min_on_time=0)
    cfg.update(kw)
    return make_manager([make_device(**cfg)])


def offs(hass):
    return [a for a in hass.actions if a == ("OFF", SW)]


class TestPowerWatch:
    def test_no_power_pushes_and_retries_once(
            self, hass, make_manager, make_device):
        mgr = heater(make_manager, make_device)
        end = run(hass, mgr, T0, T0 + timedelta(minutes=5), 0, excess=5000)
        assert len(pushes(hass, "draws no power")) == 1
        assert len(offs(hass)) == 1
        # Switched on again after min_off_time; still nothing.
        run(hass, mgr, end, end + timedelta(minutes=10), 0, excess=5000)
        assert len(pushes(hass, "still draws no power")) == 1
        assert len(offs(hass)) == 1        # one retry per incident
        assert mgr.devices[0]["_pw_fault"] is True
        states = {}
        mgr._publish_device_states(states, 80)
        assert states["device_states"][0]["power_watch"] == "no_power"

    def test_power_within_grace_confirms_the_start(
            self, hass, make_manager, make_device):
        mgr = heater(make_manager, make_device)
        # Draws power after 60 s, then its thermostat cuts to 0 W.
        power = lambda t: 1900 if (t - T0).total_seconds() in range(
            60, 300) else 0
        run(hass, mgr, T0, T0 + timedelta(minutes=15), power, excess=5000)
        assert pushes(hass, "power") == []
        assert offs(hass) == []
        states = {}
        mgr._publish_device_states(states, 80)
        assert states["device_states"][0]["power_watch"] == "ok"

    def test_recovery_after_the_retry_closes_the_incident(
            self, hass, make_manager, make_device):
        mgr = heater(make_manager, make_device)
        end = run(hass, mgr, T0, T0 + timedelta(minutes=5), 0, excess=5000)
        run(hass, mgr, end, end + timedelta(minutes=5), 1900, excess=5000)
        dev = mgr.devices[0]
        assert dev["_pw_fault"] is False
        assert dev["_pw_incident_since"] is None
        assert pushes(hass, "still draws no power") == []

    def test_off_by_default(self, hass, make_manager, make_device):
        mgr = heater(make_manager, make_device, power_watch=False)
        run(hass, mgr, T0, T0 + timedelta(minutes=10), 0, excess=5000)
        assert pushes(hass, "power") == []
        assert offs(hass) == []

    def test_not_for_startup_detection(self, make_manager, make_device):
        mgr = heater(make_manager, make_device, startup_detection=True)
        assert mgr._pw_applies(mgr.devices[0]) is False

    def test_needs_a_power_sensor(self, make_manager, make_device):
        mgr = heater(make_manager, make_device, power_entity=None)
        assert mgr._pw_applies(mgr.devices[0]) is False

    def test_device_switched_on_by_the_user_is_not_watched(
            self, hass, make_manager, make_device):
        mgr = heater(make_manager, make_device)
        hass.states[SW] = "on"
        run(hass, mgr, T0, T0 + timedelta(minutes=10), 0, excess=5000)
        assert pushes(hass, "power") == []

    def test_threshold_is_a_quarter_of_nominal(
            self, make_manager, make_device):
        from custom_components.aurum.modules.devices import DeviceManager
        assert DeviceManager._pw_threshold_w({"nominal_power": 2000}) == 500
        assert DeviceManager._pw_threshold_w({"nominal_power": 10}) == 5


# ══════════════════════════════════════════════════════════════════
#  3. Time zone check
# ══════════════════════════════════════════════════════════════════


@pytest.fixture
def ha_clock(monkeypatch):
    """Stub homeassistant.util.dt whose now() the test sets."""
    clock = {"now": None}
    dt_mod = types.ModuleType("homeassistant.util.dt")
    dt_mod.now = lambda: clock["now"]
    util = sys.modules.get("homeassistant.util") or types.ModuleType(
        "homeassistant.util")
    monkeypatch.setitem(sys.modules, "homeassistant.util", util)
    monkeypatch.setitem(sys.modules, "homeassistant.util.dt", dt_mod)
    monkeypatch.setattr(util, "dt", dt_mod, raising=False)
    return clock


def _check(now):
    from custom_components.aurum.coordinator import AurumCoordinator
    fake = types.SimpleNamespace(
        TZ_TOLERANCE_S=AurumCoordinator.TZ_TOLERANCE_S,
        hass=types.SimpleNamespace(
            config=types.SimpleNamespace(time_zone="Europe/Berlin")))
    return AurumCoordinator._timezone_mismatch(fake, now)


class TestTimezone:
    def test_same_clock_no_issue(self, ha_clock):
        ha_clock["now"] = T0 + timedelta(seconds=20)
        assert _check(T0) is None

    def test_container_on_utc_raises_the_issue(self, ha_clock):
        # System clock on UTC, Home Assistant in Berlin (UTC+1).
        ha_clock["now"] = T0 + timedelta(hours=1)
        assert _check(T0) == {"difference": "-1:00 h",
                              "time_zone": "Europe/Berlin"}

    def test_placeholders_stable_between_cycles(self, ha_clock):
        ha_clock["now"] = T0 + timedelta(hours=1)
        first = _check(T0)
        ha_clock["now"] = T0 + timedelta(hours=1, seconds=45)
        assert _check(T0 + timedelta(seconds=30)) == first
