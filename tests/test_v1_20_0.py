"""v1.20.0: AURUM learns the program duration of each machine.

Recorded are the finished programs of startup-detection devices with a
power sensor: duration, energy and the load as 15-minute means. From three
runs on a deadline uses the learned duration, if it is longer than the
configured one.
"""

import json
from datetime import datetime, timedelta

import pytest

from custom_components.aurum.const import (
    MODE_CHARGING,
    MODE_NORMAL,
    SD_STATE_RUNNING,
    SD_STATE_STANDBY,
    SD_STATE_WAITING,
    disable_entity_id,
    muss_heute_entity_id,
    override_entity_id,
)
from custom_components.aurum.modules import program_learning as pl
from custom_components.aurum.modules.persistence import PersistenceManager

SW = "switch.test_device"
PW = "sensor.test_device_power"
MH = muss_heute_entity_id("test_device")
OVR = override_entity_id("test_device")
TICK = 30
T0 = datetime(2026, 12, 27, 10, 0, 0)


def at(minutes):
    return T0 + timedelta(minutes=minutes)


def shared(now, mode=MODE_NORMAL, soc=80):
    return {
        "now": now,
        "excess_for_devices": 0,
        "excess_raw_for_devices": 0,
        "grid_power_ema_asym": 0,
        "battery_soc": soc,
        "battery_mode": mode,
        "device_budget_w": None,
    }


def machine(make_manager, make_device, hass, **kw):
    cfg = dict(power_entity=PW, nominal_power=2000, startup_detection=True,
               sd_power_threshold=5, sd_standby_power=3, sd_finish_power=4,
               sd_finish_time=600, sd_max_runtime=14400)
    cfg.update(kw)
    mgr = make_manager([make_device(**cfg)])
    hass.states[SW] = "on"
    return mgr, mgr.devices[0]


def start(dev, t=T0):
    dev["sd_state"] = SD_STATE_RUNNING
    dev["sd_running_since"] = t
    dev["sd_run_runtime_s"] = 0
    dev["sd_lockout_until"] = t + timedelta(seconds=dev["sd_max_runtime"])
    dev["on_since"] = t
    dev["_runtime_tick"] = t
    dev["managed_on"] = True


def run(hass, mgr, begin, end, power, **kw):
    t = begin
    while t < end:
        value = power((t - T0).total_seconds() / 60)
        hass.states[PW] = value if isinstance(value, str) else str(value)
        mgr.update(shared(t, **kw))
        t += timedelta(seconds=TICK)
    return t


def wash(m):
    """15 min at 2000 W, 45 min at 100 W, then standby."""
    if m <= 15:
        return 2000
    return 100 if m <= 60 else 1


def learned(minutes, wh=1000, w=(2000, 100)):
    return {"end": T0.isoformat(), "min": minutes, "wh": wh, "w": list(w)}


class TestRecording:
    def test_a_finished_program_is_learned(
            self, hass, make_manager, make_device):
        mgr, dev = machine(make_manager, make_device, hass)
        start(dev)
        run(hass, mgr, T0, at(75), wash)
        assert dev["sd_state"] == SD_STATE_STANDBY
        (r,) = dev["sd_learned_runs"]
        # Without the 10 min finish time at standby.
        assert r["min"] == 60
        assert r["wh"] == pytest.approx(575, abs=2)
        assert r["w"] == [2000, 100, 100, 100]
        assert dev["sd_learn_skip"] is None
        assert dev["sd_learn_run"] is None

    def test_a_quiet_phase_inside_counts(
            self, hass, make_manager, make_device):
        mgr, dev = machine(make_manager, make_device, hass)
        start(dev)
        run(hass, mgr, T0, at(80),
            lambda m: 1 if 30 < m <= 38 or m > 60 else 1000)
        (r,) = dev["sd_learned_runs"]
        assert r["min"] == 60
        assert r["w"][0] == 1000
        assert 400 < r["w"][2] < 600

    def test_a_short_last_block_is_left_out_of_the_shape(
            self, hass, make_manager, make_device):
        mgr, dev = machine(make_manager, make_device, hass)
        start(dev)
        run(hass, mgr, T0, at(50), lambda m: 1000 if m <= 35 else 1)
        (r,) = dev["sd_learned_runs"]
        assert r["min"] == 35
        assert r["w"] == [1000, 1000]

    def test_only_the_last_ten_are_kept(
            self, hass, make_manager, make_device):
        mgr, dev = machine(make_manager, make_device, hass)
        dev["sd_learned_runs"] = [learned(i) for i in range(20, 30)]
        start(dev)
        run(hass, mgr, T0, at(75), wash)
        assert len(dev["sd_learned_runs"]) == 10
        assert dev["sd_learned_runs"][0]["min"] == 21
        assert dev["sd_learned_runs"][-1]["min"] == 60

    def test_recorded_at_the_battery_reserve(
            self, hass, make_manager, make_device):
        mgr, dev = machine(make_manager, make_device, hass)
        start(dev)
        run(hass, mgr, T0, at(40), wash, mode=MODE_CHARGING, soc=10)
        run(hass, mgr, at(40), at(75), wash)
        (r,) = dev["sd_learned_runs"]
        assert r["min"] == 60
        assert r["w"] == [2000, 100, 100, 100]

    def test_recorded_under_manual_override(
            self, hass, make_manager, make_device):
        mgr, dev = machine(make_manager, make_device, hass)
        hass.states[OVR] = "on"
        run(hass, mgr, T0, at(75), wash)
        (r,) = dev["sd_learned_runs"]
        assert r["min"] == pytest.approx(60, abs=1)

    def test_without_a_power_sensor_nothing_is_learned(
            self, hass, make_manager, make_device):
        mgr, dev = machine(make_manager, make_device, hass,
                           power_entity=None, sd_max_runtime=3600)
        start(dev)
        run(hass, mgr, T0, at(75), wash)
        assert dev["sd_learned_runs"] == []
        assert pl.published(dev) is None

    def test_long_update_interval_is_no_gap(
            self, hass, make_manager, make_device):
        mgr = make_manager([make_device(
            power_entity=PW, startup_detection=True, sd_finish_power=4,
            sd_max_runtime=14400)], update_interval=300)
        dev = mgr.devices[0]
        hass.states[SW] = "on"
        start(dev)
        for m in range(10, 91, 10):
            hass.states[PW] = "500" if m <= 60 else "1"
            mgr.update(shared(at(m)))
        assert dev["sd_learned_runs"][0]["min"] == 60


class TestNotLearned:
    def test_max_runtime(self, hass, make_manager, make_device):
        mgr, dev = machine(make_manager, make_device, hass,
                           sd_max_runtime=3600)
        start(dev)
        run(hass, mgr, T0, at(62), lambda m: 1000)
        assert dev["sd_learned_runs"] == []
        assert dev["sd_learn_skip"] == "max_runtime"

    def test_interrupted_at_the_plug(self, hass, make_manager, make_device):
        mgr, dev = machine(make_manager, make_device, hass)
        start(dev)
        hass.states[OVR] = "on"
        run(hass, mgr, T0, at(20), wash)
        hass.states[SW] = "off"
        run(hass, mgr, at(20), at(25), lambda m: 0)
        hass.states[SW] = "on"
        run(hass, mgr, at(25), at(75), wash)
        assert dev["sd_state"] == SD_STATE_STANDBY
        assert dev["sd_learned_runs"] == []
        assert dev["sd_learn_skip"] == "interrupted"

    @pytest.mark.parametrize("off_at", [20, 63])
    def test_plug_off_before_the_finish(
            self, hass, make_manager, make_device, off_at):
        # Cut off or just done: not to be told apart, so not learned.
        mgr, dev = machine(make_manager, make_device, hass)
        start(dev)
        hass.states[OVR] = "on"
        run(hass, mgr, T0, at(off_at), wash)
        hass.states[SW] = "off"
        # Off while it ran: under the override the run stays open (the user
        # may switch it on again) until Max runtime.
        run(hass, mgr, at(off_at), at(242), lambda m: 0)
        assert dev["sd_state"] == SD_STATE_STANDBY
        assert dev["sd_learned_runs"] == []
        assert dev["sd_learn_skip"] == "interrupted"

    def test_cut_off_by_disable(self, hass, make_manager, make_device):
        mgr, dev = machine(make_manager, make_device, hass)
        start(dev)
        run(hass, mgr, T0, at(20), wash)
        hass.states[disable_entity_id("test_device")] = "on"
        run(hass, mgr, at(20), at(30),
            lambda m: 100 if hass.states[SW] == "on" else 0)
        assert hass.states[SW] == "off"
        hass.states[disable_entity_id("test_device")] = "off"
        run(hass, mgr, at(30), at(60), lambda m: 0)
        assert dev["sd_state"] == SD_STATE_STANDBY
        assert dev["sd_learned_runs"] == []
        assert dev["sd_learn_skip"] == "interrupted"

    def test_plug_slow_to_report_on_is_no_interruption(
            self, hass, make_manager, make_device):
        mgr, dev = machine(make_manager, make_device, hass)
        start(dev)
        hass.states[OVR] = "on"
        hass.states[SW] = "off"
        hass.states[PW] = "0"
        mgr.update(shared(at(0.5)))
        hass.states[SW] = "on"
        run(hass, mgr, at(1), at(75), wash)
        assert dev["sd_learned_runs"][0]["min"] == 60

    def test_missing_readings(self, hass, make_manager, make_device):
        mgr, dev = machine(make_manager, make_device, hass)
        start(dev)
        run(hass, mgr, T0, at(75),
            lambda m: "unavailable" if 20 < m < 40 else wash(m))
        assert dev["sd_state"] == SD_STATE_STANDBY
        assert dev["sd_learned_runs"] == []
        assert dev["sd_learn_skip"] == "missing_readings"

    def test_a_short_gap_is_tolerated(self, hass, make_manager, make_device):
        mgr, dev = machine(make_manager, make_device, hass)
        start(dev)
        run(hass, mgr, T0, at(75),
            lambda m: "unavailable" if 20 < m < 24 else wash(m))
        assert dev["sd_learned_runs"][0]["min"] == 60

    def test_aborted_after_a_few_minutes(
            self, hass, make_manager, make_device):
        mgr, dev = machine(make_manager, make_device, hass)
        start(dev)
        run(hass, mgr, T0, at(20), lambda m: 500 if m < 6 else 1)
        assert dev["sd_state"] == SD_STATE_STANDBY
        assert dev["sd_learned_runs"] == []
        assert dev["sd_learn_skip"] == "too_short"


class TestRealOff:
    """sd_off_power: the program lasts until the machine is really off."""

    def test_drying_counts(self, hass, make_manager, make_device):
        mgr, dev = machine(make_manager, make_device, hass, sd_off_power=1)
        start(dev)
        def power(m):
            return 1800 if m <= 60 else 3 if m <= 90 else 0.3

        run(hass, mgr, T0, at(80), power)
        assert dev["sd_learned_runs"][0]["min"] == 60
        run(hass, mgr, at(80), at(95), power)
        assert dev["sd_learned_runs"][0]["min"] == pytest.approx(90, abs=1)
        assert dev["sd_learn_open"] is None

    def test_off_at_once_adds_no_finish_time(
            self, hass, make_manager, make_device):
        mgr, dev = machine(make_manager, make_device, hass, sd_off_power=1)
        start(dev)
        run(hass, mgr, T0, at(80), lambda m: 1800 if m <= 60 else 0.3)
        assert dev["sd_learned_runs"][0]["min"] == pytest.approx(60, abs=1)

    def test_a_skipped_program_does_not_change_the_one_before(
            self, hass, make_manager, make_device):
        mgr, dev = machine(make_manager, make_device, hass, sd_off_power=1)
        dev["sd_learned_runs"] = [learned(60)]
        start(dev)
        run(hass, mgr, T0, at(45), lambda m: 500 if m < 6 else 3
            if m < 40 else 0.3)
        assert dev["sd_learned_runs"] == [learned(60)]


class TestValues:
    def test_nothing_before_three_runs(self, make_manager, make_device, hass):
        _, dev = machine(make_manager, make_device, hass)
        dev["sd_learned_runs"] = [learned(60), learned(60)]
        out = pl.published(dev)
        assert out["runs"] == 2 and out["duration_min"] is None
        assert pl.planned_runtime_min(dev) == 0

    def test_cautious_mix(self, make_manager, make_device, hass):
        _, dev = machine(make_manager, make_device, hass)
        dev["sd_learned_runs"] = [
            learned(30, 300, (1000, 100)),
            learned(60, 900, (2000, 100, 100, 100)),
            learned(62, 1000, (2200, 300, 100, 200)),
            learned(180, 1500, (1800, 200, 200, 300, 100, 50)),
        ]
        out = pl.published(dev)
        assert out["duration_min"] == 62
        assert out["planned_min"] == 72        # 62 x 1.15, rounded up
        assert out["energy_wh"] == 950
        assert out["profile_w"] == [2000, 200, 100, 200]

    def test_longer_configured_runtime_wins(
            self, make_manager, make_device, hass):
        _, dev = machine(make_manager, make_device, hass,
                         estimated_runtime=240)
        dev["sd_learned_runs"] = [learned(60)] * 3
        assert pl.planned_runtime_min(dev) == 240

    def test_regular_device_keeps_the_configured_runtime(
            self, make_manager, make_device, hass):
        mgr = make_manager([make_device(
            power_entity=PW, estimated_runtime=90)])
        dev = mgr.devices[0]
        dev["sd_learned_runs"] = [learned(300)] * 3
        assert pl.planned_runtime_min(dev) == 90


class TestDeadline:
    def waiting(self, make_manager, make_device, hass, **kw):
        # Deadline 13:00, now is 10:00 + x.
        mgr, dev = machine(make_manager, make_device, hass,
                           deadline="13:00", **kw)
        dev["sd_state"] = SD_STATE_WAITING
        dev["sd_waiting_since"] = T0
        hass.states[SW] = "off"
        hass.states[MH] = "on"
        return mgr, dev

    def started(self, mgr, dev):
        """Minute after 10:00 at which the program is started."""
        for m in range(0, 240):
            mgr.update(shared(at(m)))
            if dev["sd_state"] == SD_STATE_RUNNING:
                return m
        return None

    def test_learned_duration_without_a_configured_one(
            self, hass, make_manager, make_device):
        mgr, dev = self.waiting(make_manager, make_device, hass)
        dev["sd_learned_runs"] = [learned(100)] * 3
        # 180 - 115 (100 x 1.15) - 5 buffer
        assert self.started(mgr, dev) == 60

    def test_learned_duration_starts_earlier_than_a_short_estimate(
            self, hass, make_manager, make_device):
        mgr, dev = self.waiting(make_manager, make_device, hass,
                                estimated_runtime=60)
        assert self.started(mgr, dev) == 115
        mgr, dev = self.waiting(make_manager, make_device, hass,
                                estimated_runtime=60)
        dev["sd_learned_runs"] = [learned(100)] * 3
        assert self.started(mgr, dev) == 60

    def test_a_shorter_learned_duration_changes_nothing(
            self, hass, make_manager, make_device):
        mgr, dev = self.waiting(make_manager, make_device, hass,
                                estimated_runtime=60)
        dev["sd_learned_runs"] = [learned(30)] * 3
        assert self.started(mgr, dev) == 115

    def test_nothing_learned_nothing_configured_stays_as_it_was(
            self, hass, make_manager, make_device):
        mgr, dev = self.waiting(make_manager, make_device, hass)
        assert self.started(mgr, dev) is None

    def test_only_with_must_run_today(self, hass, make_manager, make_device):
        mgr, dev = self.waiting(make_manager, make_device, hass)
        hass.states[MH] = "off"
        dev["sd_learned_runs"] = [learned(100)] * 3
        assert self.started(mgr, dev) is None


class TestPersistence:
    def reload(self, hass, tmp_path, make_manager, make_device, mgr,
               edit=None, **kw):
        path = tmp_path / "state.json"
        pm = PersistenceManager(hass, {"state_file": str(path)})
        pm.save(mgr)
        if edit:
            state = json.loads(path.read_text())
            edit(state["test_device"])
            path.write_text(json.dumps(state))
        new, dev = machine(make_manager, make_device, hass, **kw)
        pm.restore(new)
        return new, dev

    def test_runs_survive(self, hass, tmp_path, make_manager, make_device):
        mgr, dev = machine(make_manager, make_device, hass)
        dev["sd_learned_runs"] = [learned(60)] * 3
        dev["sd_learn_skip"] = "max_runtime"
        _, dev2 = self.reload(hass, tmp_path, make_manager, make_device, mgr)
        assert dev2["sd_learned_runs"] == [learned(60)] * 3
        assert dev2["sd_learn_skip"] == "max_runtime"

    def test_restart_during_the_program(
            self, hass, tmp_path, make_manager, make_device):
        mgr, dev = machine(make_manager, make_device, hass)
        start(dev)
        run(hass, mgr, T0, at(30), wash)
        new, dev2 = self.reload(
            hass, tmp_path, make_manager, make_device, mgr)
        assert dev2["sd_learn_run"] == dev["sd_learn_run"]
        run(hass, new, at(32), at(75), wash)
        assert dev2["sd_learned_runs"][0]["min"] == 60

    def test_long_downtime_is_not_learned(
            self, hass, tmp_path, make_manager, make_device):
        mgr, dev = machine(make_manager, make_device, hass)
        start(dev)
        run(hass, mgr, T0, at(20), wash)
        new, dev2 = self.reload(
            hass, tmp_path, make_manager, make_device, mgr)
        run(hass, new, at(50), at(75), wash)
        assert dev2["sd_learned_runs"] == []
        assert dev2["sd_learn_skip"] == "missing_readings"

    @pytest.mark.parametrize("bad", [
        None, "x", 5, [None], [{}], [{"end": "x", "min": 1, "wh": 1, "w": [1]}],
        [{"end": T0.isoformat(), "min": 60, "wh": 1, "w": []}],
        [{"end": T0.isoformat(), "min": "60", "wh": 1, "w": [1]}],
        [{"end": T0.isoformat(), "min": 60, "wh": float("nan"), "w": [1]}],
    ])
    def test_damaged_runs_are_dropped(
            self, hass, tmp_path, make_manager, make_device, bad):
        mgr, _ = machine(make_manager, make_device, hass)
        new, dev = self.reload(
            hass, tmp_path, make_manager, make_device, mgr,
            edit=lambda d: d.update(sd_learned_runs=bad))
        assert dev["sd_learned_runs"] == []
        new.update(shared(T0))

    @pytest.mark.parametrize("bad", [
        "x", {}, {"start": 1}, dict(pl._new_run(1), blocks=[[1]]),
        dict(pl._new_run(1), last=None)])
    def test_damaged_open_run_is_dropped(
            self, hass, tmp_path, make_manager, make_device, bad):
        mgr, dev = machine(make_manager, make_device, hass)
        start(dev)
        new, dev2 = self.reload(
            hass, tmp_path, make_manager, make_device, mgr,
            edit=lambda d: d.update(sd_learn_run=bad))
        assert dev2["sd_learn_run"] is None
        hass.states[PW] = "500"
        new.update(shared(at(1)))

    def test_state_file_of_an_older_version(
            self, hass, tmp_path, make_manager, make_device):
        mgr, _ = machine(make_manager, make_device, hass)

        def strip(d):
            for key in [k for k in d if k.startswith("sd_learn")]:
                del d[key]

        _, dev = self.reload(hass, tmp_path, make_manager, make_device, mgr,
                             edit=strip)
        assert dev["sd_learned_runs"] == []


class TestPublished:
    def test_device_state_and_placeholder(
            self, hass, make_manager, make_device):
        from custom_components.aurum.coordinator import initial_device_states
        mgr, dev = machine(make_manager, make_device, hass)
        dev["sd_learned_runs"] = [learned(60)] * 3
        hass.states[PW] = "1"
        data = shared(T0)
        mgr.update(data)
        live = data["device_states"][0]["program_learning"]
        first = initial_device_states(mgr.devices)[0]["program_learning"]
        assert live == first
        assert live["duration_min"] == 60 and live["runs"] == 3

    def test_regular_device_has_none(self, hass, make_manager, make_device):
        mgr = make_manager([make_device(power_entity=PW)])
        assert pl.published(mgr.devices[0]) is None


class TestSensor:
    def _sensors(self, mgr):
        import asyncio
        import types
        from tests.test_v1_17_1 import _AnyAttr, _stub
        _stub("homeassistant.const", EntityCategory=types.SimpleNamespace(
            CONFIG="config", DIAGNOSTIC="diagnostic"))
        _stub("homeassistant.helpers.entity_platform",
              AddEntitiesCallback=object)
        _stub("homeassistant.components.sensor",
              SensorEntity=type("SensorEntity", (), {}),
              SensorDeviceClass=_AnyAttr(), SensorStateClass=_AnyAttr())
        from custom_components.aurum import sensor
        from custom_components.aurum.coordinator import initial_device_states
        data = shared(T0)
        coord = types.SimpleNamespace(
            data=data, device_states=initial_device_states(mgr.devices))
        out = []
        asyncio.run(sensor.async_setup_entry(
            types.SimpleNamespace(
                data={"aurum": {"E1": {"coordinator": coord}}}),
            types.SimpleNamespace(entry_id="E1", options={}, data={}),
            out.extend))
        found = [e for e in out
                 if isinstance(e, sensor.AurumProgramDurationSensor)]
        return coord, found

    def test_value_and_attributes(self, hass, make_manager, make_device):
        mgr, dev = machine(make_manager, make_device, hass)
        coord, (s,) = self._sensors(mgr)
        assert s.entity_id == "sensor.aurum_test_device_program_duration"
        assert s._attr_native_value is None
        assert s._attr_extra_state_attributes["runs"] == 0
        dev["sd_learned_runs"] = [learned(60)] * 3
        data = shared(T0)
        mgr.update(data)
        coord.device_states = data["device_states"]
        s.async_write_ha_state = lambda: None
        s._handle_coordinator_update()
        assert s._attr_native_value == 60
        assert s._attr_extra_state_attributes["planned_min"] == 69

    def test_not_created_for_a_regular_device(
            self, hass, make_manager, make_device):
        mgr = make_manager([make_device(power_entity=PW)])
        assert self._sensors(mgr)[1] == []
