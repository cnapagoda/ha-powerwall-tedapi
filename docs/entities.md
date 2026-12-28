# Entities

All entities belong to one device per gateway, **Powerwall TEDAPI**, unless **One device per Powerwall** is on (the default for entries set up with 2.11.0 or later): each Powerwall's pack, fan, solar input and inverter sensors then sit on its own device (see [Setup](setup.md#one-device-per-powerwall)). Entity IDs below assume the default name with no area; see [conventions](README.md#conventions-in-these-pages) if yours differ.

**Which entities you get depends on your setup:**

| Marker | Meaning |
|---|---|
| 🔑 | Signed connection only. |
| ⚙️ | Needs a signed connection **or** a [cloud backup](cloud-backup.md). |
| ☁️ | Needs a cloud backup, and only appears when Tesla reports your site uses the feature. |
| 🔍 | Created only when the gateway reports it (model and firmware dependent). Added by itself when it first appears, also later. |
| 🚫 | Disabled by default: enable it on the entity's settings page. |
| 🩺 | Diagnostic: shown in the device page's *Diagnostic* section. |

**When the gateway can't be reached,** readings show *unavailable* (never stale values); with the **Cloud readings while the gateway is unreachable** option, power, battery level, **Battery energy remaining** and **Battery full capacity** come from the cloud backup instead (attribute `source: cloud`, and `last_updated` for when the cloud took the reading). [Grid status and Grid connected](cloud-backup.md#how-it-behaves) can also use a recent cloud reading. Settings stay usable through the cloud backup if you have one. Outage history and **Setup health** stay available, and **Connection path** says how readings arrive, also when none do.

**Cloud only** ([no local connection](setup.md#d-cloud-only-no-local-connection)): the entry has the [power](#power) sensors (with **Grid services power** and **Generator power**, which only the cloud reports), **Battery level**, **Battery energy remaining**, **Battery full capacity**, **Backup time remaining**, **Grid status**, **Grid connected**, **Setup health**, **Firmware version**, the site limit sensors, the grid outage sensors under [Grid](#grid) (from Tesla's backup history), the [lifetime](#lifetime-for-the-energy-dashboard) and [today](#today) energy sensors and the [energy flows](#energy-flows) from Tesla's own history ([Energy from the cloud](#energy-from-the-cloud)), the settings (⚙️), the cloud backup's entities (☁️), the Tesla tariff and Wall Connectors. The readings carry `source: cloud`, and the grid status is *Up* or *Down* only. Nothing else on this page is created — unless the entry has a registered key and **Read the gateway through Tesla's cloud** is on ([Setup](setup.md#d-cloud-only-no-local-connection)): then the gateway's own readings arrive through Tesla every 5 minutes and the entry has everything a signed connection without the customer login has, read-only (no settings restore; battery dispatch and max backup, with their buttons, only with **Battery commands through Tesla's cloud** on, going off-grid only with **Go off-grid through Tesla's cloud** on), with **Connection path** *Signed, through Tesla's cloud*.

**Signed connection without the customer login** ([Which password?](setup.md#which-password)): the gateway gives its energy counters only with the login, so these aren't created: the two *(net)* battery sensors, **Grid counter check**, **Own use energy** and **Battery round-trip efficiency**. The [lifetime](#lifetime-for-the-energy-dashboard) and [today](#today) energy sensors are created when the entry has a cloud backup, from Tesla's history ([Energy from the cloud](#energy-from-the-cloud)); the flows stay the local attribution. Everything else is.

- [Power](#power)
- [Battery](#battery)
- [Energy](#energy)
- [Energy flows](#energy-flows)
- [Grid](#grid)
- [Phases and meters](#phases-and-meters)
- [Settings](#settings)
- [Backup, dispatch and cloud states](#backup-dispatch-and-cloud-states)
- [Buttons](#buttons)
- [Alerts](#alerts)
- [Wall Connector](#wall-connector)
- [Tesla tariff](#tesla-tariff)
- [Hardware](#hardware)
- [Network, site limits and keys](#network-site-limits-and-keys)
- [Setup and connection](#setup-and-connection)

## Power

Signs follow Home Assistant's convention: **battery + discharging / − charging; grid + importing / − exporting.** A reading the gateway's meters didn't give shows *unknown* rather than 0 W.

| Entity | Entity ID | Unit | Notes |
|---|---|---|---|
| Solar power | `sensor.powerwall_tedapi_solar_power` | W | |
| Battery power | `sensor.powerwall_tedapi_battery_power` | W | + discharging, − charging. |
| Grid power | `sensor.powerwall_tedapi_grid_power` | W | + importing, − exporting. |
| Home power | `sensor.powerwall_tedapi_home_power` | W | Never below 0. |
| Grid import power | `sensor.powerwall_tedapi_grid_import_power` | W | Never negative: 0 while exporting. |
| Grid export power | `sensor.powerwall_tedapi_grid_export_power` | W | Never negative: 0 while importing. |
| Battery discharge power | `sensor.powerwall_tedapi_battery_discharge_power` | W | Never negative: 0 while charging. |
| Battery charge power | `sensor.powerwall_tedapi_battery_charge_power` | W | Never negative: 0 while discharging. |
| Solar input *A–F* power 🔍 | `sensor.powerwall_tedapi_solar_input_a_power` … | W | Powerwall 3 built-in inverter, one per input in use (one that has produced 20 W or more). Attribute `state` (the input's state). With solar on its own inverter they aren't created: an input counts as in use from 20 W. An input in use keeps its sensors after a restart at night (0 W until morning). With several inverters, later ones are numbered (`2A`). |
| Solar input *A–F* voltage / current 🔍🚫 | `…_solar_input_a_voltage`, `…_solar_input_a_current` | V, A | Same inputs. |
| Solar input *A–F* state 🔍🚫🩺 | `…_solar_input_a_state` | | Same inputs: `active`, `active_parallel`, `standby`, … as the gateway names it. |
| Grid services power ☁️🔍 | `sensor.powerwall_tedapi_grid_services_power` | W | [Cloud only](setup.md#d-cloud-only-no-local-connection): the power a grid services program (a VPP) is having the Powerwall deliver, as Tesla's live status reports it. Made once Tesla reports grid services for the site, enrolled or not. |
| Generator power ☁️🔍🚫 | `sensor.powerwall_tedapi_generator_power` | W | Cloud only: a backup generator on the site, once Tesla has reported it producing. |

## Battery

| Entity | Entity ID | Unit | Notes |
|---|---|---|---|
| **Battery level** | `sensor.powerwall_tedapi_battery_level` | % | **Same scale as the Tesla app.** Use this one in automations; dispatch limits use it too. |
| Battery state of energy 🩺 | `sensor.powerwall_tedapi_battery_state_of_energy` | % | The gateway's raw value, about 2–4 points higher than the app (the app hides the bottom 5 %: app = (raw − 5) ÷ 0.95). |
| Battery energy remaining | `sensor.powerwall_tedapi_battery_energy_remaining` | kWh | Includes the bottom 5 % of the battery that the Tesla app hides, as **Battery full capacity** does. Attribute: `usable_kwh`, the energy above the app's 0 %. |
| Battery full capacity 🩺 | `sensor.powerwall_tedapi_battery_full_capacity` | kWh | Attributes: each pack's `serial` and `full_kwh`. [Cloud only](setup.md#d-cloud-only-no-local-connection), for a site Tesla gives no capacity figures for: the rated capacity from Tesla's site info, with **Battery energy remaining** and **Backup time remaining** worked out from the battery level; attribute `basis: nameplate` says so (an estimate: a rated capacity doesn't fall with age). |
| Backup time remaining | `sensor.powerwall_tedapi_backup_time_remaining` | h | How long the usable energy (above the app's 0 %) lasts at the current home load. The Powerwall stops there in an outage too; the backup reserve doesn't apply then. From a cloud reading: the usable energy divided by the home power, made once Tesla reports the energy figures. [Cloud only](setup.md#d-cloud-only-no-local-connection): Tesla's own estimate where it gives one (attribute `basis: tesla`), read every 5 minutes. |
| Battery round-trip efficiency 🩺 | `sensor.powerwall_tedapi_battery_round_trip_efficiency` | % | Lifetime energy out of the battery ÷ lifetime energy in (the gateway's counters). Measured at the battery, so conversion losses aren't included: the round trip seen from the grid is lower. Unknown below 50 kWh charged, and above 100 % (the counters then don't cover the same energy). Attributes: `charged_kwh` and `discharged_kwh` (the lifetime counters it divides), `basis` (`battery_side_lifetime`), `min_charged_kwh` and `unknown_reason` (`not_enough_history`, `counters_disagree` or `no_counters` when it's unknown). |
| Battery capacity trend 🩺 | `sensor.powerwall_tedapi_battery_capacity_trend` | %/y | How fast the full capacity changes, in % of the rated 13.5 kWh per year (negative while it falls): a straight line through one sample a day of the full capacity per pack. *Unknown* until there are 30 samples over 90 days. Starts over when a pack is added or removed (a new pack count that lasts into the next day). The gateway's capacity estimate moves with the seasons, so read it over a year or more. Attributes: `kwh_per_year`, `fit_kwh`, `samples`, `days`. |
| Battery warranty level date (estimate) 🩺 | `sensor.powerwall_tedapi_battery_warranty_level_date_estimate` | | When that line reaches the warranty level (70 % of 13.5 kWh). *Unknown* while the trend is flat or rising. An extrapolation, not a prediction. |
| Battery health 🩺 | `sensor.powerwall_tedapi_battery_health` | % | The packs' full capacity ÷ (13.5 kWh × packs). While a follower Powerwall 3 is missing from the readings: the system's full capacity ÷ (13.5 kWh × every pack in the gateway's configuration), so it still covers the whole system. A new battery reads above 100 %. Attributes: `nominal_kwh_per_pack`, `packs` (in the system), `packs_read` (in the readings), `warranty_kwh` (70 % of 13.5 kWh per pack), `lifetime_discharged_kwh` (of the packs read). |

### Per battery pack 🔍

One set per Powerwall and expansion pack, named after the pack (*Powerwall 3*, *Expansion Pack*, or *Battery 1234*). With more than one of a model, the further ones are numbered (*Powerwall 3 (2)*, *Expansion Pack (2)*): the leader's first, and a pack keeps its name. With [One device per Powerwall](setup.md#one-device-per-powerwall) they're on each unit's own device instead, named *Battery capacity*, *Battery health* and so on, together with that unit's fans, solar inputs and inverter temperatures.

| Entity | Example entity ID | Unit | Notes |
|---|---|---|---|
| *Pack* capacity 🩺 | `sensor.powerwall_tedapi_powerwall_3_capacity` | kWh | Attributes: `remaining_kwh`, `part_number`, `serial`, `role` (`leader`, `follower`, `powerwall` or `expansion`; empty for a pack the gateway's configuration doesn't list) and, for an expansion pack, `powerwall`: the Powerwall it's part of. |
| *Pack* readings 🩺 | `sensor.powerwall_tedapi_powerwall_3_2_readings` | | Follower Powerwall 3s and their expansion packs only: *Read* or *Not read*. A follower is listed from the gateway's configuration, so it has its name, and its device with One device per Powerwall, before it's first read. Attributes: `role`, `part_number`. |
| *Pack* temperature 🩺 | `sensor.powerwall_tedapi_powerwall_3_temperature` | °C | Powerwall 3: the hottest cell reading. Powerwall 2: its thermal controller's reading. Attributes: `temp_min`, `shunt_temp`, `serial`. |
| *Pack* inverter heatsink temperature 🩺 | `sensor.powerwall_tedapi_battery_1234_inverter_heatsink_temperature` | °C | Powerwall 2: its inverter's heatsink, created once the gateway reports it. |
| *Pack* minimum cell temperature 🩺🚫 | `sensor.powerwall_tedapi_battery_1234_minimum_cell_temperature` | °C | Powerwall 2 only, local TEDAPI: the coldest cell in its paired POD module. Created when reported, disabled by default. |
| *Pack* maximum cell temperature 🩺🚫 | `sensor.powerwall_tedapi_battery_1234_maximum_cell_temperature` | °C | Powerwall 2 only, local TEDAPI: the hottest cell in its paired POD module. Created when reported, disabled by default. |
| *Pack* health 🩺 | `sensor.powerwall_tedapi_powerwall_3_health` | % | Capacity ÷ 13.5 kWh. Attributes: `nominal_kwh`, `warranty_kwh`. |
| *Pack* lifetime discharge 🩺 | `sensor.powerwall_tedapi_powerwall_3_lifetime_discharge` | kWh | Powerwall 3. |
| *Pack* cycles 🩺 | `sensor.powerwall_tedapi_powerwall_3_cycles` | | Powerwall 3. Equivalent full cycles: lifetime discharge ÷ 13.5 kWh. Attributes: `bms_full_cycles` and `over_discharges` (the battery's own counters). |

### Powerwall 2 electrical diagnostics

One set per Powerwall 2, when the gateway reports the corresponding values. These read-only diagnostic sensors use the existing vitals reading, matched by part and serial. They are placed on the individual battery device when that option is enabled. Missing readings are not treated as zero.

| Sensor | Unit | Meaning |
|---|---|---|
| Inverter power | W | Signed AC inverter power; positive for discharge, negative for charge. |
| Inverter charging / discharging power | W | Nonnegative directional values derived from inverter power. |
| Inverter L1 / L2 voltage | V | Individual line-to-neutral readings. |
| Inverter line-to-line voltage | V | Reported inverter output voltage. |
| Inverter frequency | Hz | Reported inverter output frequency. |
| Nominal inverter power | W | Internal reported nominal power, not a continuous output rating. |
| Available charging / discharging power | W | Internal pack power limits, not necessarily permitted continuous AC power. |
| Power limiting reason | — | Raw inverter power-limiter state. |

## Energy

### Lifetime (for the Energy dashboard)

`total_increasing` counters from the gateway's meters, in kWh. These are the ones to use in the [Energy dashboard](energy-dashboard.md).

| Entity | Entity ID |
|---|---|
| Grid energy imported | `sensor.powerwall_tedapi_grid_energy_imported` |
| Grid energy exported | `sensor.powerwall_tedapi_grid_energy_exported` |
| Battery energy charged | `sensor.powerwall_tedapi_battery_energy_charged` |
| Battery energy discharged | `sensor.powerwall_tedapi_battery_energy_discharged` |
| Battery energy charged (net) | `sensor.powerwall_tedapi_battery_energy_charged_net` |
| Battery energy discharged (net) | `sensor.powerwall_tedapi_battery_energy_discharged_net` |
| Solar energy produced | `sensor.powerwall_tedapi_solar_energy_produced` |
| Home energy consumed | `sensor.powerwall_tedapi_home_energy_consumed` |

The **(net)** pair is the battery counters as the Tesla app counts them: charged and discharged are netted in 5-minute windows, so energy the gateway counts both ways at once is left out. They start from the gateway's counters and are kept across restarts. The Energy dashboard guide recommends them for the battery.

A reading that is missing or zero is ignored, and so is a reading lower than the last one, so a glitch never looks like a meter reset in your statistics. Only a reading below 90 % of the last one that stays for 10 readings in a row is taken as a real counter reset (for example a replaced gateway); after a smaller dip the sensor keeps its last value until the counter passes it.

### Today

The same six values for **today**, resetting at local midnight (like Tesla Fleet's daily sensors). Disabled by default (🚫), as the Energy dashboard gives the same daily totals: `sensor.powerwall_tedapi_grid_energy_imported_today`, `…_grid_energy_exported_today`, `…_battery_energy_charged_today`, `…_battery_energy_discharged_today`, `…_solar_energy_produced_today`, `…_home_energy_consumed_today`.

They're meant for cards and automations. For the Energy dashboard, use the lifetime sensors.

| Entity | Entity ID | Notes |
|---|---|---|
| Grid counter check 🩺 | `sensor.powerwall_tedapi_grid_counter_check` | Whether today's grid import and export counters agree with the grid power readings: *OK*, *Counters differ* (more than 10 % and 0.5 kWh apart) or *Not enough data yet* (state `collecting`; needs an hour of readings and 0.5 kWh, so every day starts with it). With more than one grid phase the net (import minus export) is compared. Attributes: `counter_import_kwh`, `counter_export_kwh`, `power_import_kwh`, `power_export_kwh`, `import_difference_pct`, `export_difference_pct`, `net_difference_kwh`, `cross_phase_kwh` (imported on one phase while another exported), `grid_phases`, `covered_minutes`, `gaps`. |

### Energy flows

Where the energy went, in kWh (`total_increasing`). The gateway meters four things (solar, battery, grid, home), not the flows between them, so these are **attributed** from the power readings:

- **Solar** charges the battery first (as Tesla's own counters do), then feeds the home, then the grid.
- **The battery** feeds what the home still needs, then the grid.
- **The grid** feeds the rest.

So while the home draws from the grid and the battery charges at the same time (for example Time-Based Control storing solar off-peak, or grid charging with the sun up), solar counts as going into the battery and the grid as running the home.

They start counting when the sensors are first created, and need no cloud. Time the gateway couldn't be read (more than 5 minutes between readings, or 2½ polls with a longer polling interval, also a Home Assistant restart) is filled in at the next full reading from the gateway's lifetime counters, split the same way and never more than the counters show; gaps over 24 hours aren't, and nothing is filled on a signed connection without the customer login (it has no counters).

| Entity | Entity ID |
|---|---|
| Solar to home energy | `sensor.powerwall_tedapi_solar_to_home_energy` |
| Solar to battery energy | `sensor.powerwall_tedapi_solar_to_battery_energy` |
| Solar to grid energy | `sensor.powerwall_tedapi_solar_to_grid_energy` |
| Battery to home energy | `sensor.powerwall_tedapi_battery_to_home_energy` |
| Battery to grid energy | `sensor.powerwall_tedapi_battery_to_grid_energy` |
| Grid to home energy | `sensor.powerwall_tedapi_grid_to_home_energy` |
| Grid to battery energy | `sensor.powerwall_tedapi_grid_to_battery_energy` |
| Own use energy | `sensor.powerwall_tedapi_own_use_energy` |

With **Fast polling interval for power** set they follow quick changes more closely.

**Own use energy** is what the Powerwall used itself (conversion and standby): **Home energy consumed** less the three flows into the home, counted from when the sensor is first created. Derived, not measured; time the gateway couldn't be read adds nothing to it. See [a chart](dashboards.md#what-the-powerwall-uses-itself).

The flows are the energy delivered at the gateway. **Home energy consumed** and the battery counters also include the Powerwall's own conversion and standby use (typically 80–220 W, more while the battery charges or discharges hard), so the flows add up to a little less.

### Energy from the cloud

Without the gateway's counters ([cloud only](setup.md#d-cloud-only-no-local-connection), or a [signed connection without the customer login](setup.md#which-password) that has a cloud backup), the same lifetime and today sensors are made from the energy history Tesla's cloud keeps for the site (what the Tesla app's Energy screen shows), read every 5 minutes through the cloud backup. They carry `source: cloud` and `last_updated`. The lifetime figures start from Tesla's lifetime total and then grow by each day's total, which counts battery and grid energy more fully; they don't match a gateway's counters to the kWh; today's are Tesla's for the site's local day, and reset at Tesla's midnight. While the cloud doesn't answer, the last values stay.

In cloud only the seven [flow sensors](#energy-flows) come from the same history, with Tesla's own attribution (solar to home, grid to battery, …). The *(net)* battery sensors, **Grid counter check**, **Own use energy** and **Battery round-trip efficiency** need the gateway's counters and aren't made.

Energy the gateway has no counter for, each made once Tesla's history has counted some (and kept from then on), lifetime, and today (🚫):

| Entity | Entity ID | Notes |
|---|---|---|
| Grid services energy imported | `sensor.powerwall_tedapi_grid_services_energy_imported` | Energy the grid operator's program (a VPP) had the Powerwall take from the grid. |
| Grid services energy exported | `sensor.powerwall_tedapi_grid_services_energy_exported` | … and send to it. |
| Generator energy produced | `sensor.powerwall_tedapi_generator_energy_produced` | A backup generator on the site. |

## Grid

| Entity | Entity ID | Notes |
|---|---|---|
| **Grid connected** | `binary_sensor.powerwall_tedapi_grid_connected` | On while the Powerwall is on the grid. Off during an outage, *Go off-grid*, and while it syncs to reconnect. Attributes `grid_status`: `UP`, `DOWN` or `SYNCING`; `source`: `local` or `cloud`; `read_at`: when the gateway last gave a grid status (UTC), kept while the cloud's is shown and empty after a restart until the gateway answers. From a [cloud reading](cloud-backup.md#how-it-behaves): `source: cloud`, `last_updated` (when the cloud took it) and `island_status`, Tesla's own word for it (`on_grid`, `off_grid_unintentional` for an outage, `off_grid_intentional` for *Go off-grid*). With a signed connection it also shows an [off-grid run](actions.md#tesla_tedapigo_off_grid) started here: `off_grid_run`, `off_grid_since`, `reconnect_at`, `reconnect_below`, `curtailment` (a run started to limit solar), `last_end_reason`. |
| Grid status | `sensor.powerwall_tedapi_grid_status` | `up`, `down` or `syncing` (shown as *Up*, *Down*, *Syncing* in your language). Attributes `source` and `read_at`, as above. From a [cloud reading](cloud-backup.md#how-it-behaves): attributes `source: cloud`, `last_updated` and `island_status` (as above). |
| Grid frequency 🩺 | `sensor.powerwall_tedapi_grid_frequency` | Hz. |
| Home frequency 🩺🔍🚫 | `sensor.powerwall_tedapi_home_frequency` | Hz, on the home side of the gateway: the same as the grid's except during an outage. |
| Grid voltage 🩺 | `sensor.powerwall_tedapi_grid_voltage` | V. |
| Last grid outage | `sensor.powerwall_tedapi_last_grid_outage` | When the last (or current) outage started. Attributes: `ended`, `ongoing`. Going off-grid on purpose (here, in the Tesla app or from another integration) isn't an outage. |
| Last grid outage duration | `sensor.powerwall_tedapi_last_grid_outage_duration` | Minutes. |
| Grid outages this month | `sensor.powerwall_tedapi_grid_outages_this_month` | Resets at the start of each month. |
| Grid outage time this month | `sensor.powerwall_tedapi_grid_outage_time_this_month` | Minutes, including an outage in progress. |

**Outages** count only what the gateway reports. An off-grid run started here and an unreachable gateway don't count. An outage across a month end counts in both months, each with its own share of the time. Outages are only seen while Home Assistant and your network have power (a UPS helps). [Cloud only](setup.md#d-cloud-only-no-local-connection): the four sensors come from Tesla's backup history instead (**Last grid outage** has `source: cloud`), read every hour. Tesla lists every time the site ran off-grid, *Go off-grid* included, once it has ended; the month's figures count the events that started in it.

## Phases and meters

Created only for what the gateway reports **and** is in use (🔍): a phase with voltage on it, a current transformer with current through it. Which signals there are depends on the hardware: a Backup Gateway's own meters report them; a Powerwall 3 on its own may report none, and then there are no sensors here. Reports welcome ([hardware report](https://github.com/cnapagoda/ha-powerwall-tedapi/issues/new?template=hardware_report.yml)).

| Entity | Example entity ID | Unit | Notes |
|---|---|---|---|
| Grid voltage L*1–3* 🔍🩺 | `sensor.powerwall_tedapi_grid_voltage_l1` | V | Each phase on the grid side of the gateway. |
| Home voltage L*1–3* 🔍🚫🩺 | `sensor.powerwall_tedapi_home_voltage_l1` | V | Each phase on the home side: the same as the grid side except during an outage. |
| Meter *X/Y/Z* CT *A/B/C* power 🔍🚫🩺 | `sensor.powerwall_tedapi_meter_x_ct_a_power` | W | Real power at one current transformer of one of the gateway's meters. The letters are Tesla's: which circuit a meter measures (grid, solar, …) was set at installation. |
| Meter *X/Y/Z* CT *A/B/C* current 🔍🚫🩺 | `…_meter_x_ct_a_current` | A | |
| Meter *X/Y/Z* CT *A/B/C* reactive power 🔍🚫🩺 | `…_meter_x_ct_a_reactive_power` | var | |

## Settings

These need a signed connection or a cloud backup ⚙️. **Operation mode**, **Grid export mode**, **Backup reserve** and **Grid charging** have a `source` attribute: the value came from the gateway (`local`), the cloud (`cloud`) or both (`mixed`). A setting read through the cloud has `cloud_backend`, the cloud backup that answered.

| Entity | Entity ID | Values |
|---|---|---|
| **Operation mode** ⚙️ | `select.powerwall_tedapi_operation_mode` | `self_consumption` (*Self-Powered*), `backup` (*Backup only*), `autonomous` (*Time-Based Control*). |
| **Grid export mode** ⚙️ | `select.powerwall_tedapi_grid_export_mode` | `battery_ok` (*Battery & Solar*), `pv_only` (*Solar only*), `never` (*Disabled*). |
| **Backup reserve** ⚙️ | `number.powerwall_tedapi_backup_reserve` | 0–100 %, Tesla app scale. Through the cloud, Tesla caps it at 80 %. |
| **Grid charging** ⚙️ | `switch.powerwall_tedapi_grid_charging` | Allow charging from the grid. |
| **Time-Based Control strategy** 🔑🔍 | `select.powerwall_tedapi_time_based_control_strategy` | `economic` (*Cost saving*), `balanced` (*Balanced*): how Time-Based Control weighs savings against keeping energy for the house. *Unknown* while the Powerwall holds another value. |
| On-grid solar curtailment (experimental) 🔑🚫 | `switch.powerwall_tedapi_on_grid_solar_curtailment_experimental` | Tesla's `on_grid_solar_curtailment_enabled` flag in the gateway's configuration; its exact effect isn't known. Not tested on a real Powerwall: enable it only to experiment, and watch the solar output. |
| **Storm Watch** ☁️ | `switch.powerwall_tedapi_storm_watch` | Tesla's Storm Watch service. |
| Off-grid vehicle charging reserve ☁️ | `number.powerwall_tedapi_off_grid_vehicle_charging_reserve` | Battery kept for the house when charging a vehicle during an outage. |

In automations, use the **option keys** (`self_consumption`, `battery_ok`, …), not the translated labels:

```yaml
action: select.select_option
target:
  entity_id: select.powerwall_tedapi_grid_export_mode
data:
  option: never
```

Changing each setting from an automation or script (pick the steps you need):

```yaml
sequence:
  - action: select.select_option            # Operation mode
    target:
      entity_id: select.powerwall_tedapi_operation_mode
    data:
      option: self_consumption               # or backup, autonomous
  - action: number.set_value                 # Backup reserve, %
    target:
      entity_id: number.powerwall_tedapi_backup_reserve
    data:
      value: 30
  - action: switch.turn_on                   # Grid charging (turn_off to stop)
    target:
      entity_id: switch.powerwall_tedapi_grid_charging
  - action: switch.turn_off                  # Storm Watch (cloud backup)
    target:
      entity_id: switch.powerwall_tedapi_storm_watch
  - action: number.set_value                 # Off-grid vehicle charging reserve, % (cloud backup)
    target:
      entity_id: number.powerwall_tedapi_off_grid_vehicle_charging_reserve
    data:
      value: 50
```

The experimental **On-grid solar curtailment** switch works the same way (`switch.turn_on` / `switch.turn_off`) once you enable the entity.

**Grid export mode**, **Grid charging** and **Time-Based Control strategy** also have `missing_on_powerwall`, `restored_count` and `last_restored`. See [Dropped settings](dropped-settings.md).

## Backup, dispatch and cloud states

| Entity | Entity ID | Notes |
|---|---|---|
| **Dispatch active** 🔑 | `binary_sensor.powerwall_tedapi_dispatch_active` | On while a [battery dispatch](actions.md#tesla_tedapidispatch_battery_power) started here runs. Attributes: `power_watts`, `started`, `ends`, `min_soc`, `max_soc`, `target_soc` (for `charge_to` / `discharge_to`), `freeze` and `max_power_watts` (for [`freeze_battery`](actions.md#tesla_tedapifreeze_battery)), `fallback` and `via_cloud` while the firmware refuses battery commands ([Actions](actions.md#tesla_tedapicharge_to--tesla_tedapidischarge_to)), and `last_end_reason` when idle. |
| **Remote service access** 🔑 🩺 | `binary_sensor.powerwall_tedapi_remote_service_access` | On while **Remote Service Access** is on in the Tesla app (Settings → Manage Access): Tesla's cloud may then send the gateway commands, which the option [battery commands through Tesla's cloud](configuration.md) needs. Attributes `expires` (UTC) and `opened_by_integration` (that option opened this window, and closes it again). From the gateway's own status, read every 5 minutes; only on gateways that report it. |
| **Backup event** 🔑 | `binary_sensor.powerwall_tedapi_backup_event` | On while a backup event runs: a [max backup](actions.md#tesla_tedapistart_max_backup) started here or in the Tesla app, or one Storm Watch scheduled. The Powerwall then charges to full and holds it. Attributes: `kind` (`manual` or the event's name), `start`, `end`; when none is running, the next scheduled one. When the gateway replaces a running event with one of the same kind (for example an updated weather warning), `start` keeps the time it first began. Read every 5 minutes, and at the next poll after **Storm Watch active** changes. |
| Storm Watch active ☁️ | `binary_sensor.powerwall_tedapi_storm_watch_active` | Tesla's Storm Watch is preparing for severe weather. |
| Grid services active ☁️ | `binary_sensor.powerwall_tedapi_grid_services_active` | Tesla reports grid services (for example a virtual power plant) as active on the site. Made once Tesla reports grid services for the site, also when it lists the site as not enrolled. |
| Backup capable ☁️🩺 | `binary_sensor.powerwall_tedapi_backup_capable` | Whether the site can power the house in an outage, as Tesla reports it. |
| Permission to operate ☁️🩺 | `binary_sensor.powerwall_tedapi_permission_to_operate` | The site's permission to operate (commissioned, allowed to export), where Tesla reports it. |
| VPP backup reserve ☁️🩺 | `sensor.powerwall_tedapi_vpp_backup_reserve` | %. The battery level a grid services program keeps back during its events, where Tesla reports it. |
| VPP event active ☁️ | `binary_sensor.powerwall_tedapi_vpp_event_active` | On while Tesla runs a VPP event on the battery, from Tesla's VPP programs. An event Tesla lists ahead is checked right at its start and its end. Made once Tesla lists a program for the site. |
| VPP event ☁️ | `sensor.powerwall_tedapi_vpp_event` | When the current or next VPP event starts. Attributes: `end`, `hold_start` (when Tesla started keeping the battery for it), `opted_in`. Made once Tesla lists a program for the site. |
| Self-powered today ☁️ | `sensor.powerwall_tedapi_self_powered_today` | %. The share of the home's energy today that came from solar and the Powerwall, as the Tesla app shows it (**Impact → Self-Powered**). Attributes: `grid` (the share from the grid), `yesterday` (yesterday's figure), `day`. |
| Self-powered from solar today ☁️ | `sensor.powerwall_tedapi_self_powered_from_solar_today` | %. The solar part of **Self-powered today**. Attributes: `yesterday`, `day`. |
| Self-powered from Powerwall today ☁️ | `sensor.powerwall_tedapi_self_powered_from_powerwall_today` | %. The Powerwall part of **Self-powered today**. Attributes: `yesterday`, `day`. |
| Estimated energy value yesterday ☁️ | `sensor.powerwall_tedapi_estimated_energy_value_yesterday` | The Tesla app's **Energy Value** for yesterday: Tesla's estimate from the rate plan set in the app, not your bill. Yesterday's, as Tesla corrects a day's figure after it ends; unavailable for a while after midnight, until Tesla has the figure. Shown in Home Assistant's currency. Attribute: `day`. |
| Tesla tariff 🩺 | `sensor.powerwall_tedapi_tesla_tariff` | Only with the **Tesla tariff (cloud)** option. See [Tesla tariff](tesla-tariff.md). |

Cloud states come from the cloud backup every 30 minutes. Their `cloud_backend` attribute says which.

## Buttons

Signed connection only 🔑; a [cloud-only entry that reads the gateway through Tesla's cloud](setup.md#d-cloud-only-no-local-connection) has **Stop battery dispatch**, the two freeze buttons and the two max backup buttons when **Battery commands through Tesla's cloud** is on, and the two grid buttons when **Go off-grid through Tesla's cloud** is on. Each does the same as the matching [action](actions.md), so you can put it on a dashboard without a script. They're unavailable while the gateway can't be reached, because these commands only work locally. An error (for example the Powerwall refusing the command) is shown when you press.

| Entity | Entity ID | Same as |
|---|---|---|
| **Stop battery dispatch** 🔑 | `button.powerwall_tedapi_stop_battery_dispatch` | [`resume_battery_operation`](actions.md#tesla_tedapiresume_battery_operation): ends a dispatch and hands the battery back. Also clears a dispatch left over from before a restart. |
| **Freeze battery (charge only)** / **(discharge only)** 🔑 | `button.powerwall_tedapi_freeze_battery_charge_only`, `…_freeze_battery_discharge_only` | [`freeze_battery`](actions.md#tesla_tedapifreeze_battery) in that direction with the action's defaults, for up to 24 hours. **Stop battery dispatch** ends it. |
| **Start max backup** 🔑 | `button.powerwall_tedapi_start_max_backup` | [`start_max_backup`](actions.md#tesla_tedapistart_max_backup) for 24 hours: charges to full, from the grid only with **Grid charging** on, and holds it. **Cancel max backup** ends it sooner; for another length, use the action. |
| **Cancel max backup** 🔑 | `button.powerwall_tedapi_cancel_max_backup` | [`cancel_max_backup`](actions.md#tesla_tedapicancel_max_backup): ends a max backup started here or in the Tesla app. Storm Watch events aren't affected. |
| **Go off-grid** 🔑🚫 | `button.powerwall_tedapi_go_off_grid` | [`go_off_grid`](actions.md#tesla_tedapigo_off_grid) without its `confirm`: **one press disconnects the house from the grid.** It reconnects after 60 minutes, or sooner when the battery falls to 30 % (the backup reserve, if that's higher), and is refused at or below that level. Available only while the Powerwall is on the grid. Disabled by default; read [Safety](safety.md#going-off-grid) before enabling it. For other values, use the action. |
| **Reconnect to the grid** 🔑 | `button.powerwall_tedapi_reconnect_to_the_grid` | [`reconnect_grid`](actions.md#tesla_tedapireconnect_grid): reconnects the house, also after *Go off-grid* in the Tesla app. |
| **Delay battery calibration** 🔑 | `button.powerwall_tedapi_delay_battery_calibration` | [`delay_battery_calibration`](actions.md#tesla_tedapidelay_battery_calibration) for 24 hours. Available only while **Battery calibrating** or **Battery calibration waiting** is on and a delay is left, because a delay can't be taken back. |
| **Mark calibration as done** | `button.powerwall_tedapi_mark_calibration_as_done` | Turns **Battery calibration waiting** off for the request the Powerwall lists now. For a calibration that ran before the integration could see it (it was installed or restarted late), while the Powerwall still lists the old request. Nothing is sent to the Powerwall. Available only while **Battery calibration waiting** is on. A new request waits again, and a discharge against your settings still turns **Battery calibrating** on. |

Pressing one from an automation or script:

```yaml
action: button.press
target:
  entity_id: button.powerwall_tedapi_stop_battery_dispatch
```

There's no button for a dispatch at a set power or to a level (`charge_to`, `discharge_to`): those need a power and limits, so use the [actions](actions.md). The buttons that start something use fixed values; for others, use the action.

## Alerts

See [Alerts](alerts.md) for what they mean.

| Entity | Entity ID | Notes |
|---|---|---|
| **Problem** | `binary_sensor.powerwall_tedapi_problem` | On when a warning or fault has lasted the problem delay (10 minutes by default). Attributes: `problems` (each with `alert`, `description`, `severity`), `minutes_before_problem`. |
| **Battery calibrating** | `binary_sensor.powerwall_tedapi_battery_calibrating` | On while a calibration runs: the gateway lists `BatteryCalibration`, or it lists `CalibrationRequested` and the battery discharges against your settings (see [Battery calibration](alerts.md#battery-calibration)). Turns off when `BMS_a045_SW_SOC_Change` or `BMS_a023_SW_Assertion` appears while it runs, when the request goes, or 6 hours after the last sign of it. Attributes: `started`, and when and how the last one ended, `last_ended` and `last_end`: `recalibrated` (`BMS_a045_SW_SOC_Change`), `software_error` (`BMS_a023_SW_Assertion`), `cleared` (the alert went without either) or `postponed` (from Home Assistant). |
| **Battery calibration waiting** | `binary_sensor.powerwall_tedapi_battery_calibration_waiting` | On while the gateway lists `CalibrationRequested` and the calibration doesn't run yet, or was postponed. Attribute `since`: when the request was first seen here. |
| Alert level 🩺 | `sensor.powerwall_tedapi_alert_level` | *OK*, *Notice*, *Warning* or *Fault*: the most serious active alert. |
| Active alerts 🩺 | `sensor.powerwall_tedapi_active_alerts` | Short readable list, most serious first. Attribute `details`. |
| Alerts 🩺 | `sensor.powerwall_tedapi_alerts` | Number of alerts. Attributes: `alerts` (raw codes), `pack_alerts`, `details` (each with `alert`, `severity`, `description`, `since`, `sources`). A reading that came without alert data (for example while the gateway times out) keeps the last list. |
| Alert | `event.powerwall_tedapi_alert` | Event types `raised` and `cleared`, with `alert`, `severity`, `description`, `sources`. |

## Wall Connector

☁️ From the cloud backup's live status (the gateway doesn't report Wall Connectors), read every minute through Teslemetry or your own Tesla Fleet app and every 5 minutes through the Owner API. One set per Wall Connector, named after the last four characters of its serial number.

| Entity | Example entity ID | Notes |
|---|---|---|
| Wall Connector *1234* power | `sensor.powerwall_tedapi_wall_connector_1234_power` | W. |
| Wall Connector *1234* state 🩺 | `…_wall_connector_1234_state` | Tesla's own state number, as the cloud reports it (not translated into a name). |
| Wall Connector *1234* fault state 🩺🚫 | `…_wall_connector_1234_fault_state` | Tesla's fault state number. |
| Wall Connector *1234* vehicle 🩺 | `…_wall_connector_1234_vehicle` | The VIN of the vehicle plugged in, or `disconnected`. |
| Wall Connector energy today | `sensor.powerwall_tedapi_wall_connector_energy_today` | kWh. What the site's Wall Connectors charged today, all of them together: the charge sessions that started today in Tesla's charge history, read every 15 minutes. It starts again from 0 each day, and can go into the Energy dashboard as an individual device. Attributes: `day`, `sessions`, `last_session_start`, `last_session_energy`, `last_session_seconds`. Made once Tesla's charge history answers. Not yet tested with a real Wall Connector. |

Tesla's cloud also keeps each Wall Connector's charge sessions (`telemetry_history`, kind `charge`). Nobody has shown this integration what a session looks like yet, so there is no energy sensor per Wall Connector: if you have one, a [hardware report](https://github.com/cnapagoda/ha-powerwall-tedapi/issues/new?template=hardware_report.yml) with the integration's diagnostics would let it be added.

## Tesla tariff

Only with the **Tesla tariff (cloud)** option. See [Tesla tariff](tesla-tariff.md).

| Entity | Entity ID | Notes |
|---|---|---|
| Tariff buy price | `sensor.powerwall_tedapi_tariff_buy_price` | The tariff's price now, per kWh in Home Assistant's currency. Attributes: `season`, `period`. Usable as the price entity in the Energy dashboard. |
| Tariff sell price | `sensor.powerwall_tedapi_tariff_sell_price` | The feed-in price now. *Unavailable* without a feed-in tariff. |
| Buy tariff | `calendar.powerwall_tedapi_buy_tariff` | The tariff as calendar events: one per stretch with the same period and price (*ON_PEAK: 0.583 EUR/kWh*). Attribute `backend`. |
| Sell tariff | `calendar.powerwall_tedapi_sell_tariff` | The same for feed-in. |

## Hardware

All diagnostic 🩺.

| Entity | Entity ID | Notes |
|---|---|---|
| Inverter ambient temperature | `sensor.powerwall_tedapi_inverter_ambient_temperature` | °C. Powerwall 3 only: created once the gateway reports it. |
| Inverter heatsink temperature | `sensor.powerwall_tedapi_inverter_heatsink_temperature` | °C. Powerwall 3 only. Doesn't change on some firmware. |
| Inverter *2* ambient / heatsink temperature 🔍 | `sensor.powerwall_tedapi_inverter_2_ambient_temperature` | °C. With more than one Powerwall 3: each further Powerwall's inverter, numbered like its fans (*Fan 2A*). The unnumbered sensors above are the leader's. |
| Fan *A*/*B* speed 🔍 | `sensor.powerwall_tedapi_fan_a_speed` | rpm. Powerwall 3: the inverter's two fans, with the drive `duty` (%) as an attribute. With more than one Powerwall 3, *Fan A* and *B* are the leader's, and the next inverters' fans are *Fan 2A*, *Fan 2B* and so on. Powerwall+: one fan per built-in solar inverter (*Fan 1*, *Fan 2*, …), with `target_rpm`. Only on a Powerwall 3 or Powerwall+: a Powerwall 2 without the built-in solar inverter has no fan sensors. |
| Firmware version | `sensor.powerwall_tedapi_firmware_version` | For example `26.34.1`. Attributes: `build`, `previous_version`, `updated_at`. The last two stay empty until the integration has seen a firmware update. [Cloud only](setup.md#d-cloud-only-no-local-connection): from Tesla's site info, where it has one (`source: cloud`); no update tracking. |
| Gateway last started | `sensor.powerwall_tedapi_gateway_last_started` | When the gateway last restarted. |

## Network, site limits and keys

Read from the gateway every 5 minutes (the site limits with each full read where the integration reads the gateway's settings). Each entity appears once the gateway first reports it.

| Entity | Entity ID | Notes |
|---|---|---|
| Network connection 🩺🔍 | `sensor.powerwall_tedapi_network_connection` | The interface the gateway uses for its internet connection: *Wi-Fi*, *Ethernet*, *Cellular* or *None*. Attribute `interfaces`: per interface `enabled`, `connected`, `internet`, `tesla` (reaches Tesla's servers), `signal` and `state`. A Powerwall 2 reports this over the Gateway Wi-Fi only: on the signed connection it needs a Wi-Fi fallback address. |
| Wi-Fi signal / Cellular signal 🩺🔍 | `sensor.powerwall_tedapi_wi_fi_signal` | %, as the gateway reports it. |
| Wi-Fi / Ethernet / Cellular internet 🩺🔍 | `binary_sensor.powerwall_tedapi_wi_fi_internet` | On while the gateway reaches the internet over that interface. Attributes: `enabled`, `connected`, `tesla` (reaches Tesla's servers) and `state`. |
| Site import limit / Site export limit 🩺🔍 | `sensor.powerwall_tedapi_site_export_limit` | kW. *Unknown* with `limited: false` when no limit is set. Change them with [`set_site_limit`](actions.md#tesla_tedapiset_site_limit) or the numbers below. [Cloud only](setup.md#d-cloud-only-no-local-connection): read from Tesla's site info every 30 minutes (`source: cloud`), with no way to change them. |
| Site import limit / Site export limit (numbers) 🔑🔍🚫 | `number.powerwall_tedapi_site_export_limit` | Set a limit in kW (0 to 10,000, in steps of 0.1) from a dashboard or an automation. *Unknown* while no limit is set. A new value is sent at once, without the action's `confirm`: read the [caution](actions.md#tesla_tedapiset_site_limit) before you enable them. To remove a limit, use the action. |
| Registered keys 🩺🔍 | `sensor.powerwall_tedapi_registered_keys` | How many keys are registered with the gateway (the Tesla app, vehicles, this integration), in any state: only verified keys can send commands. Attributes: `states` (how many in each state), `this_key` (the state of this integration's key, signed connection), `keys` (each key's fingerprint start, type, roles, state and when it was added). Remove one with [`remove_registered_key`](actions.md#tesla_tedapiremove_registered_key). |
| Calibration delays left 🔑🩺🔍 | `sensor.powerwall_tedapi_calibration_delays_left` | How many more times the battery calibration can be postponed. Attributes `max_calibration_delays`, `delay_remaining_seconds`. Only where the firmware reports it (a Powerwall 3 on 26.34.3 doesn't). |
| Load programs 🔑🩺🔍 | `sensor.powerwall_tedapi_load_programs` | Sites with a Backup Switch or smart breakers: how many of their load programs are active. Attributes `active` and `inactive`: each program's `device_id`, `priority`, `contactor_state` and schedule (`start`, `end`, `expiry`). Made once a device has a program. |
| Grid code 🩺🔍🚫 | `sensor.powerwall_tedapi_grid_code` | The grid connection standard the installer set the gateway up for, as its own settings name it. Attributes, where the gateway has them: `country`, `distributor`, `utility`. |
| Firmware updating 🩺🔍🚫 | `binary_sensor.powerwall_tedapi_firmware_updating` | On while the gateway installs firmware on one of its components. Like the three rows below it is read every 5 minutes, and only while one of them is enabled. |
| Inverter firmware / Safety controller firmware 🩺🔍🚫 | `sensor.powerwall_tedapi_inverter_firmware` | The firmware build of that component. Only for a Powerwall 3 that is the gateway itself. Attribute `state` (inverter). |
| Battery *1* firmware 🩺🔍🚫 | `sensor.powerwall_tedapi_battery_1_firmware` | The firmware build of each battery of that Powerwall 3: *1* is its own, *2* and up its Expansion Packs. Attributes: `state`, `connection`, `part_number`. |
| Batteries connected 🩺🔍🚫 | `sensor.powerwall_tedapi_batteries_connected` | How many batteries that Powerwall 3 has connected. Attributes: `present`, `expected`, `state`. |
| Grid OK / Microgrid OK 🩺🔍🚫 | `binary_sensor.powerwall_tedapi_grid_ok` | On while the gateway finds the grid in order, and its own supply to the home (the microgrid). *Grid OK* can be on while **Grid connected** is off: the grid is there, and the Powerwall isn't connected to it (an off-grid run, or just before it reconnects). |
| Grid contactor closed 🩺🔍🚫 | `binary_sensor.powerwall_tedapi_grid_contactor_closed` | On while the gateway's switch to the grid is closed. Attribute `island_mode`. |
| Site running / Site manager running 🩺🔍🚫 | `binary_sensor.powerwall_tedapi_site_running` | Off after the system shut down (attribute `shutdown_reasons`), or while the gateway's own control software isn't running. |

## Setup and connection

| Entity | Entity ID | Notes |
|---|---|---|
| **Setup health** 🩺 | `sensor.powerwall_tedapi_setup_health` | *OK* or *Needs attention*. Stays available while the gateway is down. See below. |
| Connection 🩺🚫 | `sensor.powerwall_tedapi_connection` | *Signed (v1r)* or *Wi-Fi password*: the connection actually in use. |
| **Connection path** 🩺 | `sensor.powerwall_tedapi_connection_path` | How the latest reading came: *Signed connection*, *Signed, over the Wi-Fi fallback*, *Wi-Fi password*, *Signed, through Tesla's cloud* (the cloud relay), *Cloud backup only* or *None*. Stays available when the other entities aren't. While the gateway can't be reached: `last_local_read` (when it last answered) and `last_known_settings` (the settings it last reported, with `read_at`; not recorded). |

**Setup health attributes:**

| Attribute | |
|---|---|
| `checks` | Each check and whether it passes: `password_set` and `signed_connection` (signed setups; no `password_set` without the customer login), `gateway_reachable` (not for cloud only, unless it reads the gateway through Tesla's cloud), `energy_counters` (only where the counters are read: not without the customer login, nor for cloud only), `cloud_backup` (when a cloud backup is set up). |
| `problems` | The checks that fail. |
| `wifi_fallback` | Whether a Wi-Fi fallback address is set (signed setups). |
| `wifi_fallback_reachable` | Whether the Wi-Fi fallback address answered at the last check (every 30 minutes); empty until checked or without one. It doesn't turn **Setup health** to *Needs attention*; a repair appears after an hour without an answer, if the address has answered before. |
| `cloud_linked` | Whether a cloud backup is set up. |
| `cloud_backends` | Per backup: `ok`, `can_change_settings`, `failures`, `last_ok`. |
| `cloud_token_expires` | When the Owner API access token expires (it's renewed automatically). |
| `cloud_last_ok` | The last successful cloud read. |
| `read_times` | How the gateway answered in the last hour, for full and power-only reads: `count`, `median_s`, `slowest_s`, `failed`, `timeouts` and the connection `paths` used; `loop_delay_ms` (how late Home Assistant ran a task: high values mean Home Assistant was busy, not the gateway slow); and `dispatch_level_age_s` (how old the battery level was at battery dispatch renewals). Not recorded. |

*Needs attention* about the cloud only appears when **no** backup can change settings; a single failing backup gets its own repair instead.
