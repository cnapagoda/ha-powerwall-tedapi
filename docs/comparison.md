# Which Powerwall integration?

Several Home Assistant integrations work with a Tesla Powerwall. They do different jobs, and most of them can run side by side. This page is an honest guide to which one fits you, including where the others are the better choice.

*Written for 2.14.0 in December 2026. The other projects change too: check their own documentation before you decide.*

## In short

| If you want | Look at |
|---|---|
| Local readings and control of a Powerwall, alerts in plain language, outage history and price automations, with no subscription | **This integration** |
| Tesla vehicles and the Powerwall in one integration, built into Home Assistant, with an optional local connection to the Powerwall, and a subscription is fine | **Teslemetry** |
| Free cloud control of vehicles and the Powerwall with your own Tesla developer app, built into Home Assistant | **Tesla Fleet** |
| Local readings from a Powerwall 2 or Powerwall+ with nothing to install from the Marketplace (HACS) | **Tesla Powerwall** (Home Assistant's own) |
| A planner that decides when to charge and discharge for you | **Predbat**, **EMHASS** or **HAEO** on top of this integration ([guides](README.md#using-it)), or a product with its own optimiser such as **PowerSync** |

## Side by side

| | This integration | Teslemetry | Tesla Fleet | Tesla Powerwall (core) | Tesla Custom |
|---|---|---|---|---|---|
| Cost | Free | Subscription | Free for typical use, with your own Tesla developer app (Tesla's API allowance applies) | Free | Free |
| Where you get it | Marketplace (HACS) default store | Home Assistant core | Home Assistant core | Home Assistant core | Marketplace (HACS), as a custom repository |
| How it reaches the Powerwall | Your own network first; Tesla's cloud as a backup, or as the only connection | Its cloud; a local connection to a Powerwall 2 or 3 can be added | Tesla's cloud | Your own network | Tesla's cloud |
| Works while the internet is down | ✅ | Partly, with its local connection | ❌ | ✅ | ❌ |
| Change settings (mode, reserve, export, grid charging) | ✅ | ✅ | ✅ | Readings, and an off-grid switch on a Powerwall 2 | ✅ |
| Force charge and discharge (battery dispatch) | ✅ local, or through Tesla's cloud as an option | ✅ local when paired, otherwise through its cloud | ❌ | ❌ | ❌ |
| Powerwall 3 | ✅ local | ✅ | ✅ through the cloud | With limitations: the combined readings only, where the Powerwall still answers it (see [Migrating](migration.md#which-integrations-can-stay)) | ✅ through the cloud |
| Powerwall 2 | ✅ local, tested by users | ✅ | ✅ through the cloud | ✅ local | ✅ through the cloud |
| Tesla vehicles | ❌ | ✅ | ✅ | ❌ | ✅ |
| What setup needs | The gateway password, one Tesla sign-in and the Powerwall's switch off and on once. Or a Tesla sign-in alone for cloud only | A sign-in at Teslemetry | A Tesla developer app | The gateway password | A Tesla refresh token |

## What this integration adds for a Powerwall

- **Alerts in plain language**, a **Problem** sensor and repairs ([Alerts](alerts.md)).
- **Grid outage history**, backup events and firmware update notices.
- **The Powerwall's own energy counters** for the Energy dashboard, energy flows and round-trip efficiency.
- **Health, capacity and temperature per battery**, with a long-term capacity trend.
- **Settings that stick:** a setting the Powerwall drops is set again ([Dropped settings](dropped-settings.md)).
- **Force charge and discharge** at a set power or to a target level, with no subscription ([Actions](actions.md)). Teslemetry has a dispatch action too.
- **Max backup, an off-grid test with automatic reconnect, and battery calibration** sensors and postponement.
- **Ready-made blueprints** for prices, storms, outages, car charging and alerts ([Automations](automations.md)).
- **A local-only mode:** nothing the integration does reaches Tesla's servers.
- **Optional MQTT** for tools outside Home Assistant ([MQTT](mqtt.md)).

## Where the others are stronger

- **Tesla vehicles.** This integration is for the Powerwall. For a car, use Teslemetry, Tesla Fleet or Tesla Custom, and keep it next to this one.
- **Built into Home Assistant.** Teslemetry, Tesla Fleet and Tesla Powerwall need nothing from the Marketplace (HACS).
- **Track record.** They have been in use for years. This integration had its first release in October 2026. It has one lead maintainer, with code contributions and hardware and firmware reports from its users.
- **A company behind it.** Teslemetry is a paid service with its own support.
- **Teslemetry's local connection.** Paired with a Powerwall 2 or 3, Teslemetry reads the live values over your network every 5 seconds and sends commands to the Powerwall directly, with its cloud as the fallback. It also has the voltage and current of each solar input on a Powerwall 3, tariff calendars, and the energy each Wall Connector delivered.
- **Updates pushed from the cloud.** Teslemetry gets new values sent to it. This integration reads the Powerwall every 30 seconds (5 seconds with fast polling) on the local connection, and every 1 to 5 minutes on cloud only.
- **The simplest start.** With the others' default setup there is no gateway password to find and no switch to press. This integration's cloud-only setup is as short, but the local connection takes those two steps.
- **Firmware changes.** A local connection depends on what the Powerwall's firmware allows. See [what works on which firmware](compatibility.md#firmware). A cloud backup keeps the settings and main readings going if a firmware update gets in the way.

## Other options

- **Tesla Powerwall (pypowerwall)** is a free local integration in the Marketplace (HACS), built on the pypowerwall library. It has readings and settings, and battery dispatch and max backup on its signed connection. Its signed connection and its cloud sign-ins are set up with command-line tools outside Home Assistant.
- **Tessie** is built into Home Assistant and works through Tessie's cloud with a subscription. It covers vehicles and the Powerwall: readings, energy history and the settings (reserve, mode, export, grid charging, Storm Watch).
- **Netzero** is a phone and web app, not a Home Assistant integration. Monitoring is free. Automations, dynamic prices and its Powerwall Control (charge, discharge or hold, on a paired Powerwall 2 or 3) need a subscription.

## Using them together

You don't have to choose. Home Assistant's own Powerwall integration, Tesla Fleet and Teslemetry can stay, and this integration can use a Teslemetry or Tesla Fleet sign-in as its cloud backup. Let one integration make the changes: see [Migrating from another integration](migration.md).
