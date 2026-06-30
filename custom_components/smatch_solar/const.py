"""Constants for the Smatch Solar integration.

See .ai-docs/PLAN-ha-integration.md §2a (Initial Setup) for the config
fields and §5a for the entity names.
"""
from __future__ import annotations

DOMAIN = "smatch_solar"
# User-visible brand strings. ``Smatch`` instead of ``Catch`` to make
# clear this is an unofficial, community integration — not endorsed
# by or affiliated with Catch Power Pty Ltd.
MANUFACTURER = "Smatch Power"
DEFAULT_NAME = "Smatch Solar"
# ``SCR`` is Catch's internal designation for the smart control relay
# (matches the override schema names ``SCR_EVSE`` / ``SCR_BATT``). The
# Monocle app is the UI; the SCR is the device.
MODEL = "SCR"

# config_flow host field default — see §2a. A real user pointing the
# integration at a dev mock is a known stealth/correctness footgun; the
# v1.0.0 integration keeps the field exposed per the plan, with the
# dev-mode gate as a Step 6 stretch goal.
DEFAULT_HOST = "https://monocle0.edde.world"


# ---- sensor entity keys (stable unique_id suffixes) -----------------------
# See §5a. The integration's ``unique_id`` is
# ``f"{entry.entry_id}_{key}"``; never reuse a key or HA will see
# the same entity registered twice on reload.

# Site power (from the live ``event`` payload, all W).
SENSOR_KEY_MAINS_POWER = "mains_power"
SENSOR_KEY_SOLAR_POWER = "solar_power"
SENSOR_KEY_HOUSE_POWER = "house_power"
SENSOR_KEY_BATTERY_POWER = "battery_power"
SENSOR_KEY_IMPORT_LIMIT = "import_limit"
SENSOR_KEY_EXPORT_LIMIT = "export_limit"

# Battery (one BATT device per site today; the entity looks at the
# first controllable BATT in the live event).
SENSOR_KEY_BATTERY_SOC = "battery_soc"
SENSOR_KEY_BATTERY_STATE = "battery_state"
SENSOR_KEY_BATTERY_CHARGE_ENERGY = "battery_charge_energy"
SENSOR_KEY_BATTERY_DISCHARGE_ENERGY = "battery_discharge_energy"

# Daily energy meters (from the ``datakwh`` cache, Wh, all named ``_energy``).
SENSOR_KEY_SOLAR_YIELD_ENERGY = "solar_yield_energy"
SENSOR_KEY_GRID_IMPORT_ENERGY = "grid_import_energy"
SENSOR_KEY_GRID_EXPORT_ENERGY = "grid_export_energy"
SENSOR_KEY_HOUSE_CONSUMPTION_ENERGY = "house_consumption_energy"
SENSOR_KEY_CONSUMED_SOLAR_ENERGY = "consumed_solar_energy"


# ---- datakwh series names (the upstream strings we read from Catch) -------
# These are the literal names in the ``seriesList`` of the
# ``/data/datakwh`` response — see §5a and
# ``tests/fixtures/golden_event.json`` for the structural shape.
DATAKWH_SERIES_SOLAR = "Solar"
DATAKWH_SERIES_IMPORT = "Import"
DATAKWH_SERIES_EXPORT = "Export"
DATAKWH_SERIES_TOTAL_CONSUMPTION = "Total Consumption"
DATAKWH_SERIES_CONSUMED_SOLAR = "Consumed Solar"


# ---- dynamic entity prefixes (Step 5B) ------------------------------------
# Per-device / per-channel entities use the actor id / channel id as the
# unique_id suffix. These are passed through to ``SensorEntity.unique_id``
# directly; not used as user-facing names.
SENSOR_KEY_ACTOR_POWER_PREFIX = "actor"
SENSOR_KEY_CHANNEL_POWER_PREFIX = "channel"
SENSOR_KEY_DEVICE_STATE_PREFIX = "device_state"

