# Tesla Powerwall TEDAPI for Home Assistant

[![Marketplace (HACS)](https://img.shields.io/badge/Marketplace%20%28HACS%29-Default-41BDF5.svg)](https://hacs.xyz)
[![Release](https://img.shields.io/github/v/release/cnapagoda/ha-powerwall-tedapi)](https://github.com/cnapagoda/ha-powerwall-tedapi/releases)
[![Validate](https://github.com/cnapagoda/ha-powerwall-tedapi/actions/workflows/validate.yml/badge.svg)](https://github.com/cnapagoda/ha-powerwall-tedapi/actions/workflows/validate.yml)
[![Tests](https://github.com/cnapagoda/ha-powerwall-tedapi/actions/workflows/tests.yml/badge.svg)](https://github.com/cnapagoda/ha-powerwall-tedapi/actions/workflows/tests.yml)
![GitHub all releases][download-all]
![GitHub latest release][download-latest]

**A free Home Assistant integration for the Tesla Powerwall 3, Powerwall 2 and Powerwall+: local monitoring and control, alerts and price automations, with no subscription.** On the local connection, readings and control keep working when the internet is down. If Home Assistant can't reach the Powerwall on your network, it also works through Tesla's cloud alone. Force charge or discharge the battery on price signals, have the settings your Powerwall drops put back, and see outages and alerts as they happen. Tested on the **Powerwall 3**, with or without Expansion Packs, and on the **Powerwall 2**.

<img src="https://raw.githubusercontent.com/cnapagoda/ha-powerwall-tedapi/main/docs/images/setup-10-device.png" alt="Tesla Powerwall 3 in Home Assistant: device page with local controls and sensors" width="640">

## Why this integration

- **Free and open source.** MIT license, no subscription, in the Marketplace (HACS) default store.
- **Local first.** Readings every 30 seconds and control on your own network. Tesla's cloud is needed once, to register the key, and after that only if you want it as a backup.
- **Cloud only when you need it.** No path from Home Assistant to the Powerwall? Set it up with a Tesla sign-in alone, and add the local connection later without losing entities.
- **For Powerwall 3 and Powerwall 2.** Tested on both, with Expansion Packs and with several Powerwalls on one gateway ([Compatibility](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/compatibility.md)).
- **Built for automations.** Force charge and force discharge, ready-made blueprints for any price sensor, and support for the common energy planners.
- **Runs alongside what you have.** Home Assistant's own Powerwall integration, Tesla Fleet and Teslemetry can stay ([Migrating](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/migration.md)).
- **A setup wizard, no command line.** It finds the Powerwall on your network and registers the access key for you.
- **Not sure which integration fits you?** [Which Powerwall integration?](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/comparison.md) compares it with Teslemetry, Tesla Fleet and Home Assistant's own Powerwall integration, including where they are the better choice.

## Where it stands

*As of 2.14.0, December 2026.*

- **Current firmware works.** On a Powerwall 3 with firmware 26.34 to 26.42.2, everything runs on your own network. On 27.2.0, readings, settings and max backup stay local; the firmware refuses force charge and discharge locally, so they go through Tesla's cloud (an option). Details per firmware: [Compatibility](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/compatibility.md#firmware).
- **Confirmed by users, not only by the maintainer:** a Powerwall 3 with an Expansion Pack, four Powerwall 3s behind a Backup Gateway 2, a Powerwall 2 with a Backup Gateway 1, and the readings of five Powerwall 2s behind a Backup Gateway 2 ([Compatibility](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/compatibility.md#models)).
- **Maintained.** Every change runs through more than 1,300 automated tests, and each release says what was tested on a real Powerwall and what was not.

## What you get

### Monitor

- **Live readings every 30 seconds, without the cloud:** solar, battery, grid and home power, battery level, grid voltage and frequency, per-input solar on a Powerwall 3. Optional fast polling reads power as often as every 5 seconds.
- **Energy dashboard:** lifetime and daily energy (kWh) from the Powerwall's own counters.
- **Where your energy goes:** solar, battery and grid flows in kWh, what the Powerwall uses itself, and battery round-trip efficiency.
- **Battery health:** health per pack, temperatures, fans and a long-term capacity trend.
- **Phase and meter detail:** voltage per phase and the gateway's meter readings, where the gateway reports them.
- **Several Powerwalls:** optionally one device per Powerwall and Expansion Pack, linked to the gateway. A follower Powerwall that can't be read is still listed.
- **Gateway details:** network connection and signal, registered keys, and the firmware of a Powerwall 3's components.

### Control

- **Settings from your local network:** operation mode, backup reserve, grid charging, grid export, the Time-Based Control strategy, and the site import and export limits.
- **Force charge and force discharge (battery dispatch):** charge or discharge at a set power, to a target level, or one way only. Or discharge only as much as the house uses, without exporting. See the [battery dispatch actions](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/actions.md#battery-dispatch-start-here).
- **Settings that stick:** when the Powerwall drops a setting by itself, the integration sets it again ([Dropped settings](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/dropped-settings.md)).
- **Dashboard buttons:** stop a battery dispatch, hold the battery, start or cancel a max backup, postpone a calibration or reconnect to the grid with one press.

### Backup and outages

- **Backup tools:** start a max backup, follow Storm Watch, and test your backup by going off-grid with an automatic reconnect.
- **Knows when something is wrong:** Tesla's alert codes in plain language, a **Problem** sensor, repairs, grid outage history, firmware update notices and a notice when a battery suddenly loses capacity.

### Automate

- **Ready-made blueprints** for cheap charging, price spikes, negative feed-in, time-of-use, reserve schedules, storms, outages, surplus solar and alerts. The price blueprints work with any price sensor (Amber, Octopus, Nord Pool, Tibber and others): see [Automations & blueprints](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/automations.md).
- **Car charging:** charge a car on surplus solar, and keep the Powerwall from emptying into the car.
- **Energy planners:** [Predbat](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/predbat.md), [EMHASS](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/emhass.md), [HAEO](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/haeo.md) and [evcc](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/evcc.md) can control the battery locally.
- **Optional MQTT:** readings, settings, status and events on your MQTT broker, and optional commands, for tools outside Home Assistant ([topics](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/mqtt.md)).

### Connect your way

- **Local, with an optional cloud backup:** a Tesla cloud backup (your Tesla account, Tesla Fleet or Teslemetry) keeps the settings usable when the gateway can't be reached, and can also show power, battery level, energy remaining and the grid status.
- **Local only:** nothing the integration does reaches Tesla's servers.
- **Cloud only, when there's no way to the gateway:** readings, energy (kWh) and settings through a Tesla sign-in alone. A local connection can be added later without losing entities. With a registered key, alerts, battery packs and firmware can be read, and battery dispatch, max backup and going off-grid can be sent, through Tesla's cloud (options).
- **More from the cloud backup:** Wall Connector power, state and energy charged today, Tesla's tariff as buy and sell price sensors and calendars, VPP events, and the Tesla app's own **Self-Powered** and **Energy Value** figures.
- **Easy setup:** if Home Assistant's own Powerwall integration is set up, the wizard takes the address and password from there. It also handles a gateway that refuses its customer login.

> ⚠️ **Not affiliated with Tesla.** A Powerwall firmware update can change how the local connection behaves; with a cloud backup, the settings and the main readings carry on through Tesla's cloud. Battery dispatch overrides your export setting (not the site limits your installer set) and may affect your warranty; going off-grid disconnects your house from the grid. Read [Safety](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/safety.md) and the [disclaimer](#disclaimer) before you use them.

## Quick start

1. **Install** through the Marketplace (HACS): search for **Tesla Powerwall TEDAPI**, download it, and restart Home Assistant. It's in the Marketplace (HACS) default store, so you don't need to add a custom repository.

   [![Open in Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=cnapagoda&repository=ha-powerwall-tedapi&category=integration)

2. **Find the gateway password.** It's on the QR sticker inside the Powerwall's cover (Powerwall 3: behind the front glass, lower left).
3. **Add the integration:** **Settings → Devices & services → Add integration → Tesla Powerwall TEDAPI** (or **Add** under *Discovered*).

   [![Add integration](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=tesla_tedapi)

4. **Choose *Register a new key*,** sign in to Tesla once, then switch the Powerwall's **On/Off switch off for about 15 seconds and back on** within 10 minutes (Powerwall 3; other models: [Quick start](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/quick-start.md)). The wizard notices the confirmation by itself.
5. **Add the energy sensors to the Energy dashboard** ([how](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/energy-dashboard.md)).

The full walkthrough, with screenshots and the other ways to connect, is in **[Quick start](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/quick-start.md)** and **[Setup](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/setup.md)**.

## Requirements

| | |
|---|---|
| Home Assistant | 2026.1 or newer (2026.3 or newer shows the integration's icon). Only Home Assistant releases from the last 12 months are supported. |
| Powerwall | Powerwall 3 is tested, with or without Expansion Packs. Powerwall 2 is tested by users: readings and control over the signed connection with a Backup Gateway 1, and readings with a Backup Gateway 2. Powerwall+ is expected to work the same way. Over Wi-Fi with the gateway password, all of them give readings. See [Compatibility](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/compatibility.md). |
| Network | Signed connection (recommended): the gateway on your home network. Wi-Fi password connection: Home Assistant joined to the Powerwall's own Wi-Fi `192.168.91.1`. Cloud only: no path to the Powerwall needed. See [Which connection?](#which-connection) |
| Tesla sign-in | Signed connection: one sign-in, needed once to register the key: your **Tesla account**, **Teslemetry** or **Tesla Fleet**. Optional afterwards: keep it as the cloud backup, or remove it (local only). Wi-Fi password connection: none. Cloud only: one sign-in, which is kept. |
| Languages | English, German, French, Dutch, Spanish, Italian, Polish, Brazilian Portuguese. |

## Documentation

| Getting started | Using it | Reference | Help |
|---|---|---|---|
| [Quick start](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/quick-start.md) | [Energy dashboard](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/energy-dashboard.md) | [Entities](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/entities.md) | [Troubleshooting](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/troubleshooting.md) |
| [Setup in detail](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/setup.md) | [Dashboards](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/dashboards.md) | [Actions](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/actions.md) | [FAQ](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/faq.md) |
| [Configuration](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/configuration.md) | [Automations & blueprints](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/automations.md) | [Events](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/events.md) | [Compatibility](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/compatibility.md) |
| [Migrating from another integration](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/migration.md) | [Alerts](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/alerts.md) | [Cloud backup](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/cloud-backup.md) | [Safety](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/safety.md) |
| [Which Powerwall integration?](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/comparison.md) | [Tesla tariff](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/tesla-tariff.md) | [Dropped settings](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/dropped-settings.md) | [How it works & limitations](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/how-it-works.md) |
| | Energy planners: [Predbat](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/predbat.md), [EMHASS](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/emhass.md), [HAEO](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/haeo.md), [evcc](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/evcc.md) | [MQTT](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/mqtt.md) | |

## Which connection?

The signed and Wi-Fi password connections use the gateway's local interface (TEDAPI). The signed one (*v1r*) adds a key that your Powerwall trusts, which unlocks local control. Cloud only is for a Powerwall that Home Assistant can't reach on the network.

| | Signed (v1r), recommended | Wi-Fi password (monitoring only) | Cloud only |
|---|---|---|---|
| Readings | ✅ local | ✅ local | ☁️ power, battery level, grid status and energy (kWh), every 1 to 5 minutes |
| Change mode, reserve, grid charging, export | ✅ local (cloud backup if set up) | ☁️ only through a cloud backup | ☁️ |
| Battery dispatch, max backup, go off-grid | ✅ (on firmware 27.x, which refuses dispatch locally, it works through Tesla's cloud: option) | ❌ | ☁️ only with a registered key, sent through Tesla's cloud (options, off by default) |
| Energy counters, alerts, battery packs | ✅ | ✅ | ☁️ energy from Tesla's history; alerts and packs only with a registered key, read through Tesla's cloud |
| Reaches the Powerwall at | Its home-network address, or its Wi-Fi | Its Wi-Fi only (Home Assistant must join `TeslaPW_…`) | Tesla's cloud |
| Needs | The gateway password, and a key the wizard registers once with **one** Tesla sign-in: your Tesla account, Teslemetry or Tesla Fleet | The gateway password. No Tesla sign-in | A Tesla sign-in, which is kept |

A gateway that refuses its customer login can still use the signed connection, on the key alone and without the gateway's energy counters: see [Which password?](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/setup.md#which-password)

By situation:

| Your situation | Use |
|---|---|
| The Powerwall is on your home network and you have the gateway password | **Signed.** Most people |
| You only want readings, with no Tesla account at all | **Wi-Fi password** (monitoring only). Home Assistant has to join the Powerwall's own Wi-Fi |
| No way to the Powerwall: another building or network, Home Assistant hosted elsewhere, or no gateway password | **Cloud only.** Add a local connection later with *Reconfigure* if that changes |
| You use Teslemetry and want kWh and the settings without touching the gateway | **Cloud only** with your Teslemetry token (readings every minute), or **Signed** with the same token for local control |
| Nothing may reach Tesla's servers | **Signed**, then remove the sign-in at the end (local only), or **Wi-Fi password** |

The full table, with the sign-in to use for each: [Which setup fits me?](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/setup.md#which-setup-fits-me)

## Getting help

- Check [Troubleshooting](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/troubleshooting.md) and the [FAQ](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/docs/faq.md).
- Open an [issue](https://github.com/cnapagoda/ha-powerwall-tedapi/issues/new/choose) with the integration's diagnostics attached (**Settings → Devices & services → Tesla Powerwall TEDAPI → ⋮ → Download diagnostics**).
- Running it on a Powerwall 2, Powerwall+ or several Powerwalls? A [hardware report](https://github.com/cnapagoda/ha-powerwall-tedapi/issues/new?template=hardware_report.yml) helps everyone.
- Security issues: report them privately, see [SECURITY.md](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/SECURITY.md).

## Credits

- [pypowerwall](https://github.com/jasonacox/pypowerwall) by Jason Cox and contributors: the TEDAPI, v1r signing, dispatch and Tesla login work this integration was built on until 2.10.0, and that aiopytedapi is ported from.
- [aiopytedapi](https://github.com/cnapagoda/aiopytedapi): the async TEDAPI and Tesla Owner API client this integration uses.
- [Tesla-API](https://github.com/Matthew1471/Tesla-API) research by Matthew1471 into the gateway's battery dispatch fields.
- [BJReplay](https://github.com/BJReplay) for testing on a Powerwall 2 with a Backup Gateway 1: setup, readings, settings, battery dispatch, max backup and going off-grid over the signed connection, and for the calibration alert blueprint idea.
- [aggiehouse](https://github.com/aggiehouse) for the Powerwall 2 sensors for inverter temperature, electrical diagnostics and cell temperatures, tested on five Powerwall 2s with a Backup Gateway 2.
- [Teslemetry](https://github.com/Teslemetry) for finding that Powerwall 3 firmware 27.2.0 still takes battery dispatch through Tesla's cloud while Remote Service Access is on, and [Ed Hull](https://github.com/edhull) for bringing it to [#52](https://github.com/cnapagoda/ha-powerwall-tedapi/issues/52): the cloud path for refused battery commands follows from that.

## Contributing

See [CONTRIBUTING.md](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/CONTRIBUTING.md) and the [Code of Conduct](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/CODE_OF_CONDUCT.md). What changed in each version is in the [CHANGELOG](https://github.com/cnapagoda/ha-powerwall-tedapi/blob/main/CHANGELOG.md).

## Disclaimer

This integration is provided "as is", without warranty of any kind, under the MIT license. It controls electrical equipment, and nobody knows every way that could go wrong. You are responsible for how you use it: for staying within what your installation can safely carry, your network operator's rules (including export limits) and your Powerwall warranty. The author is not liable for any damage, loss, cost or penalty that results.

## License

MIT

[download-all]: https://img.shields.io/github/downloads/cnapagoda/ha-powerwall-tedapi/total
[download-latest]: https://img.shields.io/github/downloads/cnapagoda/ha-powerwall-tedapi/latest/total
