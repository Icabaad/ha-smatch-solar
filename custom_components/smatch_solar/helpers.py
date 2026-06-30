"""Helper functions for the Smatch Solar integration.

See .ai-docs/PLAN-ha-integration.md §3 (Integration Lifecycle), §5a
(sensor entity structure).

Kept small and standalone so it can be unit-tested without instantiating
Home Assistant or the CatchMonocleClient.
"""
from __future__ import annotations

import json
from typing import Any

from homeassistant.helpers.device_registry import DeviceInfo

from .const import DEFAULT_NAME, DOMAIN, MANUFACTURER, MODEL

# Map Catch actor class to a human-readable device model name
# for sub-devices in HA's device registry.
ACTOR_CLASS_MODEL: dict[str, str] = {
    "BATT": "Battery",
    "EVSE": "EV Charger",
    "HOTW": "Hot Water",
    "AC": "Air Conditioner",
    "GEN": "Generator",
    "BHW": "Boost Hot Water",
}


def extract_tz_offset_sec(locations: Any) -> int | None:
    """Extract ``geoTzOffsetSec`` from a ``/data/locations`` response.

    The response can take several shapes depending on which layer
    produced it (raw Catch, the proxy's passthrough, or HA's caching):

    - ``[{"geoTzOffsetSec": ...}]`` — raw array
    - ``{"result": [...]}"`` — Catch envelope
    - ``{"locations": [...]}"`` — proxy passthrough

    Returns ``None`` if the value is missing or unparseable. The caller
    decides the fallback (the ``CatchMonocleClient`` defaults to 36000
    seconds = AEST if no offset is set).
    """
    data = locations
    if isinstance(data, dict):
        for key in ("result", "locations"):
            if key in data:
                data = data[key]
                break
    if isinstance(data, list) and data:
        first = data[0]
        if isinstance(first, dict):
            offset = first.get("geoTzOffsetSec")
            if isinstance(offset, (int, float)):
                return int(offset)
    return None


def device_info_for_entry(entry_id: str, location_id: int | str | None) -> DeviceInfo:
    """Build the parent ``device_info`` for all integration entities.

    Used by every entity class to register under a single "Smatch Solar"
    device in HA's device registry. The ``serial_number`` is the
    site ``locationId`` from Catch — stable per-installation and
    unique per Catch account, so two integrations pointed at the same
    site share a device rather than registering two duplicates.

    Used by Step 5 sensor entities. Future platforms (select / number
    / button) should pass the same dict so all entities group under
    one device.
    """
    info: DeviceInfo = DeviceInfo(
        identifiers={(DOMAIN, entry_id)},
        name=DEFAULT_NAME,
        manufacturer=MANUFACTURER,
        model=MODEL,
    )
    if location_id is not None:
        info["serial_number"] = str(location_id)
    return info


def device_info_for_actor(
    entry_id: str,
    actor_id: str,
    actor_class: str | None = None,
    actor_name: str | None = None,
) -> DeviceInfo:
    """Build the sub-device ``device_info`` for a per-actor entity.

    The device name is ``<Type> <Name>`` when both are known
    (e.g. "Battery SR.90001"), falling back to just the type label
    or the raw actor id.
    """
    label = ACTOR_CLASS_MODEL.get(actor_class) if actor_class else None
    if label and actor_name:
        # Avoid "Hot Water Hot Water" when label matches actor name.
        name = actor_name if actor_name == label else f"{label} {actor_name}"
    elif label:
        name = label
    else:
        name = actor_name or actor_id
    return DeviceInfo(
        identifiers={(DOMAIN, f"actor_{actor_id}")},
        name=name,
        manufacturer=MANUFACTURER,
        model=label or MODEL,
        serial_number=actor_id,
        via_device=(DOMAIN, entry_id),
    )


def device_info_for_channel(
    entry_id: str, channel_name: str,
) -> DeviceInfo:
    """Build the sub-device ``device_info`` for per-channel entities.

    Channel power is read from the top-level ``channels[]`` of the live
    event; channels don't have stable upstream IDs, so we group by
    **name**. All channels sharing the same name (e.g. two "Hot Water"
    channels on a Catch Relay) land on one sub-device.
    """
    return DeviceInfo(
        identifiers={(DOMAIN, f"channel_{channel_name}")},
        name=channel_name,
        manufacturer=MANUFACTURER,
        model=MODEL,
        via_device=(DOMAIN, entry_id),
    )


def site_has_battery(actors_data: Any) -> bool:
    """True if the site's actor list contains at least one battery.

    Reads the result of ``/fleet/get-location-actors``. The client
    stores the raw response on ``actors_data`` (a Catch envelope
    ``{success, result}`` wrapping a flat list of actor ID strings,
    or a bare list if the proxy unwraps it). This helper accepts
    either shape — matches the unwrap pattern in
    ``extract_tz_offset_sec``.

    The integration calls this at setup time to decide whether to
    register the battery SOC / state sensor entities: a no-battery
    install (the common case — most sites are solar + hot water
    only) shouldn't ship two always-unknown "Battery SOC" entities
    that the user has to manually disable.

    Detection: battery actors have IDs prefixed with ``BAT.`` (the
    upstream's encoding for the ``BATT`` controllable class). The
    `controllable` field in the live event uses the same prefix
    (see ``ControllableDevice.id`` in ``catch_proxy/models.py``),
    so this prefix is the single source of truth for "is this
    device a battery?" — there is no class tag in the actors list
    itself.

    Defensive defaults:
    - ``None`` / non-dict non-list → ``False``
    - Envelope with no ``result`` key, or ``result`` not a list
      → ``False``
    - Empty list → ``False``
    - Non-string entries are skipped
    """
    return get_battery_actor_id(actors_data) is not None


def extract_location_label(locations_data: Any) -> str:
    """Return a human-readable location label from the locations response.

    Falls back to "unknown" on missing or unparseable data.
    """
    data = locations_data
    if isinstance(data, dict):
        for key in ("result", "locations"):
            if key in data:
                data = data[key]
                break
    if isinstance(data, list) and data:
        first = data[0]
        if isinstance(first, dict):
            address = first.get("address") or ""
            if not address:
                parts = [
                    first.get("address1", ""),
                    first.get("suburb", ""),
                    first.get("state", ""),
                    first.get("postcode", ""),
                ]
                address = " ".join(p for p in parts if p)
            tz_label = first.get("geoTz", "")
            lat = first.get("lat")
            lng = first.get("lng")
            if lat is not None and lng is not None:
                coord = f"[{lat:.4f}, {lng:.4f}]"
            else:
                coord = ""
            parts = [address, tz_label, coord]
            return " ".join(p for p in parts if p) or "unknown"
    return "unknown"


def parse_first_location(locations_data: Any) -> dict[str, Any] | None:
    """Extract the first location entry as a flat dict.

    Returns ``None`` on missing or unparseable data.
    """
    data = locations_data
    if isinstance(data, dict):
        for key in ("result", "locations"):
            if key in data:
                data = data[key]
                break
    if isinstance(data, list) and data:
        first = data[0]
        if isinstance(first, dict):
            result: dict[str, Any] = {}
            for field in ("address", "address1", "address2",
                          "suburb", "state", "postcode",
                          "lat", "lng", "geoTz", "geoTzOffsetSec"):
                val = first.get(field)
                if val is not None:
                    result[field] = val
            # Build a combined address if not present
            if not result.get("address"):
                parts = [
                    first.get("address1", ""),
                    first.get("suburb", ""),
                    first.get("state", ""),
                    first.get("postcode", ""),
                ]
                addr = " ".join(p for p in parts if p)
                if addr:
                    result["address"] = addr
            return result if result else None
    return None


def get_actor_ids(actors_data: Any) -> list[str]:
    """Return all actor IDs from the actors data.

    Accepts either a Catch envelope ``{success, result}`` or a bare
    list. Returns an empty list on missing or unparseable data.
    """
    if isinstance(actors_data, dict):
        actors_data = actors_data.get("result")
    if not isinstance(actors_data, list):
        return []
    return [a for a in actors_data if isinstance(a, str)]


def get_battery_actor_id(actors_data: Any) -> str | None:
    """Return the actor ID of the first battery, or ``None``.

    Same unwrap logic as ``site_has_battery`` but returns the
    actual ID string (e.g. ``"BAT.FAKE001"``) instead of a bool.
    The integration uses this to group battery SOC / state
    sensors under the same sub-device as the battery power sensor.
    """
    if isinstance(actors_data, dict):
        actors_data = actors_data.get("result")
    if not isinstance(actors_data, list):
        return None
    for a in actors_data:
        if isinstance(a, str) and a.startswith("BAT."):
            return a
    return None


# -- Device metadata extraction -----------------------------------------------


def _first_non_mains_channel(dev: dict[str, Any]) -> str | None:
    """Return the first non-MAINS channel name from a device dict.

    Scans ``ch1Name`` … ``ch4Name`` and their corresponding type
    fields, returning the name of the first channel whose type is
    not ``"MAINS"`` (e.g. ``"Hot Water"``).  Returns ``None`` if
    every channel is MAINS or unused.

    When a non-MAINS channel exists but has no name and the device
    has ``controllingLoad`` set (i.e. an SR relay with a load),
    defaults to ``"Hot Water"`` — the most common configuration.
    """
    for i in range(1, 5):
        name = dev.get(f"ch{i}Name") or ""
        chtype = (dev.get(f"ch{i}Type") or "").upper()
        if name and chtype != "MAINS":
            return name
        # Unnamed non-MAINS channel with a controlled load → "Hot Water"
        if chtype and chtype != "MAINS" and dev.get("controllingLoad"):
            return "Hot Water"
    return None


def parse_device_ratings(
    devices_data: Any,
) -> list[dict[str, Any]]:
    """Extract static device ratings from the ``/data/devices`` response.

    Returns a list of ``{name, label, value, unit, device_name}`` dicts
    ready for ``StaticSensorEntity`` creation.
    """
    results: list[dict[str, Any]] = []
    data = devices_data
    if isinstance(data, dict):
        data = data.get("result", data.get("devices", data))
    if not isinstance(data, list):
        return results

    for entry in data:
        dev = entry.get("device", entry) if isinstance(entry, dict) else None
        if not isinstance(dev, dict):
            continue
        dev_name = dev.get("deviceName", "")
        dev_serial = dev.get("serialNumber", "")
        dev_type = dev.get("deviceType", "")
        raw = dev.get("deviceData", "")
        if not raw or not isinstance(raw, str):
            continue
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(parsed, dict):
            continue

        # Load ratings (hot water element, EVSE max, etc.)
        # The SR relay's ``ch1Name`` / ``ch2Name`` / … fields (on the
        # device object, not inside ``deviceData``) map to the live-event
        # channel names.  We use them to place ratings on the same
        # channel sub-device as the corresponding power sensor.
        ch_names: list[str] = [
            dev.get(k, "") or ""
            for k in ("ch1Name", "ch2Name", "ch3Name", "ch4Name")
        ]
        ch_names = [n for n in ch_names if n]  # drop nulls / empty

        load_ac = parsed.get("load_ac")
        if isinstance(load_ac, dict) and load_ac.get("sizeW"):
            # Place on the first non-MAINS channel sub-device if one
            # exists; otherwise fall back to the main device.
            hw_ch = _first_non_mains_channel(dev)
            results.append({
                "name": f"{dev_name} Hot Water Rating",
                "label": "Hot Water Rating",
                "value": float(load_ac["sizeW"]),
                "unit": "W",
                "device_name": "",
                "device_serial": dev_serial,
                "device_type": dev_type,
                "channel_name": hw_ch or "",
            })

        # Solar inverter info
        sspec = parsed.get("sspecDevices")
        if isinstance(sspec, list):
            for inv in sspec:
                if isinstance(inv, dict):
                    mfg = inv.get("mfg", "")
                    model = inv.get("model", "")
                    rating = inv.get("wattRating")
                    if mfg or model:
                        label = f"{mfg} {model}".strip()
                        if rating:
                            label += f" ({rating} W)"
                        results.append({
                            "name": f"{dev_name} Solar Inverter",
                            "label": "Solar Inverter",
                            "value": label,
                            "unit": None,
                            "device_name": "",  # site-level, no actor match
                            "device_serial": "",
                        })

        # EVSE current limit
        current_limit = parsed.get("currentLimit")
        if current_limit is not None:
            results.append({
                "name": f"{dev_name} Max Current",
                "label": "Max Current",
                "value": float(current_limit),
                "unit": "A",
                "device_name": dev_name,
                "device_serial": dev_serial,
                "device_type": dev_type,
            })

        # Battery stats (max charge/discharge rate, estimated capacity)
        bstats = parsed.get("batteryStats")
        if isinstance(bstats, list):
            for bs in bstats:
                if not isinstance(bs, dict):
                    continue
                bat_id = bs.get("actorId", "")
                for field_key, label, unit in [
                    ("maxChargeRateW", "Max Charge Rate", "W"),
                    ("maxDischargeRateW", "Max Discharge Rate", "W"),
                    ("estimatedCapacityWh", "Estimated Capacity", "Wh"),
                ]:
                    val = bs.get(field_key)
                    if val is not None:
                        results.append({
                            "name": f"{bat_id} {label}",
                            "label": label,
                            "value": float(val),
                            "unit": unit,
                            "device_name": dev_name,
                            "actor_id": bat_id,
                        })

    return results

