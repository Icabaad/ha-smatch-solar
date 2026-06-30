"""Sensor platform for Smatch Solar.

See .ai-docs/PLAN-ha-integration.md §5a (Sensors).

Step 5A — 13 static entities:

  Site power (6)  — from ``LiveEvent.power``:
    sensor.catch_mains_power       LiveEvent.power.mains        (W)
    sensor.smatch_solar_power       LiveEvent.power.solar        (W)
    sensor.catch_house_power       LiveEvent.power.house        (W)
    sensor.catch_battery_power     LiveEvent.power.battery      (W)
    sensor.catch_import_limit      LiveEvent.site_limits.active_import_w  (W)
    sensor.catch_export_limit      abs(LiveEvent.site_limits.active_control_w)  (W)

  Battery (2)  — from the first ``controllable.BATT[]``:
    sensor.catch_battery_soc       int(round(.soc))             (%)
    sensor.catch_battery_state     .state                       (text)

  Daily energy (5)  — from the ``EnergyHistory`` cache (datakwh):
    sensor.smatch_solar_yield_energy        abs(totalWh)   Wh
    sensor.catch_grid_import_energy        abs(totalWh)   Wh
    sensor.catch_grid_export_energy        abs(totalWh)   Wh
    sensor.catch_house_consumption_energy  abs(totalWh)   Wh
    sensor.catch_consumed_solar_energy     abs(totalWh)   Wh

Step 5B — dynamic per-actor and per-channel power entities: see the
``CatchActorPowerSensor`` and ``CatchChannelPowerSensor`` classes at the
bottom of the file.
"""
from __future__ import annotations

import time
import re
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfEnergy, UnitOfPower
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    DATAKWH_SERIES_CONSUMED_SOLAR,
    DATAKWH_SERIES_EXPORT,
    DATAKWH_SERIES_IMPORT,
    DATAKWH_SERIES_SOLAR,
    DATAKWH_SERIES_TOTAL_CONSUMPTION,
    DEFAULT_NAME,
    DOMAIN,
    SENSOR_KEY_ACTOR_POWER_PREFIX,
    SENSOR_KEY_BATTERY_POWER,
    SENSOR_KEY_BATTERY_SOC,
    SENSOR_KEY_BATTERY_STATE,
    SENSOR_KEY_BATTERY_CHARGE_ENERGY,
    SENSOR_KEY_BATTERY_DISCHARGE_ENERGY,
    SENSOR_KEY_CHANNEL_POWER_PREFIX,
    SENSOR_KEY_CONSUMED_SOLAR_ENERGY,
    SENSOR_KEY_DEVICE_STATE_PREFIX,
    SENSOR_KEY_EXPORT_LIMIT,
    SENSOR_KEY_GRID_EXPORT_ENERGY,
    SENSOR_KEY_GRID_IMPORT_ENERGY,
    SENSOR_KEY_HOUSE_CONSUMPTION_ENERGY,
    SENSOR_KEY_HOUSE_POWER,
    SENSOR_KEY_IMPORT_LIMIT,
    SENSOR_KEY_MAINS_POWER,
    SENSOR_KEY_SOLAR_POWER,
    SENSOR_KEY_SOLAR_YIELD_ENERGY,
)
from .coordinator import CatchEnergyCoordinator, CatchPowerPushCoordinator
from .data import SmatchSolarData
from .helpers import (
    device_info_for_actor,
    device_info_for_channel,
    device_info_for_entry,
    get_actor_ids,
    get_battery_actor_id,
    parse_device_ratings,
    parse_first_location,
    site_has_battery,
)


# ---- diagnostics: entity → API provenance recording ----------------------
#
# Sensor setup writes to ``SmatchSolarData.ha_entity_mappings`` so that
# ``diagnostics.py`` can surface the API→HA relationship at download time.
# This is intentional: the API context (device serials, channel names,
# rating match keys) is only available during entity creation.  Scanning
# the entity registry later would recover device/entity IDs but lose the
# upstream provenance — we'd know *where* a sensor landed, not *why*.
#
# The "coupling" is minimal: two ``@callback`` helpers that append to a
# typed dataclass attribute.  If the diagnostics format ever changes, only
# these helpers and ``diagnostics.py`` need updating — nothing else in the
# sensor platform touches ``ha_entity_mappings``.


@callback
def _record_rating_mapping(
    data: SmatchSolarData,
    detail: dict[str, Any],
) -> None:
    """Append a rating-placement entry to the diagnostics mappings list.

    Unlike the bulk static-entity recorder, this captures the raw API
    input that drove the placement decision (device serial, name, channel
    name from ``ch*Name``, match key, etc.) so diagnostics show the
    entire chain from API gadget → HA sub-device.
    """
    data.ha_entity_mappings.append(detail)


@callback
def _record_static_mappings(
    data: SmatchSolarData,
    entities: list[SensorEntity],
    entry_id: str,
) -> None:
    """Record every static entity's sub-device placement for diagnostics.

    Extracts entity name, kind, sub-device serial, and source API
    field from each entity's attributes — no manual per-entity calls.
    """
    mappings = data.ha_entity_mappings
    for ent in entities:
        name = getattr(ent, "_attr_name", None) or getattr(ent, "name", "?")
        if hasattr(ent, "entity_description"):
            desc = ent.entity_description
            source = getattr(desc, "source", "")
            key = getattr(desc, "key", "")
        else:
            source = ""
            key = ""

        # Infer entity kind from class
        cls_name = type(ent).__name__
        kind = cls_name.removeprefix("Catch").removesuffix("Sensor").lower()

        # Extract sub-device info from device_info identifiers
        dev_info = getattr(ent, "_attr_device_info", None) or {}
        idents = dev_info.get("identifiers", set())
        sd_kind = "main"
        sd_serial: str | None = None
        for ident in idents:
            if isinstance(ident, (list, tuple)) and len(ident) == 2:
                if ident[0] == DOMAIN:
                    val = str(ident[1])
                    if val.startswith("actor_"):
                        sd_kind = "actor"
                        sd_serial = val.split("actor_", 1)[-1]
                    elif val.startswith("channel_"):
                        sd_kind = "channel"
                        sd_serial = val.split("channel_", 1)[-1]
                    elif val == entry_id:
                        sd_kind = "main"
                        sd_serial = val

        mappings.append({
            "name": name,
            "kind": kind,
            "sub_device_kind": sd_kind,
            "sub_device_serial": sd_serial,
            "source_api_field": source or key,
        })


# ===========================================================================
# Step 5A — static entities
# ===========================================================================


@dataclass(frozen=True, kw_only=True)
class CatchPowerSensorDescription(SensorEntityDescription):
    """Description for one static power sensor (Step 5A).

    ``source`` is the name of the field on ``LiveEvent`` to read from
    (via the live event's ``power`` namespace, or ``site_limits`` for
    the limit sensors — see ``_read_source``). ``abs_value`` flips the
    sign for sensors that should be reported as positive even when the
    upstream is negative (e.g. ``export_limit`` reads
    ``active_control_w`` which is ≤ 0 to mean "export N W").
    """

    source: str
    abs_value: bool = False


POWER_SENSORS: tuple[CatchPowerSensorDescription, ...] = (
    CatchPowerSensorDescription(
        key=SENSOR_KEY_MAINS_POWER,
        name="Mains Power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        source="mains",
    ),
    CatchPowerSensorDescription(
        key=SENSOR_KEY_SOLAR_POWER,
        name="Solar Power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        source="solar",
    ),
    CatchPowerSensorDescription(
        key=SENSOR_KEY_HOUSE_POWER,
        name="House Power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        source="house",
    ),
    CatchPowerSensorDescription(
        key=SENSOR_KEY_BATTERY_POWER,
        name="Battery Power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        source="battery",
    ),
    CatchPowerSensorDescription(
        key=SENSOR_KEY_IMPORT_LIMIT,
        name="Import Limit",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        source="active_import_w",
    ),
    CatchPowerSensorDescription(
        key=SENSOR_KEY_EXPORT_LIMIT,
        name="Export Limit",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        source="active_control_w",
        abs_value=True,
    ),
)


def _read_source(live: Any, source: str, abs_value: bool) -> float | None:
    """Read a single field from the live event for a power sensor.

    The five site-power fields live on ``live.power``; the two
    limit fields live on ``live.site_limits``. We dispatch on the
    field name and apply ``abs()`` if the description asks for it.
    Returns ``None`` if the field is missing or ``site_limits`` is
    None (e.g. early in the first event before Catch sends limits).
    """
    value: float | None = None
    if source in ("mains", "solar", "house", "battery"):
        value = getattr(live.power, source, None)
    elif source in ("active_import_w", "active_control_w"):
        if live.site_limits is not None:
            value = getattr(live.site_limits, source, None)
    if value is None:
        return None
    return abs(value) if abs_value else value


class CatchPowerPushSensor(CoordinatorEntity[CatchPowerPushCoordinator],
                           SensorEntity):
    """A single site-power sensor entity (one of 6) (Step 5A).

    Reads from the push coordinator's cached ``LiveEvent``. Unavailable
    during the startup grace period (no first event yet) and during
    websocket silence (the coordinator's stale watchdog marks it
    ``unavailable``).
    """

    _attr_has_entity_name = True
    entity_description: CatchPowerSensorDescription

    def __init__(
        self,
        coordinator: CatchPowerPushCoordinator,
        entry: ConfigEntry,
        description: CatchPowerSensorDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"
        self._attr_device_info = device_info_for_entry(entry.entry_id, None)

    @property
    def available(self) -> bool:
        """Available only when the push coordinator has a live event.

        The coordinator returns ``None`` from ``_async_update_data``
        during the startup grace period or after the stale watchdog
        trips. Per §4a: never report 0 for missing data — show
        ``unavailable`` instead so the user can tell "sensor dead"
        from "real 0 W reading".
        """
        return super().available and self.coordinator.data is not None

    @property
    def native_value(self) -> float | None:
        if self.coordinator.data is None:
            return None
        return _read_source(
            self.coordinator.data,
            self.entity_description.source,
            self.entity_description.abs_value,
        )


class CatchBatterySocSensor(CoordinatorEntity[CatchPowerPushCoordinator],
                            SensorEntity):
    """The site battery's state-of-charge (Step 5A).

    Reads the first ``controllable`` entry with ``key == "BATT"``;
    the site has exactly one BATT device in the current model. SOC
    is rounded to integer percent per §5a ("integer-only, 1% steps").
    ``device_class=battery`` so HA's UI shows the right battery icon
    and the long-term-statistics can categorise correctly.
    """

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "%"

    def __init__(
        self,
        coordinator: CatchPowerPushCoordinator,
        entry: ConfigEntry,
        actor_id: str | None = None,
        actor_class: str | None = None,
        actor_name: str | None = None,
    ) -> None:
        super().__init__(coordinator)
        # Entity is just "State of Charge" — the device name
        # (e.g. "Battery") already provides context.
        self._attr_name = "State of Charge"
        self._attr_unique_id = f"{entry.entry_id}_{SENSOR_KEY_BATTERY_SOC}"
        if actor_id is not None:
            info = device_info_for_actor(
                entry.entry_id, actor_id,
                actor_class=actor_class, actor_name=actor_name,
            )
        else:
            info = device_info_for_entry(entry.entry_id, None)
        self._attr_device_info = info

    @property
    def available(self) -> bool:
        return super().available and self.coordinator.data is not None

    @property
    def native_value(self) -> int | None:
        live = self.coordinator.data
        if live is None:
            return None
        # ``ControllableDevice.key`` is the class name ("BATT", "EVSE",
        # "AC", etc.). The model flattens the per-class lists into
        # ``live.controllable`` AND indexes them in ``live.by_class``;
        # we use the index to avoid scanning. There is exactly one
        # BATT device per site in the current model.
        for dev in live.by_class.get("BATT", ()):
            if dev.soc is not None:
                # §5a: "Integer-only, 1% steps". Catch's own UI renders
                # SOC to the nearest whole percent; we match that.
                return int(round(dev.soc))
        return None


class CatchBatteryEnergySensor(CoordinatorEntity[CatchPowerPushCoordinator],
                               SensorEntity):
    """Battery charge / discharge energy accumulated from live power.

    The upstream API only reports instantaneous ``batteryPWR`` (bidirectional:
    +ve = charge, -ve = discharge).  To feed the Energy Dashboard we split
    the stream into two unidirectional accumulators:

    * charge:   ``max(batteryPWR, 0)`` integrated over time
    * discharge: ``abs(min(batteryPWR, 0))`` integrated over time

    Accumulation uses ``time.monotonic()`` for wall-clock Δt and resets
    every 86400s (24h) of monotonic time.  ``state_class=total_increasing``
    lets HA's stats engine absorb the reset seamlessly.

    We accumulate manually rather than using HA's built-in
    ``IntegrationSensor`` (Riemann sum helper) because:

    1. The battery power entity ID isn't known at setup time — it's
       created dynamically when the first ``event`` arrives, and
       ``IntegrationSensor`` requires a static source entity ID.
    2. The split into unidirectional charge / discharge accumulators
       (``max(pwr,0)`` vs ``abs(min(pwr,0))``) can't be expressed via
       HA's ``IntegrationSensor`` config — it sums the raw value.
    """

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 3

    def __init__(
        self,
        coordinator: CatchPowerPushCoordinator,
        entry: ConfigEntry,
        direction: str,
        actor_id: str,
        actor_class: str | None = None,
        actor_name: str | None = None,
    ) -> None:
        super().__init__(coordinator)
        self._direction = direction  # "charge" or "discharge"
        self._accumulated_wh: float = 0.0
        self._last_update: float | None = None
        self._last_reset_mono: float = time.monotonic()
        name = (
            "Battery Charge Energy" if direction == "charge"
            else "Battery Discharge Energy"
        )
        self._attr_name = name
        key = (
            SENSOR_KEY_BATTERY_CHARGE_ENERGY if direction == "charge"
            else SENSOR_KEY_BATTERY_DISCHARGE_ENERGY
        )
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        info = device_info_for_actor(
            entry.entry_id, actor_id,
            actor_class=actor_class, actor_name=actor_name,
        )
        self._attr_device_info = info

    @property
    def available(self) -> bool:
        return super().available and self.coordinator.data is not None

    @property
    def native_value(self) -> float | None:
        return round(self._accumulated_wh / 1000.0, 3)

    def _handle_coordinator_update(self) -> None:
        live = self.coordinator.data
        if live is not None:
            pwr = live.power.battery if live.power else None
            if pwr is not None:
                now = time.monotonic()
                if self._last_update is not None and self._last_update < now:
                    dt_hours = (now - self._last_update) / 3600.0
                    if self._direction == "charge":
                        # Charging is negative (HA convention) → abs(min(pwr, 0))
                        self._accumulated_wh += abs(min(pwr, 0.0)) * dt_hours
                    else:
                        # Discharging is positive → max(pwr, 0)
                        self._accumulated_wh += max(pwr, 0.0) * dt_hours
                self._last_update = now

                # Reset after 24h (86400s) of monotonic time.
                # Pure monotonic — no timezone, no wall clock.
                # HA's TOTAL_INCREASING absorbs the boundary blip.
                if time.monotonic() - self._last_reset_mono >= 86400:
                    self._accumulated_wh = 0.0
                    self._last_reset_mono = time.monotonic()

        super()._handle_coordinator_update()


class CatchDeviceStateSensor(CoordinatorEntity[CatchPowerPushCoordinator],
                              SensorEntity):
    """The textual state for one controllable device (Step 5B).

    Every controllable device in the live event has a ``state`` field —
    e.g. "CHARGING" / "DISCHARGING" / "IDLE" / "ON" / "OFF". This entity
    surfaces that string so users can use it in automations.

    No ``device_class`` — the value is a free-form string from Catch
    and different hardware brands report different strings. We'll add
    ``device_class=ENUM`` once we've collected enough diagnostics
    from different sites (see .ai-docs/IDEA-state-enum.md).

    One per controllable device; named "State" with context from the
    per-device sub-device (e.g. "EV Charger CarCharger → State: CHARGING").
    """

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: CatchPowerPushCoordinator,
        entry: ConfigEntry,
        actor_id: str,
        actor_name: str,
        actor_class: str | None = None,
    ) -> None:
        super().__init__(coordinator)
        self._actor_id = actor_id
        # Entity is just "State" — the device name already provides
        # context (e.g. "Battery SR.90001 → State: CHARGING").
        self._attr_name = "State"
        self._attr_unique_id = (
            f"{entry.entry_id}_{SENSOR_KEY_DEVICE_STATE_PREFIX}_{actor_id}_state"
        )
        info = device_info_for_actor(
            entry.entry_id, actor_id,
            actor_class=actor_class, actor_name=actor_name,
        )
        self._attr_device_info = info

    @property
    def available(self) -> bool:
        return super().available and self.coordinator.data is not None

    @property
    def native_value(self) -> str | None:
        live = self.coordinator.data
        if live is None:
            return None
        for dev in live.controllable:
            if dev.id == self._actor_id:
                return dev.state
        # Actor not in the current event — entity stays available
        # but reports no value.
        return None


@dataclass(frozen=True, kw_only=True)
class CatchEnergySensorDescription(SensorEntityDescription):
    """Description for one daily-energy sensor (Step 5A).

    ``series`` is the literal name in the ``datakwh`` response's
    ``seriesList[].name`` field — see
    ``catch_proxy/models.py::EnergyHistory.meter_wh``. The
    integration never reads ``totalWh`` directly; it goes through
    ``meter_wh()`` which applies ``abs()`` (the only rule for
    every series, per §5a).
    """

    series: str


ENERGY_SENSORS: tuple[CatchEnergySensorDescription, ...] = (
    CatchEnergySensorDescription(
        key=SENSOR_KEY_SOLAR_YIELD_ENERGY,
        name="Solar Yield",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        series=DATAKWH_SERIES_SOLAR,
    ),
    CatchEnergySensorDescription(
        key=SENSOR_KEY_GRID_IMPORT_ENERGY,
        name="Grid Import",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        series=DATAKWH_SERIES_IMPORT,
    ),
    CatchEnergySensorDescription(
        key=SENSOR_KEY_GRID_EXPORT_ENERGY,
        name="Grid Export",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        series=DATAKWH_SERIES_EXPORT,
    ),
    CatchEnergySensorDescription(
        key=SENSOR_KEY_HOUSE_CONSUMPTION_ENERGY,
        name="House Consumption",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        series=DATAKWH_SERIES_TOTAL_CONSUMPTION,
    ),
    CatchEnergySensorDescription(
        key=SENSOR_KEY_CONSUMED_SOLAR_ENERGY,
        name="Consumed Solar",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        series=DATAKWH_SERIES_CONSUMED_SOLAR,
    ),
)


class CatchEnergySensor(CoordinatorEntity[CatchEnergyCoordinator],
                        SensorEntity):
    """A single daily-energy sensor entity (one of 5) (Step 5A).

    Reads from the energy coordinator's cached ``EnergyHistory``. The
    coordinator returns ``None`` (raises ``UpdateFailed``) when the
    poller has never primed or has just errored — per §4b we never
    carry forward stale data under today's label.
    """

    _attr_has_entity_name = True
    entity_description: CatchEnergySensorDescription

    def __init__(
        self,
        coordinator: CatchEnergyCoordinator,
        entry: ConfigEntry,
        description: CatchEnergySensorDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"
        self._attr_device_info = device_info_for_entry(entry.entry_id, None)

    @property
    def available(self) -> bool:
        """Available only when the energy coordinator has fresh data.

        ``CoordinatorEntity.available`` returns True if
        ``last_update_success`` and ``data is not None``. The
        coordinator sets ``last_update_success=False`` when its
        update method raises (``UpdateFailed`` from a missing
        cache, ``ConfigEntryAuthFailed`` on reauth) — see §4b.
        """
        return super().available

    @property
    def native_value(self) -> float | None:
        history = self.coordinator.data
        if history is None:
            return None
        wh = history.meter_wh(self.entity_description.series)
        if wh is None:
            return None
        # ``meter_wh`` returns Wh; HA's energy unit is kWh for display.
        return round(wh / 1000.0, 3)


# ===========================================================================
# Step 5B — dynamic per-actor / per-channel power entities
# ===========================================================================
# Per §5a, the live ``event`` payload exposes two power surfaces beyond
# the top-level site fields:
#   - ``controllable[]`` — one entry per controllable actor (BATT,
#     EVSE, AC, HWSR, ...). Each has a stable ``id`` (e.g. ``BAT.SR.90001_1``)
#     and a user-given ``name``. We add one power sensor per actor that
#     has a non-None ``pwr``.
#   - ``channels[]`` (top-level) — one entry per channel (e.g. "Hot Water").
#     The Channel model exposes ``channel_name`` / ``channel_pwr`` /
#     ``channel_type``. Channels do NOT have a stable upstream id; we
#     derive the unique_id from ``(channel_type, channel_name)`` and
#     document that renaming a channel in the Catch app will create
#     a new entity under HA's device registry.
#
# Both are added lazily via a coordinator listener so:
#   1. The first event (or whatever events arrive after setup) seeds
#      the initial set of dynamic entities.
#   2. New actors / channels that appear in later events are added
#      on the fly without a reload.
#   3. Removed actors / channels are NOT removed — they stay in HA
#      and show ``unavailable`` (per the plan, no removal path).
#


class CatchActorPowerSensor(CoordinatorEntity[CatchPowerPushCoordinator],
                            SensorEntity):
    """Power (W) for one controllable actor (Step 5B).

    A controllable actor is one entry in ``event.controllable[]`` —
    a BATT battery, an EVSE charger, an AC unit, a hot-water relay,
    etc. The actor's ``id`` is the stable upstream identifier (used
    for the unique_id); the actor's ``name`` is the user-given name
    set in the Catch app (used for the entity friendly name + the
    sub-device name in HA's device registry).

    The entity groups under a sub-device (``identifiers`` keyed by
    the actor id, ``via_device`` pointing to the parent "Smatch
    Solar" device) so actors show up as nested devices in HA —
    e.g. "Smatch Solar / Tesla Powerwall 3" rather than 13 sensors
    all under one device.
    """

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.WATT

    def __init__(
        self,
        coordinator: CatchPowerPushCoordinator,
        entry: ConfigEntry,
        actor_id: str,
        actor_name: str,
        actor_class: str | None = None,
    ) -> None:
        super().__init__(coordinator)
        self._actor_id = actor_id
        # Entity name is just "Power" — the device name already
        # provides context (e.g. "Battery SR.90001").
        self._attr_name = "Power"
        # Unique id: ``{entry_id}_actor_{actor_id}_power``.
        self._attr_unique_id = (
            f"{entry.entry_id}_{SENSOR_KEY_ACTOR_POWER_PREFIX}_{actor_id}_power"
        )
        # Sub-device named "<Type> <Name>" (e.g. "Battery SR.90001"),
        # nested under the parent "Smatch Solar" device.
        info = device_info_for_actor(
            entry.entry_id, actor_id,
            actor_class=actor_class, actor_name=actor_name,
        )
        self._attr_device_info = info

    @property
    def available(self) -> bool:
        return super().available and self.coordinator.data is not None

    @property
    def native_value(self) -> float | None:
        live = self.coordinator.data
        if live is None:
            return None
        for dev in live.controllable:
            if dev.id == self._actor_id:
                return dev.pwr
        return None


class CatchChannelPowerSensor(CoordinatorEntity[CatchPowerPushCoordinator],
                               SensorEntity):
    """Power (W) for one top-level channel (Step 5B).

    The top-level ``event.channels[]`` carries power for channels
    like "Hot Water" (a separate relay that may not have a
    ``controllable`` entry). Channels have no stable upstream id;
    the unique_id is ``{entry_id}_channel_{type}_{name}_power``.

    Known limitation: if the user renames a channel in the Catch
    app, the unique_id changes and HA will register a new entity;
    the old one will be orphaned in the entity registry. This is
    acceptable for v1 — the upstream doesn't expose a channel id,
    and the user can fix it with a one-time reload.
    """

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.WATT

    def __init__(
        self,
        coordinator: CatchPowerPushCoordinator,
        entry: ConfigEntry,
        channel_name: str,
        channel_type: str,
    ) -> None:
        super().__init__(coordinator)
        self._channel_name = channel_name
        self._channel_type = channel_type
        # Friendly name: the channel name (e.g. "Hot Water Power").
        # Fall back to the type if the upstream name is empty.
        self._attr_name = f"{channel_name or channel_type} Power"
        # Unique id: ``{entry_id}_channel_{type}_{name}_power``.
        # Both ``type`` and ``name`` are part of the key so two
        # channels with the same name but different types don't
        # collide (e.g. two "Solar" channels on different roofs).
        safe_name = channel_name or "unnamed"
        safe_type = channel_type or "unknown"
        self._attr_unique_id = (
            f"{entry.entry_id}_{SENSOR_KEY_CHANNEL_POWER_PREFIX}"
            f"_{safe_type}_{safe_name}_power"
        )
        # Sub-device grouped by channel name. Two "Hot Water"
        # channels on the same relay end up as two sensors on one
        # "Hot Water" sub-device, not two separate devices.
        info = device_info_for_channel(entry.entry_id, safe_name)
        self._attr_device_info = info

    @property
    def available(self) -> bool:
        return super().available and self.coordinator.data is not None

    @property
    def native_value(self) -> float | None:
        live = self.coordinator.data
        if live is None:
            return None
        for chan in live.power.channels:
            if (chan.channel_name == self._channel_name
                    and chan.channel_type == self._channel_type):
                return chan.channel_pwr
        return None


# ===========================================================================
# Setup entry
# ===========================================================================


class StaticSensorEntity(SensorEntity):
    """A read-only diagnostic sensor backed by a static value.

    Not bound to a coordinator — the value never changes. Used for
    exposing site metadata (address, coordinates, timezone) as
    diagnostic entities.
    """

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        entry: ConfigEntry,
        name: str,
        value: str | float | None,
        unique_id_suffix: str,
        *,
        device_class: SensorDeviceClass | None = None,
        native_unit_of_measurement: str | None = None,
        suggested_display_precision: int | None = None,
        device_info: dict[str, Any] | None = None,
    ) -> None:
        self._attr_name = name
        self._attr_native_value = value
        if value is None:
            self._attr_available = False
        self._attr_unique_id = f"{entry.entry_id}_{unique_id_suffix}"
        info = device_info if device_info is not None else device_info_for_entry(entry.entry_id, None)
        self._attr_device_info = info
        self._attr_device_class = device_class
        self._attr_native_unit_of_measurement = native_unit_of_measurement
        self._attr_suggested_display_precision = suggested_display_precision


def _safe_id(name: str) -> str:
    """Convert a human label into a safe unique_id fragment."""
    return re.sub(r"[^a-zA-Z0-9_]", "_", name).strip("_").lower()


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Smatch Solar sensors from a config entry (Step 5A + 5B).

    Step 5A — registers the 13 static entities (6 site power, 2
    battery, 5 daily energy) up front. These are present from the
    moment the integration loads; their values populate as soon
    as the underlying coordinator has data.

    Step 5B — adds dynamic per-actor and per-channel power
    entities. We don't know the full set of actors / channels
    until the first ``event`` arrives, so we:
      1. Try to seed the initial set from whatever event the
         push coordinator already has cached (None during the
         startup grace period — first call to
         ``_maybe_add_dynamic`` no-ops in that case).
      2. Subscribe a listener that runs after every future
         ``async_set_updated_data`` call (i.e. every push event).
         The listener diffs the new ``live.controllable`` /
         ``live.power.channels`` against the already-added sets
         and registers any new entities.

    No removal path: if an actor / channel disappears from the
    upstream event, the entity stays in HA and reports ``None``
    rather than being dropped (per §5a — HA's device registry
    doesn't like surprise disappearances, and reloads of the
    integration don't need to re-register).
    """
    entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if entry_data is None:
        return
    data: SmatchSolarData = entry_data
    client = data.client
    push_coordinator = data.push_coordinator
    energy_coordinator = data.energy_coordinator
    if push_coordinator is None or energy_coordinator is None:
        return

    # ---- Step 5A: static entities (11 always + 2 conditional) ------------
    # The 6 site power sensors + 5 daily energy meters ship on every
    # install. The 2 battery sensors (SOC + state) are only registered
    # when the site actually has a battery — see ``site_has_battery``
    # in helpers.py. Most installs are solar + hot water only; we
    # don't want to ship two always-unknown "Battery SOC" entities
    # that the user has to manually disable. The check reads
    # ``client.actors_data`` (set during ``fetch_static_data()`` in
    # ``__init__.py``) — a static snapshot of the site's controllable
    # actors, stable for the lifetime of the install. If the user
    # adds a battery later they can reload the integration.
    client = data.client
    actors_data = getattr(client, "actors_data", None) if client is not None else None
    has_battery = site_has_battery(actors_data)
    battery_actor_id: str | None = get_battery_actor_id(actors_data) if has_battery else None
    static_entities: list[SensorEntity] = []
    static_entities.extend(
        CatchPowerPushSensor(push_coordinator, entry, desc)
        for desc in POWER_SENSORS
    )
    if has_battery:
        static_entities.append(
            CatchBatterySocSensor(push_coordinator, entry,
                                  actor_id=battery_actor_id,
                                  actor_class="BATT")
        )
        # Battery state sensor via the generic device state sensor
        # (same sub-device as SOC sensor).
        static_entities.append(
            CatchDeviceStateSensor(push_coordinator, entry,
                                   actor_id=battery_actor_id,
                                   actor_name="Battery",
                                   actor_class="BATT")
        )
        # Battery charge / discharge energy (split Riemann sum).
        # Energy Dashboard picks these up via state_class=total_increasing.
        static_entities.append(
            CatchBatteryEnergySensor(push_coordinator, entry,
                                     direction="charge",
                                     actor_id=battery_actor_id,
                                     actor_class="BATT")
        )
        static_entities.append(
            CatchBatteryEnergySensor(push_coordinator, entry,
                                     direction="discharge",
                                     actor_id=battery_actor_id,
                                     actor_class="BATT")
        )
    static_entities.extend(
        CatchEnergySensor(energy_coordinator, entry, desc)
        for desc in ENERGY_SENSORS
    )

    # ---- Diagnostic sensors (site metadata) ------------------------------
    locations_data = getattr(client, "locations_data", None) if client is not None else None
    loc_info = parse_first_location(locations_data)
    if loc_info:
        for name, value, suffix, device_class, unit, precision in [
            ("Address", loc_info.get("address"), "loc_address",
             None, None, None),
            ("Latitude", loc_info.get("lat"), "loc_lat",
             None, "°", 4),
            ("Longitude", loc_info.get("lng"), "loc_lng",
             None, "°", 4),
            ("Timezone", loc_info.get("geoTz"), "loc_tz",
             None, None, None),
        ]:
            if value is not None:
                static_entities.append(
                    StaticSensorEntity(
                        entry, name, value, suffix,
                        device_class=device_class,
                        native_unit_of_measurement=unit,
                        suggested_display_precision=precision,
                    )
                )

    # ---- Device ratings (from /data/devices) ------------------------------
    devices_data = getattr(client, "devices_data", None) if client is not None else None
    for rating in parse_device_ratings(devices_data):
        # Map to an actor sub-device:
        #   1. Explicit ``actor_id`` (battery stats) → direct match.
        #   2. ``device_serial`` (e.g. "0000-aaaa-00") → fuzzy match
        #      against actor IDs like "EVSE.0000-aaaa-00".
        #   3. ``device_name`` (e.g. "CarCharger") → fallback fuzzy match.
        #   4. Otherwise → lands on the main device.
        dev_name: str = rating.get("device_name", "")
        dev_serial: str = rating.get("device_serial", "")
        dev_type: str = rating.get("device_type", "")
        channel_name: str = rating.get("channel_name", "")
        actor_id: str | None = rating.get("actor_id")
        dev_info: dict[str, Any] | None = None
        match_detail: dict[str, Any] = {
            "kind": "rating_placement",
            "rating_label": rating["label"],
            "rating_value": rating["value"],
            "rating_unit": rating.get("unit"),
            "api_device_name": dev_name,
            "api_device_serial": dev_serial,
            "api_device_type": rating.get("device_type", ""),
            "api_channel_name": channel_name,
            "api_actor_id": actor_id,
        }
        if actor_id:
            actor_class = actor_id.split(".")[0] if "." in actor_id else None
            dev_info = device_info_for_actor(
                entry.entry_id, actor_id, actor_class=actor_class,
            )
            match_detail["matched_by"] = "actor_id"
            match_detail["matched_key"] = actor_id
        elif channel_name:
            # Try to find an actor sub-device for this channel.
            # A channel named "Hot Water" on an SR device often
            # corresponds to a controllable actor like HW.SR.90001_1.
            # If we can find it, land the rating on the actor's
            # sub-device instead of creating a separate channel one.
            actor_for_ch: str | None = None
            if actors_data and dev_type and dev_serial:
                actor_ids = get_actor_ids(actors_data)
                # Look for an HW actor whose ID contains the device
                # serial (e.g. "SR.90001" matches "HW.SR.90001_1").
                match = next(
                    (a for a in actor_ids
                     if a.startswith("HW.") and dev_serial in a),
                    None,
                )
                if match is not None:
                    actor_for_ch = match
            if actor_for_ch:
                actor_class = actor_for_ch.split(".")[0] if "." in actor_for_ch else None
                dev_info = device_info_for_actor(
                    entry.entry_id, actor_for_ch, actor_class=actor_class,
                )
                match_detail["matched_by"] = "channel_name_via_actor"
                match_detail["matched_key"] = actor_for_ch
            else:
                dev_info = device_info_for_channel(
                    entry.entry_id, channel_name,
                )
                match_detail["matched_by"] = "channel_name"
                match_detail["matched_key"] = channel_name
        elif (dev_serial or dev_name) and actors_data:
            # Three-pass actor matching, from most specific to least:
            #   1. Exact match: "{device_type}.{device_serial}" == actor_id
            #      (e.g. "EVSE.0000-aaaa-00" == "EVSE.0000-aaaa-00")
            #   2. Substring match on device_serial in actor IDs
            #   3. Substring match on device_name in actor IDs
            best: str | None = None
            match_method: str | None = None
            actor_ids = get_actor_ids(actors_data)

            # Pass 1 — exact match on type.serial
            if dev_type and dev_serial:
                exact = f"{dev_type}.{dev_serial}"
                if exact in actor_ids:
                    best = exact
                    match_method = "exact"

            # Pass 2 & 3 — substring on serial, then name
            if best is None:
                for match_key in (dev_serial, dev_name):
                    if not match_key:
                        continue
                    for aid in actor_ids:
                        if aid.startswith("MTR.") or "." not in aid:
                            continue
                        if match_key in aid:
                            if best is None or len(aid) < len(best):
                                best = aid
                                match_method = "serial_substring" if match_key == dev_serial else "name_substring"
                    if best is not None:
                        break

            if best is not None:
                actor_class = best.split(".")[0] if "." in best else None
                dev_info = device_info_for_actor(
                    entry.entry_id, best,
                    actor_class=actor_class, actor_name=dev_name,
                )
                match_detail["matched_by"] = match_method
                match_detail["matched_key"] = best
            else:
                match_detail["matched_by"] = "none"
                match_detail["matched_key"] = "main"
        else:
            # No match info at all — lands on the main device.
            match_detail["matched_by"] = "none"
            match_detail["matched_key"] = "main"
        static_entities.append(
            StaticSensorEntity(
                entry,
                rating["label"],
                rating["value"],
                f"dev_{_safe_id(rating['name'])}",
                native_unit_of_measurement=rating.get("unit"),
                device_info=dev_info,
            )
        )
        # Record full API context for diagnostics.
        _record_rating_mapping(data, match_detail)

    async_add_entities(static_entities)

    # Record every static entity's sub-device placement for diagnostics.
    _record_static_mappings(data, static_entities, entry.entry_id)

    # ---- Step 5B: dynamic entities (lazy) --------------------------------
    # Dedup sets keyed by the upstream-stable identifier. Actor id
    # is upstream-stable; channel is keyed by ``(name, type)`` since
    # the upstream doesn't expose a channel id (see the class
    # docstrings for the limitation).
    added_actor_ids: set[str] = set()          # power sensors
    added_channel_keys: set[tuple[str, str]] = set()
    added_state_actor_ids: set[str] = set()    # device state sensors
    # Pre-seed the state actor set with any statically-added battery
    # state sensor so the dynamic listener doesn't re-add it.
    if has_battery and battery_actor_id:
        added_state_actor_ids.add(battery_actor_id)

    @callback
    def _maybe_add_dynamic() -> None:
        """Register any actor / channel / state not yet seen in the latest event."""
        live = push_coordinator.data
        if live is None:
            return
        new_entities: list[SensorEntity] = []
        for actor in live.controllable:
            # Power sensor
            if actor.id and actor.pwr is not None and actor.id not in added_actor_ids:
                added_actor_ids.add(actor.id)
                new_entities.append(
                    CatchActorPowerSensor(
                        push_coordinator, entry, actor.id, actor.name,
                        actor_class=actor.key,
                    )
                )
            # Device state sensor (one per actor with a non-None state)
            if actor.id and actor.state is not None and actor.id not in added_state_actor_ids:
                added_state_actor_ids.add(actor.id)
                new_entities.append(
                    CatchDeviceStateSensor(
                        push_coordinator, entry, actor.id, actor.name,
                        actor_class=actor.key,
                    )
                )
        # Collect actor names so we can skip same-named channels
        # (channels are kill-switch outputs, not metered — the
        # actor already reports the real power).
        actor_names: set[str] = {actor.name for actor in live.controllable
                                  if actor.name}
        for chan in live.power.channels:
            if chan.channel_pwr is None:
                continue
            # Skip channels with no name (null/empty) — these are
            # internal kill-switch circuits (e.g. MAINS) with no
            # separate metering, always reporting 0.
            if not chan.channel_name:
                continue
            # Skip channels that have a same-named controllable
            # actor — the actor entity already reports the real
            # power; the channel is just a kill-switch indicator.
            if chan.channel_name in actor_names:
                continue
            key = (chan.channel_name, chan.channel_type)
            if key in added_channel_keys:
                continue
            added_channel_keys.add(key)
            new_entities.append(
                CatchChannelPowerSensor(
                    push_coordinator, entry,
                    chan.channel_name, chan.channel_type,
                )
            )
        if new_entities:
            async_add_entities(new_entities)

    # Seed from whatever the push coordinator already has. On a
    # fresh setup this is None (no first event yet); the listener
    # below will catch the first real event. On a reload mid-run
    # the coordinator may have cached data, and we'd otherwise
    # miss adding the dynamic entities until the next push.
    _maybe_add_dynamic()
    # Subscribe to subsequent events. The listener fires after
    # every ``async_set_updated_data`` call, which on the push
    # coordinator happens exactly once per ``event`` push (see
    # coordinator.py's handle_event).
    unsub = push_coordinator.async_add_listener(_maybe_add_dynamic)
    entry.async_on_unload(unsub)

