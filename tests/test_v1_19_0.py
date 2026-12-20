"""v1.19.0: stable device id.

Before, a device was keyed by its name: unique_ids by the slug, the state
file by the name. Renaming "Pool" to "Garten" created a new set of
entities (history, thresholds, switches and today's counters gone) and
left the old ones orphaned.

Now every device has an id. Existing devices get their slug as id at the
migration, the key their unique_ids already had, so nothing changes in
the registry. A rename keeps the id: the unique_ids stay, the heal step
moves the entity_ids to the new slug (the recorder moves the history),
the restore state moves with them, and the state file is read by id.
"""

import asyncio
import json
import types
from datetime import datetime

import pytest

from custom_components.aurum.const import device_unique_ids
from custom_components.aurum.modules.devices import DeviceManager
from custom_components.aurum.modules.helpers import (
    assign_device_ids, device_id)
from custom_components.aurum.modules.persistence import (
    STATE_VERSION, PersistenceManager)


# ══════════════════════════════════════════════════════════════════
#  Ids
# ══════════════════════════════════════════════════════════════════


class TestAssignIds:
    def test_existing_devices_get_their_slug(self):
        devs, changed = assign_device_ids(
            [{"name": "Pool Pump"}, {"name": "Wärmepumpe"}])
        assert changed
        assert [d["id"] for d in devs] == ["pool_pump", "waermepumpe"]

    def test_ids_are_kept(self):
        devs, changed = assign_device_ids([{"name": "Garten", "id": "pool"}])
        assert not changed
        assert devs[0]["id"] == "pool"

    def test_new_device_does_not_take_a_renamed_devices_id(self):
        # "Pool" was renamed to "Garten" and kept id "pool". A new device
        # named "Pool" would otherwise get the same unique_ids.
        devs, _ = assign_device_ids(
            [{"name": "Garten", "id": "pool"}, {"name": "Pool"}])
        new_id = devs[1]["id"]
        assert new_id != "pool"
        assert new_id.startswith("pool_")

    def test_input_is_not_mutated(self):
        src = [{"name": "Pool"}]
        assign_device_ids(src)
        assert "id" not in src[0]

    def test_device_id_falls_back_to_the_slug(self):
        assert device_id({"name": "Pool Pump"}) == "pool_pump"
        assert device_id({"name": "Garten", "id": "pool"}) == "pool"

    def test_device_manager_carries_the_id(self, hass):
        mgr = DeviceManager(hass, {"devices": [
            {"name": "Garten", "id": "pool", "switch_entity": "switch.p"}]})
        dev = mgr.devices[0]
        assert dev["id"] == "pool"
        assert dev["slug"] == "garten"

    def test_unique_ids_of_one_device(self):
        uids = device_unique_ids("E1", "pool")
        assert "E1_pool" in uids
        assert "E1_pool_energy" in uids
        assert "aurum_pool_muss_heute" in uids
        # Exact, never a prefix match on another device.
        assert not any("pool_pump" in u for u in uids)


# ══════════════════════════════════════════════════════════════════
#  Config entry migration 1.1 → 1.2
# ══════════════════════════════════════════════════════════════════


class _Entries:
    def __init__(self):
        self.updates = []

    def async_update_entry(self, entry, **kw):
        self.updates.append(kw)
        for k, v in kw.items():
            setattr(entry, k, v)


def _migrate(entry):
    import custom_components.aurum as aurum
    hass = types.SimpleNamespace(config_entries=_Entries())
    ok = asyncio.run(aurum.async_migrate_entry(hass, entry))
    return ok, hass.config_entries.updates


class TestMigration:
    def test_devices_get_their_slug_as_id(self):
        entry = types.SimpleNamespace(
            version=1, minor_version=1, data={"devices": []},
            options={"grid": "sensor.g", "devices": [
                {"name": "Pool Pump"}, {"name": "Spülmaschine"}]})
        ok, updates = _migrate(entry)
        assert ok
        assert entry.minor_version == 2
        assert [d["id"] for d in entry.options["devices"]] == [
            "pool_pump", "spuelmaschine"]
        # The other options are kept.
        assert entry.options["grid"] == "sensor.g"

    def test_unique_ids_do_not_change(self):
        # The migrated id is the old unique_id key, so no registry entry
        # has to be rewritten (and a downgrade still finds its entities).
        entry = types.SimpleNamespace(
            version=1, minor_version=1, data={},
            options={"devices": [{"name": "Pool Pump"}]})
        _migrate(entry)
        dev = entry.options["devices"][0]
        assert device_unique_ids("E1", dev["id"]) == device_unique_ids(
            "E1", "pool_pump")

    def test_no_devices_only_bumps_the_version(self):
        entry = types.SimpleNamespace(
            version=1, minor_version=1, data={}, options={})
        ok, updates = _migrate(entry)
        assert ok and updates == [{"minor_version": 2}]

    def test_migrated_entry_is_left_alone(self):
        entry = types.SimpleNamespace(
            version=1, minor_version=2, data={},
            options={"devices": [{"name": "Garten", "id": "pool"}]})
        ok, updates = _migrate(entry)
        assert ok and updates == []

    def test_newer_major_version_is_refused(self):
        entry = types.SimpleNamespace(
            version=2, minor_version=1, data={}, options={})
        ok, _ = _migrate(entry)
        assert ok is False

    def test_config_flow_writes_minor_version_2(self):
        src = (_component() / "config_flow.py").read_text(encoding="utf-8")
        assert "MINOR_VERSION = 2" in src


def _component():
    from pathlib import Path
    return Path(__file__).resolve().parents[1] / "custom_components" / "aurum"


# ══════════════════════════════════════════════════════════════════
#  Rename: heal moves entity_ids, restore state moves along
# ══════════════════════════════════════════════════════════════════


class _RegEntry:
    def __init__(self, unique_id, entity_id):
        self.unique_id = unique_id
        self.entity_id = entity_id


class _Registry:
    def __init__(self, entries):
        self.entries = {e.entity_id: e for e in entries}
        self.removed = []

    def async_get(self, entity_id):
        return self.entries.get(entity_id)

    def async_update_entity(self, entity_id, new_entity_id=None):
        e = self.entries.pop(entity_id)
        e.entity_id = new_entity_id
        self.entries[new_entity_id] = e

    def async_remove(self, entity_id):
        self.removed.append(entity_id)
        self.entries.pop(entity_id, None)


@pytest.fixture
def registry(monkeypatch):
    import sys
    import custom_components.aurum as aurum

    def install(entries, last_states=None):
        reg = _Registry(entries)
        monkeypatch.setattr(aurum.er, "async_get", lambda hass: reg,
                            raising=False)
        monkeypatch.setattr(
            aurum.er, "async_entries_for_config_entry",
            lambda r, entry_id: list(r.entries.values()), raising=False)
        rs = types.ModuleType("homeassistant.helpers.restore_state")
        data = types.SimpleNamespace(last_states=last_states or {})
        rs.async_get = lambda hass: data
        monkeypatch.setitem(
            sys.modules, "homeassistant.helpers.restore_state", rs)
        return reg, data
    return install


def _heal(devices):
    import custom_components.aurum as aurum
    entry = types.SimpleNamespace(entry_id="E1",
                                  options={"devices": devices})
    asyncio.run(aurum._async_heal_entity_ids(object(), entry))


class TestRename:
    def _pool_entities(self):
        return [
            _RegEntry("E1_pool", "sensor.aurum_pool"),
            _RegEntry("E1_pool_energy", "sensor.aurum_pool_energy_today"),
            _RegEntry("E1_pool_max_price", "number.aurum_pool_max_price"),
            _RegEntry("E1_pool_deadline", "time.aurum_pool_deadline"),
            _RegEntry("aurum_pool_muss_heute", "switch.aurum_pool_muss_heute"),
            _RegEntry("aurum_pool_override", "switch.aurum_pool_override"),
        ]

    def test_entity_ids_follow_the_new_name(self, registry):
        reg, _ = registry(self._pool_entities())
        _heal([{"name": "Garten", "id": "pool"}])
        assert set(reg.entries) == {
            "sensor.aurum_garten", "sensor.aurum_garten_energy_today",
            "number.aurum_garten_max_price", "time.aurum_garten_deadline",
            "switch.aurum_garten_muss_heute", "switch.aurum_garten_override",
        }
        # Same registry entries, i.e. same unique_ids: history stays.
        assert reg.entries["sensor.aurum_garten"].unique_id == "E1_pool"

    def test_restore_state_moves_with_the_entity(self, registry):
        # Max price, deadline and switches are RestoreEntity values; they
        # were reset to defaults by a rename.
        last = {"number.aurum_pool_max_price": "25.0",
                "switch.aurum_pool_override": "on"}
        _, data = registry(self._pool_entities(), last)
        _heal([{"name": "Garten", "id": "pool"}])
        assert data.last_states == {
            "number.aurum_garten_max_price": "25.0",
            "switch.aurum_garten_override": "on"}

    def test_unrenamed_device_is_untouched(self, registry):
        reg, _ = registry(self._pool_entities())
        _heal([{"name": "Pool", "id": "pool"}])
        assert "sensor.aurum_pool" in reg.entries
        assert len(reg.entries) == 6

    def test_device_with_a_prefix_name_is_not_moved(self, registry):
        # "pool" and "pool_pump": the exact unique_id lookup never moves
        # the other device's entities.
        entries = self._pool_entities() + [
            _RegEntry("E1_pool_pump", "sensor.aurum_pool_pump"),
            _RegEntry("aurum_pool_pump_override",
                      "switch.aurum_pool_pump_override")]
        reg, _ = registry(entries)
        _heal([{"name": "Garten", "id": "pool"},
               {"name": "Pool Pump", "id": "pool_pump"}])
        assert "sensor.aurum_pool_pump" in reg.entries
        assert "switch.aurum_pool_pump_override" in reg.entries

    def test_renamed_switches_survive_the_orphan_cleanup(self, registry):
        import custom_components.aurum as aurum
        reg, _ = registry(self._pool_entities())
        entry = types.SimpleNamespace(
            entry_id="E1", options={"devices": [
                {"name": "Garten", "id": "pool"}]})
        asyncio.run(aurum._async_cleanup_orphaned_entities(None, entry))
        assert reg.removed == []


# ══════════════════════════════════════════════════════════════════
#  State file keyed by id
# ══════════════════════════════════════════════════════════════════


def _state(key, version, runtime_s=330):
    now = datetime.now()
    return {
        "_meta": {"saved_at": now.isoformat(),
                  "saved_date": now.strftime("%Y-%m-%d"),
                  "version": version},
        key: {"runtime_today_s": runtime_s, "energy_today_wh": 1000.0,
              "total_switches": 3, "sd_state": "", "managed_on": False,
              "force_started": False, "on_since": None, "last_on": None,
              "last_off": None},
    }


def _mgr(hass, **dev):
    base = {"name": "Garten", "id": "pool", "switch_entity": "switch.pool",
            "nominal_power": 1000, "priority": 50}
    base.update(dev)
    return DeviceManager(hass, {"devices": [base]})


def _restore(hass, tmp_path, state, mgr):
    sf = tmp_path / "state.json"
    sf.write_text(json.dumps(state))
    PersistenceManager(hass, {"state_file": str(sf)}).restore(mgr)
    return mgr.devices[0]


class TestStateFile:
    def test_saved_by_id(self, hass, tmp_path):
        sf = tmp_path / "state.json"
        mgr = _mgr(hass)
        mgr.devices[0]["runtime_today_s"] = 120
        PersistenceManager(hass, {"state_file": str(sf)}).save(mgr)
        saved = json.loads(sf.read_text())
        assert saved["_meta"]["version"] == STATE_VERSION
        assert "pool" in saved and "Garten" not in saved

    def test_rename_keeps_todays_counters(self, hass, tmp_path):
        dev = _restore(hass, tmp_path, _state("pool", STATE_VERSION),
                       _mgr(hass, name="Garten"))
        assert dev["runtime_today_s"] == 330

    def test_old_file_is_read_by_name(self, hass, tmp_path):
        dev = _restore(hass, tmp_path, _state("Pool", "1.1.0"),
                       _mgr(hass, name="Pool"))
        assert dev["runtime_today_s"] == 330

    def test_new_file_never_falls_back_to_the_name(self, hass, tmp_path):
        # Device "Pool" (new, id pool_ab12) must not get the counters of
        # the renamed device whose id is "pool".
        dev = _restore(hass, tmp_path, _state("pool", STATE_VERSION),
                       _mgr(hass, name="pool", id="pool_ab12"))
        assert dev["runtime_today_s"] == 0

    def test_version_compare_is_numeric(self):
        from custom_components.aurum.modules.persistence import _version
        assert _version("1.10.0") > _version("1.2.0")
        assert _version(None) == (0,)


# ══════════════════════════════════════════════════════════════════
#  Options flow
# ══════════════════════════════════════════════════════════════════


def _handler(devices, registry_entries=()):
    from tests.test_schedule_cheap_period import _config_flow
    cf = _config_flow()
    entry = types.SimpleNamespace(
        entry_id="E1", data={"devices": []}, options={"devices": devices})
    h = cf.AurumOptionsFlowHandler(entry)
    h.config_entry = entry
    h.hass = object()
    h.async_create_entry = lambda **kw: {"type": "create_entry", **kw}
    return h


def _dev(name, **kw):
    return {"name": name, "switch_entity": "switch.x", **kw}


class TestOptionsFlow:
    def test_rename_keeps_the_id(self):
        h = _handler([_dev("Pool", id="pool")])
        h._edit_device_name = "Pool"
        res = asyncio.run(h.async_step_edit_device(_dev("Garten")))
        assert res["type"] == "create_entry"
        assert res["data"]["devices"] == [_dev("Garten", id="pool")]

    def test_added_device_gets_an_id(self):
        h = _handler([_dev("Garten", id="pool")])
        res = asyncio.run(h.async_step_add_device(_dev("Pool")))
        new = res["data"]["devices"][1]
        assert new["name"] == "Pool"
        assert new["id"].startswith("pool_")

    def test_remove_deletes_exactly_that_devices_entities(self, monkeypatch):
        import sys
        reg = _Registry([
            _RegEntry("E1_pool", "sensor.aurum_garten"),
            _RegEntry("aurum_pool_override", "switch.aurum_garten_override"),
            _RegEntry("E1_pool_pump", "sensor.aurum_pool_pump"),
            _RegEntry("aurum_pool_pump_override",
                      "switch.aurum_pool_pump_override"),
            _RegEntry("E1_excess", "sensor.aurum_excess_power"),
        ])
        er = sys.modules["homeassistant.helpers.entity_registry"]
        monkeypatch.setattr(er, "async_get", lambda hass: reg, raising=False)
        monkeypatch.setattr(
            er, "async_entries_for_config_entry",
            lambda r, entry_id: list(r.entries.values()), raising=False)
        h = _handler([_dev("Garten", id="pool"),
                      _dev("Pool Pump", id="pool_pump")])
        asyncio.run(h.async_step_remove_device(
            {"device_to_remove": "Garten"}))
        assert sorted(reg.removed) == [
            "sensor.aurum_garten", "switch.aurum_garten_override"]
