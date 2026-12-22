"""v1.19.1: *Ignore battery reserve* for cheap-grid devices.

At the battery reserve (SOC at min_soc, MODE_CHARGING) AURUM switched
every device off, also a cheap-grid device inside a cheap-tariff window,
although such a run takes grid power, not battery. Reported in #25 by
@psecker (pool pump in the Spanish P3 night period).

The opt-in device option lets a cheap-grid device start and keep running
at the reserve while the price grant holds. Outside the grant, for
cheap_grid_soc below the threshold, for startup-detection devices and
without the option, the reserve shuts it off as before.
"""

from datetime import timedelta

from custom_components.aurum.const import MODE_CHARGING, disable_entity_id
from tests.conftest import FakePricing


def _mgr(make_manager, make_device, pricing=True, **dev):
    cfg = dict(name="Pool", switch_entity="switch.pool",
               price_mode="cheap_grid", ignore_low_soc=True)
    cfg.update(dev)
    mgr = make_manager([make_device(**cfg)])
    mgr.pricing = FakePricing(price_ok=pricing)
    return mgr, mgr.devices[0]


def _reserve(shared_state, soc=10):
    shared_state["battery_mode"] = MODE_CHARGING
    shared_state["battery_soc"] = soc
    return shared_state


class TestIgnoreBatteryReserve:
    def test_default_is_off(self, make_manager, make_device):
        mgr = make_manager([make_device()])
        assert mgr.devices[0]["ignore_low_soc"] is False

    def test_starts_on_cheap_price_at_the_reserve(
            self, make_manager, make_device, shared_state):
        mgr, dev = _mgr(make_manager, make_device)
        mgr.update(_reserve(shared_state))
        assert mgr.hass.states["switch.pool"] == "on"
        assert dev["_scheduling_reason"] == "cheap_grid"
        assert dev["managed_on"] is True

    def test_keeps_running_at_the_reserve(
            self, make_manager, make_device, shared_state, now):
        mgr, dev = _mgr(make_manager, make_device)
        mgr.hass.states["switch.pool"] = "on"
        dev["managed_on"] = True
        dev["on_since"] = now - timedelta(minutes=30)
        dev["_runtime_tick"] = now - timedelta(seconds=15)
        mgr.update(_reserve(shared_state))
        assert mgr.hass.states["switch.pool"] == "on"
        assert ("OFF", "switch.pool") not in mgr.hass.actions
        assert dev["runtime_today_s"] > 0

    def test_stopped_when_the_cheap_period_ends(
            self, make_manager, make_device, shared_state):
        mgr, dev = _mgr(make_manager, make_device, pricing=False)
        mgr.hass.states["switch.pool"] = "on"
        dev["managed_on"] = True
        mgr.update(_reserve(shared_state))
        assert mgr.hass.states["switch.pool"] == "off"

    def test_without_the_option_the_reserve_shuts_it_off(
            self, make_manager, make_device, shared_state):
        mgr, dev = _mgr(make_manager, make_device, ignore_low_soc=False)
        mgr.hass.states["switch.pool"] = "on"
        dev["managed_on"] = True
        mgr.update(_reserve(shared_state))
        assert mgr.hass.states["switch.pool"] == "off"

    def test_without_the_option_nothing_starts(
            self, make_manager, make_device, shared_state):
        mgr, _ = _mgr(make_manager, make_device, ignore_low_soc=False)
        mgr.update(_reserve(shared_state))
        assert mgr.hass.states["switch.pool"] == "off"
        assert mgr.hass.actions == []

    def test_soc_gated_mode_keeps_its_threshold(
            self, make_manager, make_device, shared_state):
        # cheap_grid_soc grants only at/above the device threshold, which
        # a battery at the reserve is below: the option changes nothing.
        mgr, _ = _mgr(make_manager, make_device,
                      price_mode="cheap_grid_soc", soc_threshold=20)
        mgr.update(_reserve(shared_state, soc=10))
        assert mgr.hass.states["switch.pool"] == "off"

    def test_solar_only_is_not_affected(
            self, make_manager, make_device, shared_state):
        mgr, dev = _mgr(make_manager, make_device, price_mode="solar_only")
        mgr.hass.states["switch.pool"] = "on"
        dev["managed_on"] = True
        mgr.update(_reserve(shared_state))
        assert mgr.hass.states["switch.pool"] == "off"

    def test_startup_detection_device_is_not_affected(
            self, make_manager, make_device, shared_state):
        mgr, dev = _mgr(make_manager, make_device, startup_detection=True,
                        power_entity="sensor.pool_power")
        mgr.update(_reserve(shared_state))
        assert ("ON", "switch.pool") not in mgr.hass.actions

    def test_runtime_target_stops_it(
            self, make_manager, make_device, shared_state, now):
        mgr, dev = _mgr(make_manager, make_device)
        mgr.hass.states["switch.pool"] = "on"
        dev["managed_on"] = True
        dev["on_since"] = now - timedelta(hours=2)
        mgr._runtime_target_reached = lambda d: True
        mgr.update(_reserve(shared_state))
        assert mgr.hass.states["switch.pool"] == "off"

    def test_run_condition_blocks_the_start(
            self, make_manager, make_device, shared_state):
        mgr, _ = _mgr(make_manager, make_device)
        mgr._condition_met = lambda d: False
        mgr.update(_reserve(shared_state))
        assert mgr.hass.states["switch.pool"] == "off"

    def test_min_off_time_blocks_the_start(
            self, make_manager, make_device, shared_state, now):
        mgr, dev = _mgr(make_manager, make_device, min_off_time=600)
        dev["last_off"] = now - timedelta(seconds=30)
        mgr.update(_reserve(shared_state))
        assert mgr.hass.states["switch.pool"] == "off"

    def test_disable_still_wins(
            self, make_manager, make_device, shared_state):
        mgr, dev = _mgr(make_manager, make_device)
        mgr.hass.states["switch.pool"] = "on"
        mgr.hass.states[disable_entity_id(dev["slug"])] = "on"
        mgr.update(_reserve(shared_state))
        assert mgr.hass.states["switch.pool"] == "off"

    def test_unavailable_switch_gets_no_command(
            self, make_manager, make_device, shared_state):
        mgr, _ = _mgr(make_manager, make_device)
        mgr.hass.states["switch.pool"] = "unavailable"
        mgr.update(_reserve(shared_state))
        assert mgr.hass.actions == []

    def test_other_devices_are_still_shed(
            self, make_manager, make_device, shared_state):
        mgr = make_manager([
            make_device(name="Pool", switch_entity="switch.pool",
                        price_mode="cheap_grid", ignore_low_soc=True),
            make_device(name="Heater", switch_entity="switch.heater",
                        price_mode="cheap_grid")])
        mgr.pricing = FakePricing(price_ok=True)
        mgr.hass.states["switch.heater"] = "on"
        for d in mgr.devices:
            d["managed_on"] = d["name"] == "Heater"
        mgr.update(_reserve(shared_state))
        assert mgr.hass.states["switch.pool"] == "on"
        assert mgr.hass.states["switch.heater"] == "off"

    def test_published_for_diagnostics(
            self, make_manager, make_device, shared_state):
        mgr, _ = _mgr(make_manager, make_device)
        mgr.update(_reserve(shared_state))
        states = shared_state.get("device_states") or mgr._last_states \
            if hasattr(mgr, "_last_states") else shared_state["device_states"]
        assert states[0]["ignore_low_soc"] is True


class TestConfigFlowField:
    def test_field_in_the_device_form(self):
        from tests.test_schedule_cheap_period import _config_flow
        cf = _config_flow()
        keys = {getattr(m, "schema", m)
                for m in cf._schema_add_device({}).schema}
        assert "ignore_low_soc" in keys
