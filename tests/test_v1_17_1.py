"""Regression tests for v1.17.1 (council review, Dec 2026).

1. The orphan cleanup split switch unique_ids at the last "_", so
   aurum_<slug>_muss_heute became slug "<slug>_muss" and every "Must run
   today" switch was removed from the registry on each setup.
2. A deadline earlier than the time muss_heute was armed (dishwasher armed
   at 21:00, "ready by 07:00") counted as missed and started on grid at
   once. It now means the next 07:00.
3. The device switches were tied to the coordinator's last refresh and
   could stay 'unavailable', so AURUM read an override as OFF.
4. The switches had no device_info and mixed German/English names.
"""

import asyncio
import sys
import types
from datetime import datetime, timedelta

import pytest

from custom_components.aurum.const import muss_heute_entity_id


# ══════════════════════════════════════════════════════════════════
#  1. Orphan cleanup
# ══════════════════════════════════════════════════════════════════


class _Entry:
    def __init__(self, unique_id, entity_id):
        self.unique_id = unique_id
        self.entity_id = entity_id


class _Registry:
    def __init__(self, entries):
        self.entries = entries
        self.removed = []

    def async_remove(self, entity_id):
        self.removed.append(entity_id)


def _run_cleanup(monkeypatch, device_names, entries):
    import custom_components.aurum as aurum
    reg = _Registry(entries)
    monkeypatch.setattr(aurum.er, "async_get", lambda hass: reg, raising=False)
    monkeypatch.setattr(
        aurum.er, "async_entries_for_config_entry",
        lambda r, entry_id: list(r.entries), raising=False)
    entry = types.SimpleNamespace(
        entry_id="E1",
        options={"devices": [{"name": n} for n in device_names]})
    asyncio.run(aurum._async_cleanup_orphaned_entities(None, entry))
    return reg.removed


class TestOrphanCleanup:
    def test_switch_slug_matches_known_suffixes(self):
        from custom_components.aurum import _switch_slug
        assert _switch_slug("aurum_pool_muss_heute") == "pool"
        assert _switch_slug("aurum_pool_override") == "pool"
        assert _switch_slug("aurum_pool_disable") == "pool"
        assert _switch_slug("aurum_pool_pump_2_muss_heute") == "pool_pump_2"
        # Not a per-device switch: never a cleanup candidate.
        assert _switch_slug("E1_pool_power") is None
        assert _switch_slug("aurum_pool_something") is None
        assert _switch_slug("aurum__muss_heute") is None

    def test_active_device_switches_are_kept(self, monkeypatch):
        entries = [
            _Entry(f"aurum_pool_pump_{s}", f"switch.aurum_pool_pump_{s}")
            for s in ("override", "muss_heute", "disable")
        ]
        assert _run_cleanup(monkeypatch, ["Pool Pump"], entries) == []

    def test_removed_device_switches_are_cleaned_up(self, monkeypatch):
        entries = [
            _Entry("aurum_pool_muss_heute", "switch.aurum_pool_muss_heute"),
            _Entry("aurum_washer_muss_heute", "switch.aurum_washer_muss_heute"),
            _Entry("aurum_washer_override", "switch.aurum_washer_override"),
        ]
        removed = _run_cleanup(monkeypatch, ["Pool"], entries)
        assert removed == ["switch.aurum_washer_muss_heute",
                           "switch.aurum_washer_override"]

    def test_other_entities_are_never_touched(self, monkeypatch):
        entries = [_Entry("E1_gone_power", "sensor.aurum_gone_power"),
                   _Entry("E1_excess", "sensor.aurum_excess")]
        assert _run_cleanup(monkeypatch, [], entries) == []


# ══════════════════════════════════════════════════════════════════
#  2. Deadline before the arm time means the next day
# ══════════════════════════════════════════════════════════════════

SW = "switch.test_device"


def _shared(t):
    return {
        "now": t,
        "excess_for_devices": 0,
        "excess_raw_for_devices": 0,
        "grid_power_ema_asym": 0,
        "battery_soc": 80,
        "battery_mode": "normal",
        "device_budget_w": None,
    }


def _run(mgr, start, minutes):
    for i in range(minutes * 2):
        mgr.update(_shared(start + timedelta(seconds=30 * i)))


class TestDeadlineAfterMidnight:
    EVENING = datetime(2026, 12, 17, 21, 0, 0)

    def _dishwasher(self, hass, make_manager, make_device):
        mgr = make_manager([make_device(
            deadline="07:00", estimated_runtime=120)])
        hass.states[muss_heute_entity_id(mgr.devices[0]["slug"])] = "on"
        return mgr

    def test_armed_in_the_evening_does_not_start_on_grid(
            self, hass, make_manager, make_device):
        mgr = self._dishwasher(hass, make_manager, make_device)
        _run(mgr, self.EVENING, 10)
        assert hass.states[SW] == "off"
        assert mgr.devices[0]["force_started"] is False

    def test_starts_in_time_for_the_next_morning(
            self, hass, make_manager, make_device):
        mgr = self._dishwasher(hass, make_manager, make_device)
        mgr.update(_shared(self.EVENING))
        # 120 min runtime + 5 min buffer before 07:00: not yet at 04:50,
        # started from 04:55 on.
        mgr.update(_shared(datetime(2026, 12, 18, 4, 50, 0)))
        assert hass.states[SW] == "off"
        mgr.update(_shared(datetime(2026, 12, 18, 4, 56, 0)))
        assert hass.states[SW] == "on"
        assert mgr.devices[0]["force_started"] is True

    def test_missed_deadline_still_starts_late(
            self, hass, make_manager, make_device):
        # Armed in the morning, deadline 13:00 passed without a start
        # (e.g. the plug was offline): better late than never.
        mgr = make_manager([make_device(
            deadline="13:00", estimated_runtime=60)])
        hass.states[muss_heute_entity_id(mgr.devices[0]["slug"])] = "on"
        hass.states[SW] = "unavailable"
        _run(mgr, datetime(2026, 12, 17, 8, 0, 0), 2)
        hass.states[SW] = "off"
        mgr.update(_shared(datetime(2026, 12, 17, 14, 0, 0)))
        assert hass.states[SW] == "on"
        assert mgr.devices[0]["force_started"] is True

    def test_anchor_clears_when_muss_heute_goes_off(
            self, hass, make_manager, make_device):
        mgr = self._dishwasher(hass, make_manager, make_device)
        mgr.update(_shared(self.EVENING))
        assert mgr.devices[0]["_mh_since"] == self.EVENING
        hass.states[muss_heute_entity_id(mgr.devices[0]["slug"])] = "off"
        mgr.update(_shared(self.EVENING + timedelta(minutes=1)))
        assert mgr.devices[0]["_mh_since"] is None

    def test_anchor_survives_a_restart(self):
        from custom_components.aurum.modules.persistence import (
            _DATETIME_FIELDS)
        assert "_mh_since" in _DATETIME_FIELDS


# ══════════════════════════════════════════════════════════════════
#  3 + 4. Device switches
# ══════════════════════════════════════════════════════════════════


class _AnyAttr:
    """Stand-in enum: any attribute is its own name."""

    def __getattr__(self, name):
        return name


def _stub(name, **attrs):
    mod = sys.modules.setdefault(name, types.ModuleType(name))
    for key, val in attrs.items():
        if not hasattr(mod, key):
            setattr(mod, key, val)


@pytest.fixture
def switch_mod():
    _stub("homeassistant.const",
          EntityCategory=types.SimpleNamespace(CONFIG="config",
                                               DIAGNOSTIC="diagnostic"))
    _stub("homeassistant.helpers.restore_state",
          RestoreEntity=type("RestoreEntity", (), {}))
    _stub("homeassistant.helpers.entity_platform",
          AddEntitiesCallback=object)
    _stub("homeassistant.components.switch",
          SwitchEntity=type("SwitchEntity", (), {}))
    _stub("homeassistant.components.sensor",
          SensorEntity=type("SensorEntity", (), {}),
          SensorDeviceClass=_AnyAttr(),
          SensorStateClass=_AnyAttr())
    from custom_components.aurum import switch
    return switch


def _coordinator(lang):
    return types.SimpleNamespace(devices=types.SimpleNamespace(lang=lang))


class TestDeviceSwitches:
    def test_always_available(self, switch_mod):
        sw = switch_mod.AurumManualOverrideSwitch(
            _coordinator("en"), "pool", "Pool", "E1")
        assert sw.available is True

    def test_listed_on_the_aurum_device(self, switch_mod):
        sw = switch_mod.AurumDisableSwitch(
            _coordinator("en"), "pool", "Pool", "E1")
        assert sw._attr_device_info["identifiers"] == {("aurum", "aurum_hub")}

    def test_entity_ids_unchanged(self, switch_mod):
        for cls, suffix in (
                (switch_mod.AurumManualOverrideSwitch, "override"),
                (switch_mod.AurumMussHeuteSwitch, "muss_heute"),
                (switch_mod.AurumDisableSwitch, "disable")):
            sw = cls(_coordinator("en"), "pool", "Pool", "E1")
            assert sw.entity_id == f"switch.aurum_pool_{suffix}"
            assert sw._attr_unique_id == f"aurum_pool_{suffix}"

    @pytest.mark.parametrize("lang,expected", [
        ("en", "Pool – Must run today"),
        ("de", "Pool – Muss heute"),
        ("de-CH", "Pool – Muss heute"),
        ("fr", "Pool – Must run today"),
    ])
    def test_names_follow_the_ui_language(self, switch_mod, lang, expected):
        sw = switch_mod.AurumMussHeuteSwitch(
            _coordinator(lang), "pool", "Pool", "E1")
        assert sw._attr_name == expected
