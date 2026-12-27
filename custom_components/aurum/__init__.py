"""
AURUM – Solar Surplus Optimizer
================================
Automatically distributes PV surplus power to household devices
based on priority, battery SOC thresholds, and available excess.

Home Assistant custom integration using DataUpdateCoordinator.
"""

import asyncio
import logging
import os

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import entity_registry as er

from .const import DOMAIN, PLATFORMS, CONF_DEVICES, VERSION
from .coordinator import AurumCoordinator
from .modules.helpers import assign_device_ids, device_id, slugify

_LOGGER = logging.getLogger(__name__)

SETUP_TIMEOUT = 30

# ── Dashboard panel ─────────────────────────────────────────────────
PANEL_URL_PATH = "aurum"            # sidebar route → /aurum
PANEL_STATIC_URL = "/aurum_frontend"
PANEL_JS = "aurum-panel.js"
_DATA_STATIC = "_frontend_static_registered"
_DATA_PANEL = "_frontend_panel_registered"


async def _async_register_frontend(hass: HomeAssistant) -> None:
    """Serve the panel JS and register the AURUM sidebar panel (once).

    The panel renders live from AURUM's own entities, so a single
    registration serves every config entry and self-adapts to devices.
    """
    from homeassistant.components import frontend

    domain_data = hass.data.setdefault(DOMAIN, {})
    root = os.path.join(os.path.dirname(__file__), "frontend")

    if not domain_data.get(_DATA_STATIC):
        # Set the flag BEFORE awaiting: concurrent entry setups would both
        # pass the check otherwise and register the path twice.
        domain_data[_DATA_STATIC] = True
        # cache_headers=True serves a long max-age — correct here because
        # module_url carries ?v={VERSION}, so releases bust the cache via
        # the URL. (False would mean heuristic caching: stale modules with
        # no reliable expiry.)
        try:
            from homeassistant.components.http import StaticPathConfig
            await hass.http.async_register_static_paths(
                [StaticPathConfig(PANEL_STATIC_URL, root, True)])
        except (ImportError, AttributeError):
            # Fallback for older HA cores without async_register_static_paths
            hass.http.register_static_path(PANEL_STATIC_URL, root, True)

    if not domain_data.get(_DATA_PANEL):
        frontend.async_register_built_in_panel(
            hass,
            component_name="custom",
            sidebar_title="AURUM",
            sidebar_icon="mdi:solar-power",
            frontend_url_path=PANEL_URL_PATH,
            require_admin=False,
            config={
                "_panel_custom": {
                    "name": "aurum-panel",
                    "embed_iframe": False,
                    "trust_external": False,
                    # Cache-bust on version change so users get the new UI.
                    "module_url": f"{PANEL_STATIC_URL}/{PANEL_JS}?v={VERSION}",
                }
            },
        )
        domain_data[_DATA_PANEL] = True


def _unregister_frontend(hass: HomeAssistant) -> None:
    """Remove the sidebar panel (static path stays; it can't be unbound)."""
    from homeassistant.components import frontend

    domain_data = hass.data.get(DOMAIN, {})
    if domain_data.get(_DATA_PANEL):
        try:
            frontend.async_remove_panel(hass, PANEL_URL_PATH)
        except Exception:  # noqa: BLE001 – best-effort cleanup
            pass
        domain_data[_DATA_PANEL] = False


async def _async_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload integration when options change."""
    await hass.config_entries.async_reload(entry.entry_id)


# Per-device switch unique_ids are aurum_{device id}_{suffix} (switch.py).
_SWITCH_SUFFIXES = ("override", "muss_heute", "disable")


def _switch_slug(unique_id: str) -> str | None:
    """Device slug of an AURUM switch unique_id, None for anything else.

    Matched against the known suffixes: splitting at the last "_" turned
    aurum_pool_muss_heute into slug "pool_muss", so every "Must run
    today" switch was removed from the registry on each setup (losing
    its name, area and hidden/disabled settings).
    """
    if not unique_id.startswith("aurum_"):
        return None
    for suffix in _SWITCH_SUFFIXES:
        tail = f"_{suffix}"
        if unique_id.endswith(tail):
            slug = unique_id[len("aurum_"):-len(tail)]
            return slug or None
    return None


async def _async_cleanup_orphaned_entities(
        hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove entity registry entries for devices no longer in config.

    Runs on every setup so stale entities from removed devices are
    cleaned up automatically – even if they were removed before the
    config-flow cleanup fix was deployed.
    """
    devices = entry.options.get(CONF_DEVICES, [])
    # Switch unique_ids carry the device id since v1.19 (the slug before,
    # which is the id every migrated device got).
    active_slugs = {device_id(d) for d in devices}

    ent_reg = er.async_get(hass)
    entries = er.async_entries_for_config_entry(ent_reg, entry.entry_id)

    removed = 0
    for entity_entry in entries:
        entity_slug = _switch_slug(entity_entry.unique_id or "")
        if entity_slug is None:
            continue
        if entity_slug not in active_slugs:
            _LOGGER.info(
                "AURUM: removing orphaned entity %s (slug '%s' not in config)",
                entity_entry.entity_id, entity_slug)
            ent_reg.async_remove(entity_entry.entity_id)
            removed += 1

    if removed:
        _LOGGER.info("AURUM: cleaned up %d orphaned entities", removed)


async def _async_heal_entity_ids(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Migrate per-device entity_ids to the deterministic aurum_{slug} scheme.

    Older versions let HA derive object_ids from the friendly name via HA's
    slugify, which transliterates umlauts differently than AURUM's slugify
    (ä→a vs ä→ae). The dashboard panel builds ids from AURUM's slug, so
    mismatched registry entries are renamed once here. Keyed on unique_id,
    which was always deterministic.
    """
    devices = entry.options.get(CONF_DEVICES, [])
    if not devices:
        return

    # unique_id -> expected entity_id, for every configured device
    expected: dict[str, str] = {}
    for dev in devices:
        slug = slugify(dev.get("name", ""))
        if not slug:
            continue
        # unique_ids use the stable id, entity_ids the current slug: after
        # a rename this moves every entity to the new name's id.
        uid = device_id(dev)
        eid = entry.entry_id
        expected[f"{eid}_{uid}"] = f"sensor.aurum_{slug}"
        expected[f"{eid}_{uid}_power"] = f"sensor.aurum_{slug}_power"
        expected[f"{eid}_{uid}_runtime"] = f"sensor.aurum_{slug}_runtime"
        expected[f"{eid}_{uid}_energy"] = f"sensor.aurum_{slug}_energy_today"
        expected[f"{eid}_{uid}_program_duration"] = (
            f"sensor.aurum_{slug}_program_duration")
        expected[f"{eid}_{uid}_active"] = f"binary_sensor.aurum_{slug}_active"
        expected[f"{eid}_{uid}_soc_threshold"] = (
            f"number.aurum_{slug}_soc_threshold")
        expected[f"{eid}_{uid}_max_price"] = f"number.aurum_{slug}_max_price"
        expected[f"{eid}_{uid}_pv_power_threshold"] = (
            f"number.aurum_{slug}_pv_power_threshold")
        expected[f"{eid}_{uid}_deadline"] = f"time.aurum_{slug}_deadline"
        for suffix in _SWITCH_SUFFIXES:
            expected[f"aurum_{uid}_{suffix}"] = (
                f"switch.aurum_{slug}_{suffix}")

    ent_reg = er.async_get(hass)
    for entity_entry in er.async_entries_for_config_entry(
            ent_reg, entry.entry_id):
        target = expected.get(entity_entry.unique_id or "")
        if not target or entity_entry.entity_id == target:
            continue
        if ent_reg.async_get(target) is not None:
            continue  # target taken — leave as-is rather than collide
        old_id = entity_entry.entity_id
        try:
            ent_reg.async_update_entity(old_id, new_entity_id=target)
            _carry_restore_state(hass, old_id, target)
            _LOGGER.info(
                "AURUM: migrated entity_id %s -> %s", old_id, target)
        except Exception as e:  # noqa: BLE001 – best-effort migration
            _LOGGER.warning(
                "AURUM: entity_id migration failed for %s: %s", old_id, e)


def _carry_restore_state(hass: HomeAssistant, old: str, new: str) -> None:
    """Move the saved last state of a renamed entity to its new id.

    RestoreEntity looks the last state up by entity_id. Without this a
    rename reset the switches, the thresholds and the deadline of the
    device to their defaults. The recorder moves history and statistics
    by itself.
    """
    try:
        from homeassistant.helpers.restore_state import async_get as rs_get
        last = rs_get(hass).last_states
        if old in last and new not in last:
            last[new] = last.pop(old)
    except Exception as e:  # noqa: BLE001 – best effort, never block setup
        _LOGGER.debug("AURUM: restore state not moved %s -> %s: %s",
                      old, new, e)


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate old config entries.

    1.1 → 1.2 (v1.19): every device gets a stable id. Existing devices
    get their current slug, the key their unique_ids and saved state
    already have, so nothing in the registry changes. From then on a
    rename keeps the id, and with it the entities and their history.
    """
    if entry.version > 1:
        # Written by a newer AURUM: refuse instead of guessing.
        return False
    if entry.version == 1 and entry.minor_version < 2:
        updates = {}
        for field, src in (("data", entry.data), ("options", entry.options)):
            devices = src.get(CONF_DEVICES)
            if devices:
                new_devices, changed = assign_device_ids(list(devices))
                if changed:
                    updates[field] = {**src, CONF_DEVICES: new_devices}
        hass.config_entries.async_update_entry(
            entry, **updates, minor_version=2)
        _LOGGER.info("AURUM: config entry migrated to 1.2 (device ids)")
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up AURUM from a config entry."""
    # Clean up entities for devices that were removed from config
    await _async_cleanup_orphaned_entities(hass, entry)
    # Heal entity_ids from older versions (HA-slugified umlauts etc.)
    await _async_heal_entity_ids(hass, entry)

    try:
        coordinator = AurumCoordinator(hass, entry)

        await asyncio.wait_for(
            coordinator.async_setup(), timeout=SETUP_TIMEOUT)

        await asyncio.wait_for(
            coordinator.async_config_entry_first_refresh(),
            timeout=SETUP_TIMEOUT)

    except asyncio.TimeoutError as err:
        # Transient: sensors may not be available yet. Let HA retry.
        raise ConfigEntryNotReady("AURUM setup timed out, will retry") from err
    except ConfigEntryNotReady:
        # Raised by async_config_entry_first_refresh on UpdateFailed – let
        # HA handle the retry instead of swallowing it into a hard failure.
        raise
    except Exception as e:
        _LOGGER.error("AURUM setup failed: %s", e)
        return False

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = {
        "coordinator": coordinator,
    }

    entry.async_on_unload(entry.add_update_listener(_async_options_updated))

    # Save the state when Home Assistant stops. HA does not unload config
    # entries on stop, so async_shutdown never ran on a restart: the state
    # file was up to 20 cycles old, and a program started in that window
    # was restored as paused and cut.
    from homeassistant.const import EVENT_HOMEASSISTANT_STOP

    async def _async_save_on_stop(_event):
        if await coordinator.async_save_state():
            _LOGGER.info("AURUM state saved on Home Assistant stop")

    entry.async_on_unload(hass.bus.async_listen_once(
        EVENT_HOMEASSISTANT_STOP, _async_save_on_stop))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Register the bundled dashboard panel (idempotent across entries/reloads).
    try:
        await _async_register_frontend(hass)
    except Exception as e:  # noqa: BLE001 – never fail setup over the panel
        _LOGGER.warning("AURUM dashboard panel registration failed: %s", e)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload AURUM config entry."""
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    await coordinator.async_shutdown()

    unload_ok = await hass.config_entries.async_unload_platforms(
        entry, PLATFORMS)

    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id)
        # Remove the sidebar panel when no AURUM entries remain.
        remaining = [
            k for k in hass.data.get(DOMAIN, {})
            if k not in (_DATA_STATIC, _DATA_PANEL)
        ]
        if not remaining:
            _unregister_frontend(hass)

    return unload_ok
