# Changelog

## 0.1.1 — Sub-device mapping fixes + hotfix

- Fixed duplicate "Hot Water" devices: hot water ratings now land on the
  HW actor sub-device instead of a separate channel sub-device
- Eliminated missing-translation log spam by removing unused
  `translation_key` from static sensor descriptions
- Fixed listener leak on unload

## 0.1.0 — Initial release

First public release. Focused on gathering feedback and diagnostics from
real-world sites before building device controls.

### Sensors

**Real-time power (~3s via websocket):**
- Mains, Solar, House, Battery power (W)
- Per-device channel power (W)
- Site import/export limits (W)

**Battery:**
- State of Charge (%)
- State (free-form: CHARGING, DISCHARGING, IDLE, etc.)
- Charge energy, discharge energy (kWh, total increasing — Energy Dashboard compatible)

**Per-device state:**
- EV charger state (CHARGING, WAITING, etc.)
- Any other controllable device with a state field

**Energy (daily totals, ~60s polling):**
- Grid import, grid export (kWh)
- Solar yield, house consumption (kWh)
- Consumed solar (kWh)

**Diagnostic (entity_category=diagnostic):**
- Site address, timezone, latitude/longitude
- Hot water element rating (W)
- Solar inverter rating (W)
- EVSE max current rating (A)
- Battery charge/discharge rate ratings (W), estimated capacity (Wh)

**Device organization:**
- Main site device + sub-devices per controllable actor and channel group
- Serial numbers on all sub-devices for Energy Dashboard compatibility

### Controls

Not yet — coming in a future release once control schemas are validated
across multiple sites. EV charger, hot water, and battery controls planned.

### Installation

Via HACS custom repository:
`https://github.com/simonsays11/ha-smatch-solar`

### Feedback

Please send diagnostics! See the README for how — GitHub issue or email.
Every site helps us fix bugs and build controls faster.
