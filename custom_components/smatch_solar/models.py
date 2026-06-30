"""Typed models for the Catch Monocle API.

The live Socket.IO ``event`` payload is the single source of truth for both
power flow and controllable device schemas. ``parse_event`` turns the raw dict
into the dataclasses below.

See llm_discoveries.md for the full reverse-engineering notes.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace as _dc_replace
from typing import Any


# ---- override schema -------------------------------------------------------

@dataclass(frozen=True)
class OverrideField:
    """One writable field of an actor's override (from controllable[].override.fields)."""
    id: str
    type: str                     # "choose" | "number" | "arrayOfString"
    mandatory: bool
    current_value: Any = None
    value_list: list[str] | None = None
    min_value: float | None = None
    max_value: float | None = None
    description: str | None = None

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "OverrideField":
        return cls(
            id=d.get("id"),
            type=d.get("type"),
            mandatory=bool(d.get("mandatory", False)),
            current_value=d.get("currentValue"),
            value_list=list(d["valueList"]) if d.get("valueList") else None,
            min_value=d.get("minValue"),
            max_value=d.get("maxValue"),
            description=d.get("description"),
        )


@dataclass(frozen=True)
class OverrideSchema:
    """The set of writable fields for one actor class (e.g. SCR_EVSE, SCR_BATT)."""
    name: str                              # e.g. "SCR_EVSE"
    fields: tuple[OverrideField, ...]

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> "OverrideSchema | None":
        if not d:
            return None
        return cls(
            name=d.get("name", ""),
            fields=tuple(OverrideField.from_dict(f) for f in d.get("fields", [])),
        )

    def field(self, field_id: str) -> OverrideField | None:
        for f in self.fields:
            if f.id == field_id:
                return f
        return None

    def validate_values(self, values: dict[str, Any]) -> list[str]:
        """Return a list of human-readable validation errors (empty = ok)."""
        errors: list[str] = []
        by_id = {f.id: f for f in self.fields}
        # mandatory fields must be present
        for f in self.fields:
            if f.mandatory and f.id not in values and f.current_value is None:
                errors.append(f"missing mandatory field '{f.id}'")
        for key, val in values.items():
            f = by_id.get(key)
            if f is None:
                errors.append(f"unknown field '{key}'")
                continue
            if f.type == "choose":
                if f.value_list and val not in f.value_list:
                    errors.append(
                        f"'{key}'={val!r} not in {f.value_list}"
                    )
            elif f.type == "number":
                if not isinstance(val, (int, float)) or isinstance(val, bool):
                    errors.append(f"'{key}' must be a number, got {type(val).__name__}")
                    continue
                if f.min_value is not None and val < f.min_value:
                    errors.append(f"'{key}'={val} < min {f.min_value}")
                if f.max_value is not None and val > f.max_value:
                    errors.append(f"'{key}'={val} > max {f.max_value}")
            elif f.type == "arrayOfString":
                if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
                    errors.append(f"'{key}' must be a list[str]")
                elif f.value_list and any(x not in f.value_list for x in val):
                    errors.append(f"'{key}' has entries outside {f.value_list}")
        return errors

    def build_override(self, values: dict[str, Any],
                       valid_until: int | None = None) -> dict[str, Any]:
        """Build the override dict for /data/saveOverride.

        Fills in current_value for any mandatory field not supplied. Adds
        validUntil only if given (omit = infinite override). Raises
        ValueError if validation fails.
        """
        full: dict[str, Any] = {}
        for f in self.fields:
            if f.id in values:
                full[f.id] = values[f.id]
            elif f.mandatory and f.current_value is not None:
                full[f.id] = f.current_value
        full.update(values)
        if valid_until is not None:
            full["validUntil"] = valid_until
        errors = self.validate_values(full)
        if errors:
            raise ValueError("invalid override: " + "; ".join(errors))
        return full


# ---- controllable device ---------------------------------------------------

@dataclass(frozen=True)
class ControllableDevice:
    """One entry under controllable.<CLASS>[] in the live event."""
    key: str                          # class key: BATT | EVSE | AC | ...
    id: str                           # actor id, e.g. "BAT.SR.90001_1"
    name: str
    pwr: float | None
    state: str | None
    soc: float | None                 # BATT only
    channel_id: Any = None
    schedule_id: Any = None
    schedules: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    override_schema: OverrideSchema | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ControllableDevice":
        return cls(
            key=d.get("key", ""),
            id=d.get("id", ""),
            name=d.get("name", ""),
            pwr=_num(d.get("pwr")),
            state=d.get("state"),
            soc=_num(d.get("soc")),
            channel_id=d.get("channelID"),
            schedule_id=d.get("scheduleID"),
            schedules=tuple(d.get("schedules", []) or []),
            override_schema=OverrideSchema.from_dict(d.get("override")),
            raw=d,
        )


@dataclass(frozen=True)
class Channel:
    channel_name: str
    channel_pwr: float | None
    channel_type: str

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Channel":
        # Two key conventions exist in the event payload:
        #   top-level channels[]:  channelName / channelPWR / channelType
        #   phyDev[].channels[]:   name / (no pwr) / type
        return cls(
            channel_name=d.get("channelName") or d.get("name") or "",
            channel_pwr=_num(d.get("channelPWR")),
            channel_type=d.get("channelType") or d.get("type") or "",
        )


# ---- site import/export limits (csip) ------------------------------------

@dataclass(frozen=True)
class SiteLimits:
    """Site-level import/export caps from the ``csip`` field.

    - ``active_import_w``: max grid import in watts (e.g. 15000).
    - ``active_control_w``: export control target in watts; **negative** means
      export (e.g. -5000 = 5 kW export cap, the classic AU DNSP limit).
    """
    active_import_w: float | None
    active_control_w: float | None

    @property
    def import_limit_w(self) -> float | None:
        return self.active_import_w

    @property
    def export_limit_w(self) -> float | None:
        """Export cap as a positive number of watts, or None if unlimited."""
        if self.active_control_w is None:
            return None
        return abs(self.active_control_w)

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> "SiteLimits | None":
        if not d:
            return None
        return cls(
            active_import_w=_num(d.get("activeImportW")),
            active_control_w=_num(d.get("activeControlW")),
        )


# ---- physical device (phyDev) -------------------------------------------

@dataclass(frozen=True)
class PhysicalDevice:
    id: str
    name: str
    online: bool
    outputs: tuple[dict[str, Any], ...]
    channels: tuple[Channel, ...]

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "PhysicalDevice":
        return cls(
            id=d.get("id", ""),
            name=d.get("name", ""),
            online=bool(d.get("online", False)),
            outputs=tuple(d.get("outputs", []) or []),
            channels=tuple(Channel.from_dict(c) for c in d.get("channels", []) or []),
        )


# ---- power flow + live event ----------------------------------------------

@dataclass(frozen=True)
class PowerFlow:
    mains: float | None        # grid; +ve import, -ve export
    solar: float | None        # generation
    house: float | None        # consumption
    battery: float | None      # +ve discharge, -ve charge (HA convention)
    channels: tuple[Channel, ...]

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "PowerFlow":
        bp = _num(d.get("batteryPWR"))
        return cls(
            mains=_num(d.get("mainsPWR")),
            solar=_num(d.get("solarPWR")),
            house=_num(d.get("housePWR")),
            battery=-bp if bp is not None else None,
            channels=tuple(Channel.from_dict(c) for c in d.get("channels", []) or []),
        )


@dataclass(frozen=True)
class LiveEvent:
    """Parsed payload of the Socket.IO ``event`` message."""
    power: PowerFlow
    controllable: tuple[ControllableDevice, ...]   # flattened across all classes
    by_class: dict[str, tuple[ControllableDevice, ...]]  # keyed by class "BATT" etc.
    site_limits: SiteLimits | None
    physical_devices: tuple[PhysicalDevice, ...]
    device_count: int | None
    message: str | None
    retailer_message: str | None
    raw: dict[str, Any]

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "LiveEvent":
        controllable_raw = d.get("controllable") or {}
        by_class: dict[str, tuple[ControllableDevice, ...]] = {}
        flat: list[ControllableDevice] = []
        for cls_key, entries in controllable_raw.items():
            devs = tuple(ControllableDevice.from_dict(e) for e in entries or [])
            # The API reports battery power with +ve = charge;
            # Home Assistant's convention is +ve = discharge.
            if cls_key == "BATT":
                devs = tuple(
                    _dc_replace(d, pwr=-d.pwr) if d.pwr is not None else d
                    for d in devs
                )
            by_class[cls_key] = devs
            flat.extend(devs)
        return cls(
            power=PowerFlow.from_dict(d),
            controllable=tuple(flat),
            by_class=by_class,
            site_limits=SiteLimits.from_dict(d.get("csip")),
            physical_devices=tuple(
                PhysicalDevice.from_dict(p) for p in d.get("phyDev", []) or []
            ),
            device_count=d.get("deviceCount"),
            message=d.get("message"),
            retailer_message=d.get("retailerMessage"),
            raw=d,
        )

    def device(self, actor_id: str) -> ControllableDevice | None:
        for d in self.controllable:
            if d.id == actor_id:
                return d
        return None


def parse_event(data: Any) -> LiveEvent:
    """Parse a raw Socket.IO ``event`` payload (dict) into a LiveEvent."""
    if not isinstance(data, dict):
        raise TypeError(f"expected dict, got {type(data).__name__}")
    return LiveEvent.from_dict(data)


def _num(v: Any) -> float | None:
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# ---- energy history (data24 / datakwh) ------------------------------------
#
# Two **distinct** shapes captured 2026-06-27 (llm_discoveries.md §10):
#
# `/data/data24`  units=W (avg power / 5-min bucket, same sign as live event)
#   {success, result: {xAxis: [epoch_ms, ...],
#                       seriesList: [{name, data: [num|None, ...]}, ...]}}
#   series: Solar / Total Consumption / Export-Import / Battery /
#           SOC (nested [{name, data}]) / Export Limit / Import Limit /
#           Hot Water
#
# `/data/datakwh`  units=Wh (energy per DAY/HOUR bucket)
#   {success, result: {xAxis: ["dd-mm-yyyy", ...],
#                       seriesList: [{name, totalWh, dataWh: [num, ...]}, ...]}}
#   series: Solar / Export / Import / Total Consumption / Consumed Solar
#   A `-1` reading in `totalWh`/`dataWh` is a *phantom* (e.g. disconnected
#   panels, ~0 Wh), not a sentinel — preserved as-is by the faithful helpers
#   and folded into `abs()` by `meter_wh()`.
#
# Times are epoch-ms UTC; the site is GMT+10, so the first bucket of a data24
# day-capture (00:00 UTC) is 10:00 local — peak solar, not midnight.
# Both share the `{success, result:{xAxis, seriesList}}` wrapper but differ
# in units, bucket granularity, and the per-series field name (`data` vs
# `dataWh`+`totalWh`). Modelled with one shared `EnergySeries`+
# `EnergyHistory`, with helpers that know which units apply.

DATA24_SERIES_NAMES = (
    "Solar", "Total Consumption", "Export/Import", "Battery",
    "SOC", "Export Limit", "Import Limit", "Hot Water",
)
DATAKWH_SERIES_NAMES = (
    "Solar", "Export", "Import", "Total Consumption", "Consumed Solar",
)
# data24 series whose sign convention matches a live-event power field.
DATA24_TO_LIVE_SIGN = {
    "Export/Import": "mains",   # + = import, - = export
    "Battery": "battery",       # + = charge, - = discharge
}
# datakwh series whose `totalWh` is **signed** (≤ 0 for Export).
DATAKWH_SIGNED = {"Export"}


@dataclass(frozen=True)
class EnergySeries:
    """One named series from a `data24`/`datakwh` ``seriesList``.

    ``data`` holds the per-bucket values: W for data24 (with ``None`` for
    no-data future buckets, or nested ``[{name, data}]`` for SOC); Wh for
    datakwh (aligned 1:1 with the string ``xAxis`` labels). ``total_wh`` is
    the datakwh `totalWh` (window sum); ``None`` for data24 series.
    """
    name: str
    data: tuple[Any, ...]
    total_wh: float | None = None

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "EnergySeries":
        # data24 series: {name, data}. (datakwh path uses from_datakwh.)
        return cls(name=d.get("name", ""),
                  data=tuple(d.get("data", []) or []),
                  total_wh=_num(d.get("totalWh")))

    @classmethod
    def from_datakwh(cls, d: dict[str, Any]) -> "EnergySeries":
        # datakwh series: {name, totalWh, dataWh}
        return cls(name=d.get("name", ""),
                  data=tuple(d.get("dataWh", []) or []),
                  total_wh=_num(d.get("totalWh")))

    def numeric(self) -> tuple[float | None, ...]:
        """Flat numeric view (``None`` for non-numeric entries). For the nested
        SOC series this flattens the *first* sub-series."""
        if self.data and isinstance(self.data[0], dict):
            sub = self.data[0]
            inner = sub.get("data", []) if isinstance(sub, dict) else []
            return tuple(_num(x) for x in inner)
        return tuple(_num(x) for x in self.data)

    @property
    def is_nested(self) -> bool:
        return bool(self.data) and isinstance(self.data[0], dict)

    def nested_subseries(self) -> tuple[tuple[str, tuple[Any, ...]], ...]:
        if not self.is_nested:
            return ()
        return tuple(
            (sub.get("name", ""), tuple(sub.get("data", []) or []))
            for sub in self.data if isinstance(sub, dict)
        )


@dataclass(frozen=True)
class EnergyHistory:
    """A parsed `/data/data24` or `/data/datakwh` response.

    ``summary_level`` is None for data24, or "DAY"/"HOUR"/... for datakwh.
    ``x_axis_is_epoch`` distinguishes data24 (true) from datakwh (false).
    """
    success: bool
    x_axis: tuple[Any, ...]
    x_axis_is_epoch: bool
    series: tuple[EnergySeries, ...]
    summary_level: str | None
    raw: dict[str, Any]

    @classmethod
    def from_response(cls, resp: Any,
                      summary_level: str | None = None) -> "EnergyHistory":
        """Parse the upstream response. Accepts:
          - bare Catch response:     ``{success, result:{xAxis, seriesList}}``
          - proxy forward envelope:  ``{request, result:{success, result:{...}}}``
          - already-unpacked:        ``{xAxis, seriesList}``
        Detects datakwh by the presence of `dataWh`/`totalWh` per series and
        routes through the right builder so the parsed `EnergySeries.data` is
        Wh-aligned for datakwh and W-aligned for data24.
        """
        if not isinstance(resp, dict):
            raise TypeError(f"expected dict, got {type(resp).__name__}")
        inner = resp
        # proxy forward envelope {request, result:{success, result:{...}}}
        if "seriesList" not in inner and "success" not in inner \
                and "result" in inner and isinstance(inner["result"], dict) \
                and "success" in inner["result"]:
            inner = inner["result"]
        # bare Catch response {success, result:{xAxis, seriesList}}
        if "success" in inner and isinstance(inner.get("result"), dict) \
                and "seriesList" in inner["result"]:
            success = bool(inner.get("success", True))
            result = inner["result"]
        elif "seriesList" in inner:
            success = True
            result = inner
        else:
            success = bool(inner.get("success", True))
            result = inner.get("result") or {}
            if "seriesList" not in result:
                result = inner
        xa = tuple(result.get("xAxis", []) or [])
        x_epoch = bool(xa) and isinstance(xa[0], (int, float))
        raw_sl = result.get("seriesList", []) or []
        is_kwh = bool(raw_sl) and any("dataWh" in s for s in raw_sl
                                      if isinstance(s, dict))
        builder = EnergySeries.from_datakwh if is_kwh else EnergySeries.from_dict
        series = tuple(builder(s) for s in raw_sl)
        return cls(success=success, x_axis=xa, x_axis_is_epoch=x_epoch,
                   series=series, summary_level=summary_level,
                   raw=result)

    def series_for(self, name: str) -> EnergySeries | None:
        for s in self.series:
            if s.name == name:
                return s
        return None

    def is_data24(self) -> bool:
        """True if this looks like a data24 response (epoch x_axis, W)."""
        return self.x_axis_is_epoch and self.summary_level is None

    def is_datakwh(self) -> bool:
        """True if this looks like a datakwh response (string labels, Wh)."""
        return (self.summary_level is not None
                or (not self.x_axis_is_epoch and bool(self.series)
                    and self.series[0].total_wh is not None))

    # ---- data24 helpers (W) ----------------------------------------------

    @property
    def bucket_minutes(self) -> float | None:
        """Minutes between consecutive epoch-ms buckets, or None (datakwh / <2 pts)."""
        if not self.x_axis_is_epoch or len(self.x_axis) < 2:
            return None
        return (self.x_axis[1] - self.x_axis[0]) / 60_000.0

    def integrate_kwh(self, series_name: str) -> float | None:
        """data24 only — kWh integrated from W per bucket:
        ``kWh = sum(W_i × bucket_minutes / 60 / 1000)``. ``None`` for datakwh
        or absent/nested series."""
        bm = self.bucket_minutes
        if bm is None:
            return None
        s = self.series_for(series_name)
        if s is None or s.is_nested:
            return None
        return sum((v or 0.0) * bm / 60.0 / 1000.0 for v in s.numeric())

    def energy_totals_kwh(self) -> dict[str, float | None]:
        """data24 kWh totals for the main power series. Sign conventions match
        the live event (mains +ve=import/-ve=export, battery +ve=charge/-ve=
        discharge). import/export and charge/discharge are split **per
        bucket** so a battery that both charges and discharges in the window
        reports both in full. Returns all ``None`` for datakwh (use
        :meth:`totals_wh`)."""
        bm = self.bucket_minutes
        keys = ("solar", "import_kwh", "export_kwh", "house_consumption",
                "battery_charge_kwh", "battery_discharge_kwh", "hot_water")
        if bm is None:
            return {k: None for k in keys}

        def pos_neg(name: str) -> tuple[float, float] | None:
            s = self.series_for(name)
            if s is None or s.is_nested:
                return None
            p = n = 0.0
            for v in s.numeric():
                if v is None:
                    continue
                kwh = v * bm / 60.0 / 1000.0
                if v >= 0:
                    p += kwh
                else:
                    n += -kwh
            return p, n

        mains = pos_neg("Export/Import")
        batt = pos_neg("Battery")
        return {
            "solar": self.integrate_kwh("Solar"),
            "import_kwh": mains[0] if mains else None,
            "export_kwh": mains[1] if mains else None,
            "house_consumption": self.integrate_kwh("Total Consumption"),
            "battery_charge_kwh": batt[0] if batt else None,
            "battery_discharge_kwh": batt[1] if batt else None,
            "hot_water": self.integrate_kwh("Hot Water"),
        }

    # ---- datakwh helpers (Wh) -------------------------------------------

    def totals_wh(self) -> dict[str, float | None]:
        """datakwh Wh totals per series from ``totalWh`` (window total) — the
        faithful Catch view, signed. Returns ``{solar_wh, import_wh,
        export_wh, total_consumption_wh, consumed_solar_wh}`` — Wh, or None
        where the series is absent. `-1` is a *phantom* reading (≈0 Wh, e.g.
        broken panels), NOT a sentinel — preserved as `-1.0` here; use
        :meth:`meter_wh` for the HA-facing ``abs()`` view. Returns all None
        for data24 (use :meth:`energy_totals_kwh`).
        """
        name_map = {"Solar": "solar_wh", "Import": "import_wh",
                   "Export": "export_wh",
                   "Total Consumption": "total_consumption_wh",
                   "Consumed Solar": "consumed_solar_wh"}
        out: dict[str, float | None] = {}
        for s in self.series:
            key = name_map.get(s.name)
            if key is None:
                continue
            out[key] = s.total_wh
        for k in name_map.values():
            out.setdefault(k, None)
        return out

    def bucket_wh(self, series_name: str) -> tuple[float | None, ...]:
        """datakwh per-bucket Wh from ``dataWh`` for a series — the faithful
        Catch view (signed; `-1` phantom values preserved). Empty tuple if
        the series is absent or nested."""
        s = self.series_for(series_name)
        if s is None or s.is_nested:
            return ()
        return s.numeric()

    def meter_wh(self, series_name: str) -> float | None:
        """The HA-facing daily meter value for a `datakwh` series, in Wh,
        ready for ``state_class=total_increasing``. Just ``abs(totalWh)``.

        Confirmed against a real capture:
        - `Export totalWh = -38`       → 38 Wh produced (signed ≤0, abs)
        - `Solar totalWh = -1`         → 1 Wh — a phantom reading from the
          disconnected panels, ≈0. Not a sentinel; `abs()` treats it the
          same as every other value.
        - `Consumed Solar totalWh = 0` → 0 Wh (battery-only / no panels)

        So there's **no special case**: `totalWh` is authoritative for every
        value Catch returns, including phantom `-1`. ``abs()`` is the one
        rule for every series — signed `Export` becomes produced energy,
        non-negative series are unaffected, a phantom sign anywhere can't
        produce phantom energy in HA. Export is monotonic downward within a
        day (confirmed); assume the same monotonic-upward for the
        non-negative series, so every meter is monotonic-increasing in
        magnitude and reset-safe at local midnight.

        Returns ``None`` only when the series is absent or nested.
        """
        s = self.series_for(series_name)
        if s is None or s.is_nested:
            return None
        return None if s.total_wh is None else abs(s.total_wh)


def parse_data24(resp: Any) -> EnergyHistory:
    """Parse a `/data/data24` response (raw upstream or proxy forward envelope).
    ``summary_level`` is set to None."""
    return EnergyHistory.from_response(resp, summary_level=None)


def parse_datakwh(resp: Any, summary_level: str = "DAY") -> EnergyHistory:
    """Parse a `/data/datakwh` response (raw upstream or proxy forward
    envelope) with the given ``summary_level``."""
    return EnergyHistory.from_response(resp, summary_level=summary_level)


# ---- energy history request window ----------------------------------------
#
# The Monocle app builds the `datakwh`/`data24` request window from the
# site's local timezone (geoTz / geoTzOffsetSec from /data/locations), so
# the calendar-day boundary lands at the user's local midnight — e.g. for
# a GMT+10 site, `T14:00:00.000Z` is 00:00 AEST. Compute the same here using
# the reported offset only (no zoneinfo/tzdata dep — the app uses the offset
# it reported, not a tz database). DST-robustness is the app's concern: at
# a DST transition the offset in /data/locations changes and we follow it.

import datetime as _dt


def _local_midnight_as_utc(date: _dt.date, tz_offset_sec: int) -> _dt.datetime:
    """Midnight of *date* in the site-tz, expressed as a tz-aware UTC datetime.

    For +10h and date=2026-03-23 → 2026-03-22T14:00:00Z (matches the app).
    """
    utc_midnight = _dt.datetime(date.year, date.month, date.day,
                                tzinfo=_dt.timezone.utc)
    return utc_midnight - _dt.timedelta(seconds=tz_offset_sec)


def datakwh_window(now_utc: _dt.datetime | None = None,
                   tz_offset_sec: int = 36000,
                   days: int = 1) -> tuple[str, str]:
    """Build a `datakwh` request window like the app: ``[local midnight today,
    local midnight today + days)`` in site-tz, expressed as UTC ISO-Z strings.

    ``days=1`` is the single-day meter window (matches the app's DAY poll).
    ``days=N`` requests the trailing N days. Returns ``(dateFrom, dateTo)``.

    >>> datakwh_window(now_utc=datetime(2026,6,27,5,0,tzinfo=utc), days=1)
    ('2026-06-26T14:00:00.000Z', '2026-06-27T14:00:00.000Z')  # for +10
    """
    now = now_utc or _dt.datetime.now(_dt.timezone.utc)
    # "today" in the site-tz = now_utc shifted by the offset (UTC + offset)
    local_now = now + _dt.timedelta(seconds=tz_offset_sec)
    today_local = local_now.date()
    date_from = _local_midnight_as_utc(today_local, tz_offset_sec)
    date_to = _local_midnight_as_utc(
        today_local + _dt.timedelta(days=days), tz_offset_sec)
    return _iso_z(date_from), _iso_z(date_to)


def _iso_z(dt: _dt.datetime) -> str:
    return dt.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
