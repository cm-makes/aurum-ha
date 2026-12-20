"""
AURUM – Switch Platform
========================
Auto-creates a Manual override, a Must run today and a Disable switch
per configured device. All switches are persistent via RestoreEntity.

Entity IDs are deterministic:
  switch.aurum_{slug}_override    – pauses AURUM control for the device
  switch.aurum_{slug}_muss_heute  – activates the deadline for the device
  switch.aurum_{slug}_disable     – force-off: removes the device from
                                    AURUM control and keeps it switched off
"""

import logging

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .sensor import _hub_device_info

_LOGGER = logging.getLogger(__name__)

# Switch names in the HA UI language (English fallback). The entity_ids
# stay fixed, so a language change only renames what the user sees.
_SWITCH_NAMES = {
    "override": {"en": "Manual override", "de": "Manuell übersteuern"},
    "muss_heute": {"en": "Must run today", "de": "Muss heute"},
    "disable": {"en": "Disable", "de": "Deaktivieren"},
}


def _switch_name(suffix: str, lang: str) -> str:
    """Localized switch name; English for any language without one."""
    names = _SWITCH_NAMES[suffix]
    return names.get((lang or "en").split("-")[0], names["en"])


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up AURUM override switches for each configured device."""
    coordinator = hass.data[DOMAIN][config_entry.entry_id]["coordinator"]
    entry_id = config_entry.entry_id
    entities: list = []
    for dev in coordinator.devices.devices:
        slug = dev["slug"]
        name = dev["name"]
        uid = dev["id"]
        for cls in (AurumManualOverrideSwitch, AurumMussHeuteSwitch,
                    AurumDisableSwitch):
            entities.append(cls(coordinator, slug, name, entry_id, uid=uid))
    async_add_entities(entities)


# ══════════════════════════════════════════════════════════════════
#  BASE CLASS
# ══════════════════════════════════════════════════════════════════

class _AurumBaseSwitch(CoordinatorEntity, RestoreEntity, SwitchEntity):
    """Base class for AURUM device control switches."""

    _attr_should_poll = False

    def __init__(self, coordinator, slug: str, device_name: str,
                 suffix: str, icon: str, entry_id: str | None = None,
                 uid: str | None = None) -> None:
        """Initialize switch."""
        super().__init__(coordinator)
        self._slug = slug
        self._device_name = device_name
        self._attr_is_on = False
        # The device id is stable across renames (v1.19); the entity_id
        # follows the slug and is renamed on start by the heal step.
        self._attr_unique_id = f"aurum_{uid or slug}_{suffix}"
        lang = getattr(getattr(coordinator, "devices", None), "lang", "en")
        self._attr_name = f"{device_name} – {_switch_name(suffix, lang)}"
        self._attr_icon = icon
        self._attr_entity_category = EntityCategory.CONFIG
        # Listed on the AURUM device page next to the other entities.
        if entry_id is not None:
            self._attr_device_info = _hub_device_info(entry_id)
        # Force deterministic entity_id so devices.py can derive it
        self.entity_id = f"switch.aurum_{slug}_{suffix}"

    async def async_added_to_hass(self) -> None:
        """Restore previous state after HA restart."""
        await super().async_added_to_hass()
        last_state = await self.async_get_last_state()
        if last_state is not None:
            self._attr_is_on = last_state.state == "on"
            _LOGGER.debug(
                "AURUM switch %s restored: %s",
                self.entity_id,
                "on" if self._attr_is_on else "off",
            )
        # Always write state so HA sees the correct value immediately
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        """Always available: the state is the user's own input.

        CoordinatorEntity ties availability to the last refresh. A switch
        turned on right after a failed refresh was written as
        'unavailable', and no later refresh rewrote it (the update hook
        below is a no-op), so AURUM read an override as OFF and kept
        controlling the device.
        """
        return True

    def _handle_coordinator_update(self) -> None:
        """No-op: switch state is self-managed, not derived from coordinator."""

    async def async_turn_on(self, **kwargs) -> None:
        """Turn the switch on."""
        self._attr_is_on = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs) -> None:
        """Turn the switch off."""
        self._attr_is_on = False
        self.async_write_ha_state()


# ══════════════════════════════════════════════════════════════════
#  MANUAL OVERRIDE SWITCH
# ══════════════════════════════════════════════════════════════════

class AurumManualOverrideSwitch(_AurumBaseSwitch):
    """Switch that pauses AURUM control for a device.

    When ON, AURUM will not touch the device in any cycle.
    The device can then be controlled manually via its own switch.
    """

    def __init__(self, coordinator, slug: str, device_name: str,
                 entry_id: str | None = None,
                 uid: str | None = None) -> None:
        """Initialize manual override switch."""
        super().__init__(
            coordinator=coordinator,
            slug=slug,
            device_name=device_name,
            suffix="override",
            icon="mdi:account-lock-open",
            entry_id=entry_id,
            uid=uid,
        )


# ══════════════════════════════════════════════════════════════════
#  MUST RUN TODAY SWITCH
# ══════════════════════════════════════════════════════════════════

class AurumMussHeuteSwitch(_AurumBaseSwitch):
    """Switch that tells AURUM this device must run today.

    When ON, the configured deadline becomes active. If the device
    has not finished by the deadline, AURUM will force-start it
    even without solar surplus (grid power).

    Auto-resets to OFF after the program completes (handled by
    DeviceManager._reset_muss_heute via hass.services.call).
    """

    def __init__(self, coordinator, slug: str, device_name: str,
                 entry_id: str | None = None,
                 uid: str | None = None) -> None:
        """Initialize must-run-today switch."""
        super().__init__(
            coordinator=coordinator,
            slug=slug,
            device_name=device_name,
            suffix="muss_heute",
            icon="mdi:calendar-check",
            entry_id=entry_id,
            uid=uid,
        )


# ══════════════════════════════════════════════════════════════════
#  DISABLE (FORCE-OFF) SWITCH
# ══════════════════════════════════════════════════════════════════

class AurumDisableSwitch(_AurumBaseSwitch):
    """Switch that removes a device from AURUM control and forces it off.

    When ON, AURUM ignores PV surplus, deadline and manual override for
    this device and keeps it switched off every cycle. Use it to take a
    device out of automation temporarily without deleting its config.
    """

    def __init__(self, coordinator, slug: str, device_name: str,
                 entry_id: str | None = None,
                 uid: str | None = None) -> None:
        """Initialize disable switch."""
        super().__init__(
            coordinator=coordinator,
            slug=slug,
            device_name=device_name,
            suffix="disable",
            icon="mdi:power-off",
            entry_id=entry_id,
            uid=uid,
        )
