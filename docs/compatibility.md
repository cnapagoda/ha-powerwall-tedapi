# Compatibility

What works depends on the Powerwall model and firmware. This page lists what is known. **It grows with your reports:** if you run the integration on hardware or firmware not listed here, please send a [hardware report](https://github.com/cnapagoda/ha-powerwall-tedapi/issues/new?template=hardware_report.yml).

## Models

| Model | Status | Notes |
|---|---|---|
| **Powerwall 3** | ✅ Tested by the maintainer | Signed connection over the home network; firmware 26.x (26.34.3 and 26.42.2 by the maintainer; 26.42.2-s by a user with an Expansion Pack: all six solar inputs, both fans, a local backup reserve change, thanks [@shaggyblue](https://github.com/shaggyblue)). Built-in solar inputs, fans, per-pack wear counters. |
| **Powerwall 3 with Expansion Packs** | ✅ Tested by the maintainer | Each Expansion Pack gets its own capacity, temperature and health sensors, and **Battery health** and **Battery full capacity** count every pack. Packs added later appear by themselves. |
| **Powerwall 2 / Powerwall+** | 🟡 Less tested | Signed access works if the firmware supports it; tested on firmware 26.34.2 with a Backup Gateway 1. The Wi-Fi password connection gives readings. Some readings differ (see below). |
| Backup Gateway 1 (part number `1118431-…`) | 🟡 Less tested | Recognised at setup: it sends the password unchanged instead of its last 5 characters. On the tested unit that was the Legacy password set in the Tesla One app, entered as the gateway password. Other gateways that only take the full password are found too: setup tries it when the last 5 characters are refused. Tested with a Powerwall 2 on firmware 26.34.2 over the signed connection on the home network: key registration, readings, operation mode, backup reserve, grid charging, export, Storm Watch, every battery dispatch mode including `charge_to` / `discharge_to`, max backup, and going off-grid with both the timed and the manual reconnect (thanks [@BJReplay](https://github.com/BJReplay)). |
| Several Powerwall 3s on one gateway | 🟡 Tested by users | Four Powerwall 3s with a Backup Gateway 2 (firmware 26.34.3, gateway 26.34.1), signed connection over the home network: readings and totals for all four, and battery dispatch, which kept to the site import and export limits (thanks [@acbcarneiro](https://github.com/acbcarneiro)). With the [Wi-Fi fallback](setup.md#several-powerwalls) set, every follower appears with its own pack sensors (capacity, temperature, lifetime discharge). |
| Follower Powerwall 3s without the Wi-Fi fallback | 🟡 Not tested on a site with several | Listed from the gateway's configuration, each with a ***Pack* readings** sensor that says *Not read*. |
| Several gateways | 🟡 Expected to work | Add the integration once per gateway. |
| Powerwall 1 | ❓ Unknown | |

✅ tested by the maintainer · 🟡 tested by users or expected · ❓ unknown · ❌ doesn't work

## Features by model

| Feature | Powerwall 3 (with or without Expansion Packs) | Powerwall 2 / + |
|---|---|---|
| Power, battery level, energy counters, grid status | ✅ | ✅ |
| Settings over a signed connection | ✅ | 🟡 firmware dependent; operation mode, backup reserve, grid charging, export and Storm Watch tested on 26.34.2 |
| Signed connection without the customer login | 🟡 readings tested on 26.34.3, switched on and back off under **Reconfigure**; changing settings tested there with the library alone | ❓ not yet tried |
| Battery dispatch, `charge_to` / `discharge_to` | ✅ | 🟡 firmware dependent; every dispatch mode tested on 26.34.2 |
| Max backup | ✅ tested on 26.42.2: with **Grid charging** on it also charged from the grid, with it off it took nothing from the grid | 🟡 tested on 26.34.2 |
| Storm Watch events (**Backup event**) | ✅ a real Storm Watch event seen on 26.42.1 (thanks [@shaggyblue](https://github.com/shaggyblue)) | 🟡 the Storm Watch setting tested on 26.34.2; events ❓ |
| Go off-grid / reconnect | ✅ | 🟡 tested on 26.34.2 (timed and manual reconnect) |
| Off-grid to limit solar (`curtailment`) | 🟡 off-grid and the `curtailment_only` reconnect tested on 26.34.3; the solar limit itself not yet seen (the battery took all the solar) | ❓ |
| `freeze_battery` | ✅ both directions tested on 26.34.3 (`discharge_only` also with the home above solar) | ❓ |
| `discharge_to` with `follow_load` | ✅ tested on 26.42.2 (followed the house load, no export) | ❓ |
| Grid charging for a charge dispatch | ✅ tested on 26.34.3 (turned on, and off again when the dispatch ended) | ❓ |
| Solar input *A–F* sensors | ✅ built-in inverter | ❓ a Powerwall+ solar inverter may report them; reports welcome |
| Fan speeds | ✅ inverter fans A/B, with duty | 🟡 Powerwall+ only: one fan per solar inverter, with target speed. ❌ Powerwall 2 without the solar inverter: none |
| Per-pack lifetime discharge and cycles | ✅ | ❓ only if the gateway reports the counters |
| Minimum and maximum cell temperature per battery | — | 🟡 contributed by a Powerwall 2 owner (thanks [@aggiehouse](https://github.com/aggiehouse)); made only where the gateway reports them |
| Inverter temperatures | ✅ each Powerwall 3's inverter (heatsink doesn't change on some firmware) | 🟡 each Powerwall 2's inverter heatsink, where the gateway reports it; each battery's temperature comes from its thermal controller |
| Energy flows, round-trip efficiency, capacity trend | ✅ | ✅ |
| Per-phase voltage and meter sensors | ✅ where the gateway reports them | ✅ where the gateway reports them |
| Wall Connector and tariff sensors (cloud backup) | ✅ | ✅ |
| Writing the Tesla tariff (`set_tariff`) | ✅ written, read back and the original put back, through Tesla Fleet | ❓ reports welcome |
| VPP event sensors (cloud backup) | 🟡 seen through real VPP events on 26.42.2-s (thanks [@shaggyblue](https://github.com/shaggyblue)); the extra read at a listed event's start and end is new in 2.13.0 and not yet seen in an event | ❓ |
| The Tesla app's Self-powered and Energy value figures (cloud backup) | ✅ match the Tesla app with a Tesla account sign-in; with only Tesla Fleet, Energy value lags behind the app; Teslemetry not yet tried | ❓ reports welcome |
| Time-Based Control strategy | ✅ both choices taken and kept on 26.42.2; how much it changes charging isn't measured | ❓ reports welcome |
| Firmware updating, component firmware, Batteries connected | ✅ read on 26.42.2 with an Expansion Pack (a Powerwall 3 that is its own gateway); not yet watched during a firmware update | 🟡 **Firmware updating** only; not yet reported |
| Health checks (**Grid OK**, **Grid contactor closed**, …) and **Grid code** | ✅ read on 26.42.2 while on the grid | ❓ reports welcome |
| Home frequency | ✅ read on 26.42.2 (equal to the grid's while connected; not yet watched during an outage) | ❓ reports welcome |
| Solar input state | 🟡 not yet seen on a real system | — |
| An off-grid run started in the Tesla app isn't counted as an outage | 🟡 built from off-grid runs recorded on 26.42.2; a real outage hasn't happened since to check the other side | ❓ |
| Sudden capacity drop notice | 🟡 no real drop seen yet | 🟡 no real drop seen yet |
| Load programs (Backup Switch, smart breakers) | ❓ not tested on real hardware; reports welcome | ❓ |
| Go off-grid with `black_start` | ❓ not tested on a real Powerwall | ❓ |
| Battery dispatch and max backup through Tesla's cloud (cloud only, registered key) | ✅ tested on 26.42.2 | ❓ |
| Going off-grid through Tesla's cloud (cloud only, registered key) | ✅ tested on 26.42.2 (manual and timed reconnect) | ❓ |
| Network status and internet sensors | ✅ signed and Wi-Fi password connections | 🟡 over the Powerwall's Wi-Fi only (set a Wi-Fi fallback address on a signed connection) |
| Site import and export limits | ✅ read on 26.34.3; setting a limit not yet tested | ❓ reports welcome |
| Registered keys (list, remove) | ✅ on 26.34.3 | ❓ reports welcome |
| Battery calibration delay | ✅ on 26.42.2: a running calibration stopped and started again after the delay; also accepted on 26.34.3. The delays left aren't reported | ❓ reports welcome |
| Battery calibrating | ✅ on 26.34.3 and 26.42.2, from `CalibrationRequested`: start and end | ❓ reports welcome |
| Dropped-settings restore | ✅ seen and restored on firmware 26.x | ❓ |
| On-grid solar curtailment (experimental) | ❓ not tested on a real Powerwall | ❓ |

## Connection types

| Connection | Works on |
|---|---|
| Signed (v1r) over the home network | Powerwall 3; Powerwall 2 / + where the firmware supports it. |
| Signed over the Powerwall's Wi-Fi (fallback) | Same, when Home Assistant can reach `192.168.91.1`. |
| Wi-Fi password only | Powerwall 3 and Powerwall 2 / +, over the Powerwall's own Wi-Fi. Readings only, unless you add a cloud backup. |
| Signed, through Tesla's cloud (cloud only with a registered key, option) | Any Powerwall whose gateway Tesla's cloud can reach; readings every 5 minutes. Battery dispatch, max backup and going off-grid through it are options. Readings, battery dispatch, max backup and going off-grid tested on a Powerwall 3 (26.42.2) through the Owner API (for battery dispatch, Remote Service Access was opened and closed again by the integration). |
| Cloud only | Any Powerwall site Tesla's cloud lists with its gateway ID. Readings and settings were read from Tesla's servers for a Powerwall 3 with a Tesla account and with Tesla Fleet; the setup wizard, changing settings through the cloud and Teslemetry not yet tried there. The energy history (through the Owner API and Tesla Fleet) and the site info's extras were read from Tesla's servers for a Powerwall 3; the Wall Connector vehicle, Tesla's backup time and outage history not yet. |

## Regions

Nothing in the local connection depends on the region. The Tesla cloud parts (key registration, cloud backup, tariff) do:

| Region | Notes |
|---|---|
| North America, Europe, Asia-Pacific | No region-specific limits known. Please report what works for you, so this table can say more. |
| United Kingdom | Powerwall 3 on firmware 26.34.3, signed over the home network: key registration, readings and changing settings locally reported working (thanks [@meteosat007](https://github.com/meteosat007)). |
| China | Tesla's Fleet API isn't available there, so Tesla Fleet / Teslemetry can't be used. The Owner API path is untested. |

## Home Assistant

| Version | |
|---|---|
| 2026.1 or newer | Required. |
| 2026.3 or newer | Shows the integration's icon. |
| 2026.8 or newer | Entity IDs follow **Settings → System → Entity ID format** (area + device + entity by default). |

Only Home Assistant releases from the last 12 months are supported. The minimum version moves up over time, and older releases may stop working with a new version of this integration.

## Firmware

Tesla updates firmware on its own schedule. When the gateway reports a new version, the integration fires [`tesla_tedapi_firmware_updated`](events.md#tesla_tedapi_firmware_updated) and, on a signed connection, checks that signed access still works. If it stops working, a repair says so.

**In short, as of 2.14.0 (December 2026):**

- **Powerwall 3, firmware 26.34 to 26.42.2:** readings, settings, battery dispatch, max backup and going off-grid all work on the local connection.
- **Powerwall 3, firmware 27.2.0:** readings, settings and max backup work locally. The firmware refuses battery dispatch locally; with the option on, it goes through Tesla's cloud. One user's report so far.
- **Powerwall 2, firmware 26.34.2:** works over the signed connection with a Backup Gateway 1. One user's report.

| Firmware | Model | Status | Reported by |
|---|---|---|---|
| 27.2.0 | Powerwall 3 | ✅ Works with 2.11.0 and **Battery commands through Tesla's cloud when the firmware refuses them** on: the firmware refuses battery dispatch and resume locally (*operation not granted*), and they go through Tesla's cloud while Remote Service Access is on in the Tesla app. Max backup, operation mode, backup reserve, grid charging, grid export and Storm Watch work locally, and the key stays verified (#52). From 2.13.0 the grid connection is read in the form this firmware sends it; not yet seen in a real outage | [@stripybadger](https://github.com/stripybadger): refused locally on 2.9.1; works through Tesla's cloud with 2.11.0. The cloud path was found by [Teslemetry](https://github.com/Teslemetry) and brought to #52 by [edhull](https://github.com/edhull). |
| 26.42.2-s | Powerwall 3 + Expansion Pack, Backup Gateway 3, DC-coupled solar (US) | ✅ Works with 2.10.0 (the signed connection came back on its own after the update, with the same key; all six solar inputs, both fans, every pack's sensors, a backup reserve change made locally and one made from the Tesla app seen; network status, site export limit and registered keys read; `PWS_a091_NvmmMigrateStuck` cleared by the update) (#56) | [@shaggyblue](https://github.com/shaggyblue) |
| 26.42.2 | Powerwall 3 + Expansion Pack, Backup Gateway 3, DC-coupled solar (US) | ✅ Works (the signed connection came back on its own after the update, with the same key; readings, solar inputs, Storm Watch setting through the Owner API; changing settings and battery dispatch not yet reported) | [@shaggyblue](https://github.com/shaggyblue) |
| 26.42.1 | Powerwall 3 + Expansion Pack, Backup Gateway 3, DC-coupled solar (US) | ✅ Works (signed connection, readings, solar inputs, operation mode, reserve, export and grid charging; Storm Watch through the Owner API, with a real Storm Watch event and a max backup from the Tesla app shown by **Backup event**; site export limit and network status read) | [@shaggyblue](https://github.com/shaggyblue) |
| 26.42.2 | Powerwall 3 + Expansion Pack | ✅ Works with 2.10.0 (signed connection with and without the customer login, settings, every battery dispatch mode, max backup, going off-grid and reconnecting, the control entities); with 2.13.0 also the Time-Based Control strategy, component firmware, health checks and grid code; with 2.14.0 the settings, discharging on command, `freeze_battery`, max backup and going off-grid again, and a whole battery calibration followed from request to end | Maintainer |
| 26.34.3 | Powerwall 3 | ✅ Works (signed connection, settings, battery dispatch) | Maintainer |
| 26.34.3 | 4 × Powerwall 3, Backup Gateway 2 (26.34.1) | ✅ Works (signed connection, readings, battery dispatch within the site limits) | [@acbcarneiro](https://github.com/acbcarneiro) |
| 26.34.3 | Powerwall 3 + Expansion Pack, Backup Gateway 3, DC-coupled solar (US) | ✅ Works (key registration, readings, solar inputs, operation mode, reserve and export; site export limit and network status read) | [@shaggyblue](https://github.com/shaggyblue) |
| 26.34.2 | Powerwall 3 | ✅ Works (signed connection) | Maintainer |
| 26.34.1 | Powerwall 3 | ✅ Works (key registration verified through the Tesla cloud) | Maintainer |
| 26.x | Powerwall 3 | ✅ Works; drops export and grid charging settings about hourly ([restored](dropped-settings.md)) | Maintainer |

Add your firmware with a [hardware report](https://github.com/cnapagoda/ha-powerwall-tedapi/issues/new?template=hardware_report.yml).
