# Cloud backup

Everything normally runs locally. A cloud backup is used **only** when the local connection can't read or change a setting:

- the gateway can't be reached, or
- you use the Wi-Fi password connection, which can't change settings locally.

It also provides the things that only exist in Tesla's cloud: **Storm Watch**, **grid services**, **VPP events**, the **off-grid vehicle charging reserve**, the **[Tesla tariff](tesla-tariff.md)**, the **Wall Connector** sensors and, for an entry without the gateway's counters, the [energy history](entities.md#energy-from-the-cloud).

A cloud backup is optional. Without one, everything that runs locally still works.

A [cloud-only](setup.md#d-cloud-only-no-local-connection) entry is the exception: it has no local connection and runs on its cloud backup alone, for readings and settings; with a registered key it can read the gateway itself through Tesla's cloud (an option), and send battery dispatch, max backup and going off-grid the same way (options of their own).

## The two backups

| | Owner API | Fleet API |
|---|---|---|
| What it uses | A Tesla account linked here (refresh token or browser sign-in) | A sign-in made here, to Tesla's official Fleet API: **Tesla Fleet** (your own Tesla developer app) or **Teslemetry** (an access token) |
| You need | A Tesla sign-in ([how](setup.md#signing-in-to-tesla)) | Tesla Fleet: a developer app ([details](setup.md#tesla-fleet-your-own-developer-app)). Teslemetry: a Teslemetry plan. Either way the energy permissions: `energy_device_data` to read, `energy_cmds` to change settings |
| Reads | Tesla's site settings, at most every 5 minutes while needed; Storm Watch and the other cloud-only values every 30 minutes; the energy history every 5 minutes when the gateway's counters aren't available | The same |
| Token | Kept and refreshed here (`config/tesla_tedapi/.pypowerwall.auth`) | Kept in this integration's entry. A Tesla Fleet token is refreshed here; a Teslemetry access token ([from its console](https://teslemetry.com/console)) isn't: when it stops working, sign in again with a new one |
| Cost | None | Tesla Fleet: Tesla doesn't charge for the live status and site details. The energy history and setting changes are in energy categories Tesla hasn't priced, so they cost nothing today. Reading the gateway or sending battery commands through Tesla's cloud uses an endpoint Tesla doesn't document or price, so it may be billed. Teslemetry: your plan |
| Risk | Tesla may stop accepting Owner API tokens one day | Tesla Fleet needs a developer app and key hosting ([details](setup.md#registering-with-the-fleet-api-developers)) |

The Fleet API is Tesla's official API. Add the Owner API as a second backup if you like. If you also use Home Assistant's Tesla Fleet or Teslemetry integration, the sign-in here is separate: neither changes the other.

## Setting it up

- **Owner API:** sign in to Tesla during setup (path A does it anyway), or later with **Configure → Link a Tesla account (Owner API)**.
- **Fleet API:** sign in to Tesla Fleet or Teslemetry during setup (path A offers both), or later with **Configure → Sign in to Tesla Fleet or Teslemetry**. That continues as a reauthentication on the integration's card. The energy site with this gateway is picked automatically.

**Configure → Cloud backup** offers the choices that are available: *None (local only)*, *Owner API*, *Fleet API*, *Fleet API, then Owner API* and *Owner API, then Fleet API*. Without a choice, a linked Tesla account is the backup.

**Configure → Unlink a cloud backup** stops using one and removes its sign-in here, including the saved Tesla tokens. **Configure → Local only** removes them all ([Local only](configuration.md#local-only)). A cloud-only entry always keeps one backup: *None*, unlinking its only backup and **Local only** aren't offered there.

Without a cloud backup, the entities that need one (Storm Watch, the off-grid reserve, Wall Connectors, the Tesla tariff, and over the Wi-Fi password connection the settings) are removed rather than left unavailable. They come back when a backup is set up again.

## How it behaves

- Settings are read from the first backup that answers. The setting entities' `cloud_backend` attribute says which one did, and `source` says `local`, `cloud` or `mixed`.
- A change the gateway doesn't take goes to the first backup that accepts it. If Tesla doesn't answer in time, it isn't sent to the other backup as well (it may still have been applied); the action reports an error instead.
- **A change made through the cloud is read back** for up to 5 minutes. If the Powerwall then reports a different value, a repair says so.
- **Tesla's cloud caps the backup reserve at 80 %.** Locally any value up to 100 % works. To charge to full and hold it, use a [max backup](actions.md#tesla_tedapistart_max_backup).
- Each backup is checked with a real read about once an hour (10 minutes after a failure). This keeps the Owner API sign-in fresh, so a broken sign-in shows up before you need it.
- When the gateway can't be reached but the cloud keeps the settings working, this is logged once as a warning, and again when the gateway answers.
- **Live status:** the backup also provides [Wall Connector](entities.md#wall-connector) readings and, with the **Cloud readings while the gateway is unreachable** option, power, battery level, battery energy remaining and full capacity while the gateway can't be reached. With the same option, **Grid status** and **Grid connected** use a recent cloud reading (`source: cloud`), and automations that watch them can react to it. The gateway's own reading still drives outage tracking and grid controls. Live status is read every minute through Teslemetry or your own Tesla Fleet app and every 5 minutes through the Owner API, only when needed.

## When a backup stops working

**Setup health** lists each backup under `cloud_backends` (`ok`, `can_change_settings`, `failures`, `last_ok`). It only shows *Needs attention* when **no** backup can change settings. A backup that needs attention gets its own repair under **Settings → Repairs**:

| Repair | What to do |
|---|---|
| *Sign in to Tesla again* | Select it and sign in again (refresh token or browser). Tesla tokens stop working when you change your password, or when another app refreshes the same token. |
| *Fleet API cloud backup is not working* | Select it to sign in to Tesla Fleet or Teslemetry again. |
| *Fleet API cloud backup can't change settings* | Select it to sign in again, and allow the energy commands (`energy_cmds`) permission. |
| *Sign in to Tesla Fleet or Teslemetry* | Set up before 2.6 through another integration's sign-in: select it to sign in here. |

## What stays local

Battery dispatch, `charge_to` / `discharge_to`, max backup, going off-grid and reconnecting are **local only** (signed connection). One exception, off by default: when the firmware refuses battery dispatch from the key (Powerwall 3 firmware 27.2.0), the option **Battery commands through Tesla's cloud when the firmware refuses them** sends that command through Tesla's cloud with the same key, through your Tesla account when it's signed in, else the Fleet API ([Actions](actions.md#tesla_tedapicharge_to--tesla_tedapidischarge_to)). Max backup, going off-grid and reconnecting have no cloud fallback on a signed connection. A cloud-only entry that reads the gateway through Tesla's cloud can send all of them that way, each with its option ([Cloud only](setup.md#d-cloud-only-no-local-connection)).
