"""Diagnostics support for Smatch Solar.

Provides ``async_get_config_entry_diagnostics`` so users can download a
sanitized snapshot of all cached API responses from Settings → Devices &
Services → Smatch Solar → ⋮ → Download diagnostics."""

from __future__ import annotations

import time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import DOMAIN


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry,
) -> dict[str, Any]:
    """Return a diagnostics snapshot for the Smatch Solar integration.

    Captures all cached API responses plus connection state so we can
    help customers with different site configurations.
    """
    entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    client = entry_data.get("client")
    push_coordinator = entry_data.get("push_coordinator")

    diag: dict[str, Any] = {
        "diagnostics_at": time.time(),
        "entry": {
            "entry_id": entry.entry_id,
            "title": entry.title,
            "domain": entry.domain,
            "host": entry.data.get("host"),
            "username": entry.data.get("username"),
        },
    }

    if client is None:
        diag["client"] = None
        return diag

    # Connection state
    diag["connection"] = {
        "host": client.host,
        "location_id": client.location_id,
        "requires_reauth": client.requires_reauth,
        "socketio_connected": (
            client._sio is not None
            and client._ws_task is not None
            and not client._ws_task.done()
        ),
        "conn_loop_exhausted": client._conn_loop_exhausted,
        "energy_task_running": (
            client._energy_task is not None
            and not client._energy_task.done()
        ),
    }

    # Cached REST responses (full raw — these are the site-specific
    # data we need to help debug different setups). Address fields are
    # redacted so the diagnostics file is safe to share.
    diag["cached_responses"] = {
        "locations": _redact_addresses(_safe_serialize(client._locations)),
        "devices": _safe_serialize(client._devices),
        "actors": _safe_serialize(client._actors),
        "energy_cache": _safe_serialize(client._energy_cache),
    }

    # Latest live event (from coordinator data). The ``raw`` dict is the
    # original Socket.IO event payload — already JSON-serializable.
    if push_coordinator is not None and push_coordinator.data is not None:
        live = push_coordinator.data
        diag["last_event"] = _safe_serialize(
            live.raw if hasattr(live, "raw") else live
        )
    else:
        diag["last_event"] = None

    # Raw Socket.IO events from the client's diagnostic ring buffer
    # (last 100 events of all types, not just "event").
    diag_events = getattr(client, "_diag_events", None)
    if diag_events:
        diag["recent_events"] = {
            "count": len(diag_events),
            "events": list(diag_events),   # full 100, not truncated
        }
    else:
        diag["recent_events"] = None

    # Raw /data/datakwh responses (last 10).
    diag_energy = getattr(client, "_diag_energy", None)
    if diag_energy:
        diag["recent_energy_polls"] = {
            "count": len(diag_energy),
            "responses": list(diag_energy),
        }
    else:
        diag["recent_energy_polls"] = None

    # ---- HA entity ↔ API mapping (recorded at setup time) ------------
    diag["ha_entity_mappings"] = entry_data.get("ha_entity_mappings", [])

    return diag


def _redact_addresses(data: Any) -> Any:
    """Replace address-related string fields with ``[redacted]``.

    Walks dicts recursively and redacts any key that looks like a
    street address or geocoded location string. Keeps lat/lng and
    timezone — those are useful for debugging but not identifying."""
    _ADDRESS_KEYS = frozenset({
        "address", "address1", "address2",
        "geoFormattedAddress", "geoSearchUsed",
    })
    _ROUND_KEYS = frozenset({"lat", "lng", "geoLat", "geoLng"})
    if data is None:
        return None
    if isinstance(data, dict):
        result: dict[str, Any] = {}
        for k, v in data.items():
            if k in _ADDRESS_KEYS:
                result[k] = "[redacted]"
            elif k in _ROUND_KEYS and isinstance(v, (int, float)):
                result[k] = round(v, 1)
            else:
                result[k] = _redact_addresses(v)
        return result
    if isinstance(data, list):
        return [_redact_addresses(v) for v in data]
    return data


def _safe_serialize(obj: Any) -> Any:
    """Coerce an object to a JSON-safe form, truncating strings if needed."""
    if obj is None:
        return None
    if isinstance(obj, (bool, int, float, str)):
        if isinstance(obj, str) and len(obj) > 5000:
            return obj[:5000] + "..."
        return obj
    if isinstance(obj, dict):
        return {str(k): _safe_serialize(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_safe_serialize(v) for v in obj]
    if hasattr(obj, "to_dict"):
        return _safe_serialize(obj.to_dict())
    return str(obj)
