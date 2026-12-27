"""
AURUM – Sensor Platform
========================
Creates sensors for:
- Global: excess power, battery mode, cycle counter, energy total
- Per device: status, power, runtime, energy today
"""

from homeassistant.components.sensor import (
    SensorEntity,
    SensorDeviceClass,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    DOMAIN,
    VERSION,
    PRICE_MODE_CHEAP_GRID,
    PRICE_MODE_CHEAP_GRID_SOC,
)
from .modules.advisor import DECISION_OPTIONS


class _AttrAvailabilityMixin:
    """Restore _attr_available-based availability for CoordinatorEntity.

    CoordinatorEntity.available only reflects coordinator.last_update_success
    and ignores _attr_available, so subclasses that toggle _attr_available to
    signal a missing underlying value would otherwise stay 'available' and
    report state 'unknown' instead of 'unavailable'. Placing this mixin first
    in the MRO makes its available combine both signals.
    """

    @property
    def available(self):
        return super().available and getattr(self, "_attr_available", True)


def _inputs_ok(data, *keys):
    """True unless one of the hub inputs has failed (energy.py health).
    Mirror sensors go unavailable then instead of showing a held or
    substituted value that looks live."""
    health = data.get("input_health") or {}
    return all(health.get(key, "ok") == "ok" for key in keys)


def _device_icon(name: str) -> str:
    """Guess icon from device name."""
    lower = name.lower()
    icons = {
        "wash": "mdi:washing-machine",
        "wasch": "mdi:washing-machine",
        "dish": "mdi:dishwasher",
        "spül": "mdi:dishwasher",
        "heat": "mdi:radiator",
        "heiz": "mdi:radiator",
        "pool": "mdi:pool",
        "charger": "mdi:ev-station",
        "lade": "mdi:ev-station",
    }
    for key, icon in icons.items():
        if key in lower:
            return icon
    return "mdi:power-plug"


# Every AURUM entity sets a fixed entity_id: the dashboard panel, devices.py
# and the docs rely on these ids. HA uses it when it registers an entity
# (existing ids stay as they are), and HA 2026.11's "Recreate entity IDs"
# keeps it unless the entity has a name of its own. Renaming the device gives
# every entity one, so the panel looks up the hub entities by unique_id.
def _hub_device_info(entry_id):
    """Return device info for the AURUM hub."""
    # Keyword form works both where DeviceInfo is a TypedDict (< 2026.11)
    # and where it is a dataclass (>= 2026.11, dict access deprecated).
    return DeviceInfo(
        identifiers={(DOMAIN, "aurum_hub")},
        name="AURUM",
        manufacturer="AURUM Community",
        model="Solar Surplus Optimizer",
        sw_version=VERSION,
    )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up AURUM sensors."""
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]

    entities = [
        AurumExcessSensor(coordinator, entry),
        AurumBatteryModeSensor(coordinator, entry),
        AurumCycleSensor(coordinator, entry),
        AurumGridPowerSensor(coordinator, entry),
        AurumPVPowerSensor(coordinator, entry),
        AurumBatterySOCSensor(coordinator, entry),
        AurumBatteryChargeSensor(coordinator, entry),
        AurumBatteryDischargeSensor(coordinator, entry),
        AurumHouseConsumptionSensor(coordinator, entry),
        AurumForecastRemainingSensor(coordinator, entry),
        AurumBudgetWSensor(coordinator, entry),
        AurumSafetyFactorSensor(coordinator, entry),
        AurumElectricityPriceSensor(coordinator, entry),
        AurumAdvisorSensor(coordinator, entry),
    ]

    for dev_state in coordinator.device_states:
        entities.append(
            AurumDeviceStatusSensor(coordinator, entry, dev_state))
        entities.append(
            AurumDevicePowerSensor(coordinator, entry, dev_state))
        entities.append(
            AurumDeviceRuntimeSensor(coordinator, entry, dev_state))
        entities.append(
            AurumDeviceEnergySensor(coordinator, entry, dev_state))
        if dev_state.get("program_learning") is not None:
            entities.append(
                AurumProgramDurationSensor(coordinator, entry, dev_state))

    entities.append(AurumDeviceEnergyTotalSensor(coordinator, entry))

    async_add_entities(entities)


class AurumExcessSensor(
        _AttrAvailabilityMixin, CoordinatorEntity, SensorEntity):
    """Sensor showing available excess power (unavailable while AURUM
    cannot see the surplus)."""

    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "W"
    _attr_icon = "mdi:solar-power"

    def __init__(self, coordinator, entry):
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_excess"
        self._attr_name = "AURUM Excess Power"
        self.entity_id = "sensor.aurum_excess_power"
        self._attr_device_info = _hub_device_info(entry.entry_id)

    @callback
    def _handle_coordinator_update(self):
        data = self.coordinator.data or {}
        self._attr_available = not data.get("surplus_blind", False)
        self._attr_native_value = (
            data.get("excess", 0) if self._attr_available else None)
        self.async_write_ha_state()


class AurumBatteryModeSensor(CoordinatorEntity, SensorEntity):
    """Sensor showing current battery mode."""

    _attr_icon = "mdi:battery-charging"

    def __init__(self, coordinator, entry):
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_battery_mode"
        self._attr_name = "AURUM Battery Mode"
        self.entity_id = "sensor.aurum_battery_mode"
        self._attr_device_info = _hub_device_info(entry.entry_id)

    @callback
    def _handle_coordinator_update(self):
        data = self.coordinator.data or {}
        self._attr_native_value = data.get("battery_mode", "unknown")
        self.async_write_ha_state()


class AurumAdvisorSensor(CoordinatorEntity, SensorEntity):
    """Current-decision advisor: what AURUM is doing right now and why.

    State is a stable decision *code* (localised via translation_key). The
    structured breakdown – battery mode, surplus, price context and a
    per-device reason list – rides in the attributes for a dashboard card
    to render. See modules/advisor.py for the code vocabulary.
    """

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = DECISION_OPTIONS
    _attr_translation_key = "advisor_decision"
    _attr_icon = "mdi:lightbulb-on-outline"

    def __init__(self, coordinator, entry):
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_advisor"
        self._attr_name = "AURUM Current Decision"
        self._attr_device_info = _hub_device_info(entry.entry_id)
        # Deterministic entity_id so dashboards/docs can rely on it.
        self.entity_id = "sensor.aurum_current_decision"

    @callback
    def _handle_coordinator_update(self):
        data = (self.coordinator.data or {}).get("advisor", {}) or {}
        self._attr_native_value = data.get("decision", "unknown")
        self._attr_extra_state_attributes = {
            k: v for k, v in data.items() if k != "decision"
        }
        self.async_write_ha_state()


class AurumCycleSensor(CoordinatorEntity, SensorEntity):
    """Diagnostic: cycle counter."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:counter"

    def __init__(self, coordinator, entry):
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_cycle"
        self._attr_name = "AURUM Cycle"
        self.entity_id = "sensor.aurum_cycle"
        self._attr_device_info = _hub_device_info(entry.entry_id)

    @callback
    def _handle_coordinator_update(self):
        data = self.coordinator.data or {}
        self._attr_native_value = data.get("cycle", 0)
        self.async_write_ha_state()


class AurumDeviceStatusSensor(CoordinatorEntity, SensorEntity):
    """Per-device status sensor."""

    def __init__(self, coordinator, entry, dev_state):
        super().__init__(coordinator)
        slug = dev_state["slug"]
        uid = dev_state["id"]  # stable across renames
        self._dev_name = dev_state["name"]
        self._attr_unique_id = f"{entry.entry_id}_{uid}"
        self._attr_name = f"AURUM {self._dev_name}"
        self._attr_icon = _device_icon(self._dev_name)
        self._attr_device_info = _hub_device_info(entry.entry_id)
        # Force deterministic entity_id from AURUM's own slug. Without this
        # HA derives the object_id from the name via ITS slugify, which
        # transliterates umlauts differently (ä→a vs AURUM's ä→ae), breaking
        # the id contract the dashboard panel and docs rely on.
        self.entity_id = f"sensor.aurum_{slug}"

    @callback
    def _handle_coordinator_update(self):
        data = self.coordinator.data or {}
        for ds in (self.coordinator.device_states or []):
            if ds["name"] == self._dev_name:
                self._attr_native_value = ds.get("state", "off")
                attrs = {
                    "scheduling_reason": ds.get("scheduling_reason"),
                }
                if ds.get("power_watch"):
                    attrs["power_watch"] = ds["power_watch"]
                # Add pricing info for price-aware devices
                if ds.get("price_mode") in (
                        PRICE_MODE_CHEAP_GRID, PRICE_MODE_CHEAP_GRID_SOC):
                    attrs["price_mode"] = ds.get("price_mode")
                    attrs["cheap_period"] = data.get("cheap_period", False)
                    starts_in = data.get("cheap_period_starts_in_min")
                    attrs["cheap_period_starts_in_min"] = starts_in
                    attrs["current_price"] = data.get("current_price")
                    attrs["max_price"] = ds.get("max_price", 0)
                self._attr_extra_state_attributes = attrs
                self.async_write_ha_state()
                return
        self._attr_native_value = "unknown"
        self.async_write_ha_state()


class AurumDevicePowerSensor(CoordinatorEntity, SensorEntity):
    """Per-device power sensor."""

    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "W"

    def __init__(self, coordinator, entry, dev_state):
        super().__init__(coordinator)
        slug = dev_state["slug"]
        uid = dev_state["id"]  # stable across renames
        self._dev_name = dev_state["name"]
        self._attr_unique_id = f"{entry.entry_id}_{uid}_power"
        self._attr_name = f"AURUM {self._dev_name} Power"
        self._attr_icon = "mdi:flash"
        self._attr_device_info = _hub_device_info(entry.entry_id)
        # Deterministic id (see AurumDeviceStatusSensor)
        self.entity_id = f"sensor.aurum_{slug}_power"

    @callback
    def _handle_coordinator_update(self):
        for ds in (self.coordinator.device_states or []):
            if ds["name"] == self._dev_name:
                self._attr_native_value = ds.get("power", 0)
                self.async_write_ha_state()
                return
        self._attr_native_value = 0
        self.async_write_ha_state()


class AurumDeviceRuntimeSensor(CoordinatorEntity, SensorEntity):
    """Per-device runtime today sensor (minutes)."""

    _attr_native_unit_of_measurement = "min"
    _attr_icon = "mdi:timer-outline"

    def __init__(self, coordinator, entry, dev_state):
        super().__init__(coordinator)
        slug = dev_state["slug"]
        uid = dev_state["id"]  # stable across renames
        self._dev_name = dev_state["name"]
        self._attr_unique_id = f"{entry.entry_id}_{uid}_runtime"
        self._attr_name = f"AURUM {self._dev_name} Runtime"
        self._attr_device_info = _hub_device_info(entry.entry_id)
        # Deterministic id (see AurumDeviceStatusSensor)
        self.entity_id = f"sensor.aurum_{slug}_runtime"

    @callback
    def _handle_coordinator_update(self):
        for ds in (self.coordinator.device_states or []):
            if ds["name"] == self._dev_name:
                secs = ds.get("runtime_today_s", 0)
                self._attr_native_value = round(secs / 60, 1)
                self.async_write_ha_state()
                return
        self._attr_native_value = 0
        self.async_write_ha_state()


class AurumDeviceEnergySensor(CoordinatorEntity, SensorEntity):
    """Per-device energy consumed today (Wh)."""

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = "Wh"
    _attr_icon = "mdi:lightning-bolt"
    _attr_suggested_display_precision = 0

    def __init__(self, coordinator, entry, dev_state):
        super().__init__(coordinator)
        slug = dev_state["slug"]
        uid = dev_state["id"]  # stable across renames
        self._dev_name = dev_state["name"]
        self._attr_unique_id = f"{entry.entry_id}_{uid}_energy"
        self._attr_name = f"AURUM {self._dev_name} Energy Today"
        self._attr_device_info = _hub_device_info(entry.entry_id)
        # Deterministic id (see AurumDeviceStatusSensor)
        self.entity_id = f"sensor.aurum_{slug}_energy_today"

    @callback
    def _handle_coordinator_update(self):
        for ds in (self.coordinator.device_states or []):
            if ds["name"] == self._dev_name:
                self._attr_native_value = round(
                    ds.get("energy_today_wh", 0), 1)
                self.async_write_ha_state()
                return
        self._attr_native_value = 0
        self.async_write_ha_state()


class AurumProgramDurationSensor(CoordinatorEntity, SensorEntity):
    """Learned program duration of a machine under startup detection.

    Unknown until enough programs were learned; the attributes show the
    progress and why the last program was not learned.
    """

    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = "min"
    _attr_icon = "mdi:school-outline"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_suggested_display_precision = 0
    _unrecorded_attributes = frozenset({"profile_w"})

    def __init__(self, coordinator, entry, dev_state):
        super().__init__(coordinator)
        slug = dev_state["slug"]
        uid = dev_state["id"]  # stable across renames
        self._dev_name = dev_state["name"]
        self._attr_unique_id = f"{entry.entry_id}_{uid}_program_duration"
        self._attr_name = f"AURUM {self._dev_name} Program Duration"
        self._attr_device_info = _hub_device_info(entry.entry_id)
        # Deterministic id (see AurumDeviceStatusSensor)
        self.entity_id = f"sensor.aurum_{slug}_program_duration"
        self._apply(dev_state)

    def _apply(self, dev_state):
        learned = dict(dev_state.get("program_learning") or {})
        self._attr_native_value = learned.pop("duration_min", None)
        self._attr_extra_state_attributes = learned

    @callback
    def _handle_coordinator_update(self):
        for ds in (self.coordinator.device_states or []):
            if ds["name"] == self._dev_name:
                self._apply(ds)
                break
        self.async_write_ha_state()


class AurumDeviceEnergyTotalSensor(CoordinatorEntity, SensorEntity):
    """Total energy consumed by all AURUM-managed devices today (Wh)."""

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = "Wh"
    _attr_icon = "mdi:sigma"
    _attr_suggested_display_precision = 0

    def __init__(self, coordinator, entry):
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_energy_total"
        self._attr_name = "AURUM Energy Today"
        self.entity_id = "sensor.aurum_energy_today"
        self._attr_device_info = _hub_device_info(entry.entry_id)

    @callback
    def _handle_coordinator_update(self):
        total = sum(
            ds.get("energy_today_wh", 0)
            for ds in (self.coordinator.device_states or []))
        self._attr_native_value = round(total, 1)
        self.async_write_ha_state()


# ══════════════════════════════════════════════════════════════════
#  ENERGY OVERVIEW SENSORS
# ══════════════════════════════════════════════════════════════════


class AurumGridPowerSensor(
        _AttrAvailabilityMixin, CoordinatorEntity, SensorEntity):
    """Current grid power (positive = import, negative = export)."""

    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "W"
    _attr_icon = "mdi:transmission-tower"

    def __init__(self, coordinator, entry):
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_grid_power"
        self._attr_name = "AURUM Grid Power"
        self.entity_id = "sensor.aurum_grid_power"
        self._attr_device_info = _hub_device_info(entry.entry_id)

    @callback
    def _handle_coordinator_update(self):
        data = self.coordinator.data or {}
        self._attr_available = _inputs_ok(data, "grid")
        self._attr_native_value = (
            data.get("grid_power_raw", 0) if self._attr_available else None)
        self.async_write_ha_state()


class AurumPVPowerSensor(
        _AttrAvailabilityMixin, CoordinatorEntity, SensorEntity):
    """Current PV production."""

    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "W"
    _attr_icon = "mdi:solar-panel-large"

    def __init__(self, coordinator, entry):
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_pv_power"
        self._attr_name = "AURUM PV Power"
        self.entity_id = "sensor.aurum_pv_power"
        self._attr_device_info = _hub_device_info(entry.entry_id)

    @callback
    def _handle_coordinator_update(self):
        data = self.coordinator.data or {}
        self._attr_available = _inputs_ok(data, "pv")
        self._attr_native_value = (
            data.get("pv_power", 0) if self._attr_available else None)
        self.async_write_ha_state()


class AurumBatterySOCSensor(
        _AttrAvailabilityMixin, CoordinatorEntity, SensorEntity):
    """Current battery state of charge."""

    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "%"
    _attr_icon = "mdi:battery"

    def __init__(self, coordinator, entry):
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_battery_soc"
        self._attr_name = "AURUM Battery SOC"
        self.entity_id = "sensor.aurum_battery_soc"
        self._attr_device_info = _hub_device_info(entry.entry_id)

    @callback
    def _handle_coordinator_update(self):
        data = self.coordinator.data or {}
        soc = data.get("battery_soc")
        # None/-1 means no battery configured or not yet available
        if soc is not None and soc >= 0:
            self._attr_available = True
            self._attr_native_value = round(soc, 1)
        else:
            self._attr_available = False
            self._attr_native_value = None
        self.async_write_ha_state()


class AurumBatteryChargeSensor(
        _AttrAvailabilityMixin, CoordinatorEntity, SensorEntity):
    """Power flowing into the battery."""

    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "W"
    _attr_icon = "mdi:battery-charging"

    def __init__(self, coordinator, entry):
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_battery_charge"
        self._attr_name = "AURUM Battery Charge"
        self.entity_id = "sensor.aurum_battery_charge"
        self._attr_device_info = _hub_device_info(entry.entry_id)

    @callback
    def _handle_coordinator_update(self):
        data = self.coordinator.data or {}
        self._attr_available = _inputs_ok(data, "battery_charge")
        self._attr_native_value = (
            data.get("battery_charge_w", 0)
            if self._attr_available else None)
        self.async_write_ha_state()


class AurumBatteryDischargeSensor(
        _AttrAvailabilityMixin, CoordinatorEntity, SensorEntity):
    """Power flowing out of the battery."""

    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "W"
    _attr_icon = "mdi:battery-arrow-down"

    def __init__(self, coordinator, entry):
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_battery_discharge"
        self._attr_name = "AURUM Battery Discharge"
        self.entity_id = "sensor.aurum_battery_discharge"
        self._attr_device_info = _hub_device_info(entry.entry_id)

    @callback
    def _handle_coordinator_update(self):
        data = self.coordinator.data or {}
        self._attr_available = _inputs_ok(data, "battery_discharge")
        self._attr_native_value = (
            data.get("battery_discharge_w", 0)
            if self._attr_available else None)
        self.async_write_ha_state()


# ══════════════════════════════════════════════════════════════════
#  BUDGET SENSORS  (only active when pv_forecast_entity configured)
# ══════════════════════════════════════════════════════════════════


class AurumForecastRemainingSensor(
        _AttrAvailabilityMixin, CoordinatorEntity, SensorEntity):
    """Remaining PV forecast for today in kWh."""

    # ENERGY_STORAGE (not ENERGY) pairs validly with MEASUREMENT for a
    # point-in-time, decreasing "remaining" kWh quantity. ENERGY only permits
    # TOTAL / TOTAL_INCREASING and would log a validation warning.
    _attr_device_class = SensorDeviceClass.ENERGY_STORAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "kWh"
    _attr_icon = "mdi:solar-power-variant-outline"

    def __init__(self, coordinator, entry):
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_forecast_remaining"
        self._attr_name = "AURUM Forecast Remaining"
        self.entity_id = "sensor.aurum_forecast_remaining"
        self._attr_device_info = _hub_device_info(entry.entry_id)

    @callback
    def _handle_coordinator_update(self):
        data = self.coordinator.data or {}
        kwh = data.get("pv_forecast_remaining_kwh")
        if kwh is not None:
            self._attr_available = True
            self._attr_native_value = round(float(kwh), 2)
        else:
            self._attr_available = False
            self._attr_native_value = None
        self.async_write_ha_state()


class AurumBudgetWSensor(CoordinatorEntity, SensorEntity):
    """Available device budget in W (None = no restriction).

    When no budget cap is active the sensor shows '–' instead of
    'unavailable' / 'unknown'. The numeric value is exposed via the
    extra state attribute 'budget_w' for automations.
    """

    _attr_icon = "mdi:cash-clock"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_available = True

    def __init__(self, coordinator, entry):
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_budget_w"
        self._attr_name = "AURUM Budget"
        self.entity_id = "sensor.aurum_budget"
        self._attr_device_info = _hub_device_info(entry.entry_id)
        self._budget_w = None  # numeric value, None = unlimited

    @property
    def state(self):
        """Return '–' when unlimited, watt value as string when capped."""
        if self._budget_w is None:
            return "–"
        return str(int(self._budget_w))

    @property
    def unit_of_measurement(self):
        """Only show unit when a numeric cap is active."""
        return "W" if self._budget_w is not None else None

    @property
    def extra_state_attributes(self):
        """Expose numeric budget_w for automations (None = unlimited)."""
        return {"budget_w": self._budget_w}

    @callback
    def _handle_coordinator_update(self):
        data = self.coordinator.data or {}
        budget = data.get("device_budget_w")
        self._budget_w = round(float(budget), 0) if budget is not None else None
        self.async_write_ha_state()


class AurumSafetyFactorSensor(
        _AttrAvailabilityMixin, CoordinatorEntity, SensorEntity):
    """Adaptive safety factor for PV forecast correction."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "%"
    _attr_icon = "mdi:shield-check"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator, entry):
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_safety_factor"
        self._attr_name = "AURUM Safety Factor"
        self.entity_id = "sensor.aurum_safety_factor"
        self._attr_device_info = _hub_device_info(entry.entry_id)

    @callback
    def _handle_coordinator_update(self):
        data = self.coordinator.data or {}
        sf = data.get("safety_factor")
        if sf is not None:
            self._attr_available = True
            self._attr_native_value = round(float(sf) * 100, 1)
        else:
            self._attr_available = False
            self._attr_native_value = None
        self.async_write_ha_state()


class AurumElectricityPriceSensor(
        _AttrAvailabilityMixin, CoordinatorEntity, SensorEntity):
    """Current electricity price from configured price entity."""

    # No device_class: a price *rate* (ct/kWh) is not SensorDeviceClass.MONETARY,
    # which expects an ISO currency unit and rejects ct/kWh.
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "ct/kWh"
    _attr_icon = "mdi:cash"

    def __init__(self, coordinator, entry):
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_electricity_price"
        self._attr_name = "AURUM Electricity Price"
        self.entity_id = "sensor.aurum_electricity_price"
        self._attr_device_info = _hub_device_info(entry.entry_id)

    @callback
    def _handle_coordinator_update(self):
        data = self.coordinator.data or {}
        if not data.get("price_active"):
            self._attr_available = False
            self._attr_native_value = None
        else:
            price = data.get("current_price")
            if price is not None:
                self._attr_available = True
                self._attr_native_value = round(float(price), 2)
            else:
                self._attr_available = False
                self._attr_native_value = None
        self._attr_extra_state_attributes = {
            "price_level": data.get("price_level"),
            "cheap_period": data.get("cheap_period", False),
            "cheap_period_starts_in_min": data.get(
                "cheap_period_starts_in_min"),
        }
        self.async_write_ha_state()


class AurumHouseConsumptionSensor(
        _AttrAvailabilityMixin, CoordinatorEntity, SensorEntity):
    """Calculated house consumption = PV + grid + battery_net."""

    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "W"
    _attr_icon = "mdi:home-lightning-bolt"

    def __init__(self, coordinator, entry):
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_house_consumption"
        self._attr_name = "AURUM House Consumption"
        self.entity_id = "sensor.aurum_house_consumption"
        self._attr_device_info = _hub_device_info(entry.entry_id)

    @callback
    def _handle_coordinator_update(self):
        data = self.coordinator.data or {}
        # An unavailable PV reading counts as 0 W, which is right while
        # the inverter sleeps at night. A frozen PV value (only happens
        # above 0 W) or a PV outage while the grid exports means PV is
        # producing unseen: then the sum would be wrong.
        pv_health = (data.get("input_health") or {}).get("pv", "ok")
        pv_unseen = pv_health == "stale" or (
            pv_health == "unavailable"
            and (data.get("grid_power_raw") or 0) < 0)
        self._attr_available = not pv_unseen and _inputs_ok(
            data, "grid", "battery_charge", "battery_discharge")
        if not self._attr_available:
            self._attr_native_value = None
            self.async_write_ha_state()
            return
        pv = data.get("pv_power", 0)
        grid = data.get("grid_power_raw", 0)
        bat_charge = data.get("battery_charge_w", 0)
        bat_discharge = data.get("battery_discharge_w", 0)
        # House consumption = everything being consumed in the house
        # = PV production + grid import + battery discharge - battery charge - grid export
        # Simplified: grid is already net (positive=import, negative=export)
        # house = pv + grid + discharge - charge
        house = pv + grid + bat_discharge - bat_charge
        # House consumption cannot be negative
        self._attr_native_value = round(max(0, house), 1)
        self.async_write_ha_state()
