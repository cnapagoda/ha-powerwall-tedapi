# evcc

[evcc](https://evcc.io) charges your car from surplus solar and cheap prices, and can keep the home battery from emptying into the car or charge it when the grid is cheap. Its Home Assistant meter controls the battery through five scripts, which drive the Powerwall with [battery dispatches](actions.md#battery-dispatch-start-here).

> ⚠️ Battery dispatch may affect your warranty. Read [Safety](safety.md) first.

## Setup

1. **Signed connection.** Battery dispatch works best over the signed (v1r) connection; a cloud-only entry with battery commands through Tesla's cloud works too, each command a cloud request. See [Setup](setup.md).
2. **Add the scripts** from [`examples/evcc_scripts.yaml`](../examples/evcc_scripts.yaml) to `scripts.yaml` and reload scripts. Set `power_watts` in the charge and discharge scripts to what your Powerwall can do (one Powerwall 3: 10,000 W), and no more than **Largest dispatch power** in the integration options.
3. **Turn on Grid charging** (or the option **Turn on grid charging for a charge**), so evcc's battery charge can draw from the grid.
4. **Connect evcc to Home Assistant** as described in [evcc's Home Assistant docs](https://docs.evcc.io/en/meters/home-assistant), and add the meters to `evcc.yaml`:

```yaml
meters:
  - name: grid
    type: template
    template: homeassistant
    usage: grid
    uri: http://homeassistant.local:8123
    power: sensor.powerwall_tedapi_grid_power          # + importing
  - name: pv
    type: template
    template: homeassistant
    usage: pv
    uri: http://homeassistant.local:8123
    power: sensor.powerwall_tedapi_solar_power
  - name: powerwall
    type: template
    template: homeassistant
    usage: battery
    uri: http://homeassistant.local:8123
    power: sensor.powerwall_tedapi_battery_power       # + discharging
    soc: sensor.powerwall_tedapi_battery_level
    capacity: 13.5                                     # total kWh: 13.5 for each Powerwall and Expansion Pack, added up
    modeNormal: script.powerwall_evcc_normal
    modeHold: script.powerwall_evcc_hold
    modeCharge: script.powerwall_evcc_charge
    modeHoldCharge: script.powerwall_evcc_hold_charge
    modeDischarge: script.powerwall_evcc_discharge

site:
  meters:
    grid: grid
    pv: [pv]
    battery: [powerwall]
```

Adjust the entity IDs if yours differ (see [conventions](README.md#conventions-in-these-pages)).

## Notes

- **Hold** keeps the battery idle at 0 W: it neither discharges nor charges, so surplus solar goes to the car, the house or the grid while it lasts. evcc only asks that the battery doesn't discharge: to let surplus solar still charge it, call [`freeze_battery`](actions.md#tesla_tedapifreeze_battery) with `charge_only` in the hold script instead.
- **Hold charge** covers the house from the battery but never charges it (`freeze_battery` with `discharge_only`), so surplus solar goes to the car or the grid.
- evcc calls a script only when its mode changes, so each dispatch runs for up to 24 hours until the next mode ends it. A charge also ends at 100 % and a discharge at the backup reserve. If evcc stops while a mode is on, run **Powerwall - evcc normal** or press **Stop battery dispatch**.
