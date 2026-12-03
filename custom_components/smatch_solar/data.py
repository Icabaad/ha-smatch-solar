"""Runtime data for Smatch Solar."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class SmatchSolarData:
    """Per-entry objects stored in hass.data[DOMAIN][entry_id]."""

    client: Any
    push_coordinator: Any
    energy_coordinator: Any
    tasks: list[Any] = field(default_factory=list)
    # Filled in by the sensor platform; read by diagnostics.
    ha_entity_mappings: list[dict[str, Any]] = field(default_factory=list)
