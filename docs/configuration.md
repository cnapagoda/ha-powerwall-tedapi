# Configuration

Everything here is done in the UI: **Settings → Devices & services → Tesla Powerwall TEDAPI**.

- [Options (Configure)](#options-configure)
- [Local only](#local-only)
- [Reconfigure](#reconfigure)
- [When the Powerwall stops accepting Home Assistant](#when-the-powerwall-stops-accepting-home-assistant)
- [Removing the integration](#removing-the-integration)

## Options (Configure)

Select **Configure** on the integration. The menu offers:

| Menu item | What it does |
|---|---|
| **Settings** | The options below. |
| **MQTT** | Publish the readings, settings, status and events to MQTT, through Home Assistant's MQTT integration. Off by default. See [MQTT](mqtt.md). |
| **Cloud backup (Owner API, Fleet API)** | Choose which cloud backup to use, and in which order. See [Cloud backup](cloud-backup.md). A [cloud-only](setup.md#d-cloud-only-no-local-connection) entry runs on it, so *None* isn't offered there. |
| **Link a Tesla account (Owner API)** | Add the Owner API backup without setting the Powerwall up again (refresh token or browser sign-in). Shown when no account is linked. |
| **Sign in to Tesla Fleet or Teslemetry** | Add or renew the Fleet API backup. It asks first, then continues as a reauthentication on the integration's card; its menu has **Cancel: change nothing** if it was started by mistake. |
| **Unlink a cloud backup** | Stop using one backup and keep the other. Its sign-in here is removed, including the saved Tesla tokens. Not offered for the only backup of a cloud-only entry. |
| **Local only (remove the Tesla sign-ins)** | Remove every Tesla sign-in kept here, including the saved Tesla tokens, and turn the cloud backup off. Signed connections with a sign-in only. See [Local only](#local-only). |
| **Register a new signed key** | Make and register another key (Tesla account, Tesla Fleet or Teslemetry sign-in), or upload one. Signed connections only. It asks first, then continues as a reauthentication on the integration's card; its menu has **Cancel: keep the current key** if it was started by mistake. The key in use keeps working: the new one is kept in a file of its own, and the entry switches to it only once the Powerwall has confirmed it (the switch step at the unit) and the connection works with it. The old key file is then removed, unless another Powerwall set up here uses it. |

<details>
<summary>Screenshots: options</summary>

<img src="images/setup-11-options-menu.png" alt="Options menu" width="640">

<img src="images/setup-12-options-settings.png" alt="Settings" width="640">

</details>

### Settings

The form is in four sections: **General** (polling, fast polling, restore, one device per Powerwall), **Alerts**, **Battery dispatch** and **Advanced** (Tesla tariff, cloud readings, reading the gateway and going off-grid through Tesla's cloud, diagnostics; collapsed).

| Option | Default | Range | What it does |
|---|---|---|---|
| **Polling interval** | 30 s | 10–300 s | How often the gateway is read. See [How it works](how-it-works.md#data-updates). |
| **Fast polling interval for power** | Off (0) | 0, or 5–60 s | Reads power, battery level and grid status this often, between the full reads at the polling interval. Only used when shorter than the polling interval. Smoother power graphs and quicker dispatch limits, at the cost of more load on the gateway and a bigger database. *Reloads the integration.* See [How it works](how-it-works.md#data-updates). |
| **Restore settings when the Powerwall drops them** | On | | Writes back your grid export rule and grid charging setting when the Powerwall loses them. Signed connection only. See [Dropped settings](dropped-settings.md). Turn it off if another app is meant to manage these settings. |
| **One device per Powerwall** | On for entries set up with 2.11.0 or later; off for older ones | | Each Powerwall and Expansion Pack gets a device of its own, linked to the gateway's, with its battery pack, fan, solar input and inverter temperature sensors. Entity IDs and history stay. *Reloads the integration.* See [Several Powerwalls](setup.md#one-device-per-powerwall). |
| **Alert events for status alerts too** | Off | | By default only notices, warnings and faults create **Alert** events. Status alerts such as *Export limited* come and go every few minutes. See [Alerts](alerts.md). |
| **Problem delay** | 10 min | 1–240 min | How long a warning or fault must last before **Problem** turns on and a repair is raised. *Backup check failed* always waits at least 30 minutes, and *Gateway not ready* counts only while the Powerwall is on the grid. |
| **Don't warn when a follower Powerwall 3 is missing** | Off | | Stops the repair *A Powerwall 3 is missing from the readings*. Turn it on when Home Assistant can't reach the Powerwall's own Wi-Fi. Turning it on removes an existing repair straight away, also while the gateway can't be reached. A cloud-only entry never shows that repair. Applies without a reload. |
| **Discharges stop at the backup reserve** | On | | A discharge dispatch started without `min_soc` stops at the backup reserve. See [Safety](safety.md). |
| **Largest dispatch power** | 10,000 W | 100–30,000 W | Dispatch calls above this power are refused. Raise it only to what your installation can safely carry: number of Powerwalls, wiring and breakers, gateway and backup switch ratings, and your grid connection and export limit. See [Safety](safety.md#battery-dispatch). Within it the Powerwall decides: one Powerwall 3 refuses more than 10,000 W. |
| **Battery level may be this old** | 2 min | 1–5 min | A charge or discharge is only started or renewed on a battery level at most this old (never less than 2½ polling intervals). During a dispatch the Powerwall ignores its backup reserve: each extra minute lets a 10 kW dispatch run about 0.17 kWh further past a limit. Raise it only if a slow connection keeps pausing dispatches. Applies without a reload. |
| **Turn on grid charging for a charge** | Off | | A charge dispatch (also `charge_to`) turns on **Grid charging** if it's off, so it can draw from the grid, and turns it off again when the dispatch ends (after a restart, if Home Assistant stopped first), unless it was changed meanwhile. Charging from the grid may cost money on your tariff. |
| **Backup reserve when the firmware refuses dispatch** | Off | | When the firmware refuses battery commands from the key (Powerwall 3 firmware 27.2.0), `charge_to` and the charge-only freeze run through the backup reserve instead: set to the target (100 % for a freeze), put back when the dispatch ends, also after a restart. The Powerwall charges at its own rate, from the grid only if **Grid charging** is on. `dispatch_battery_power`, `discharge_to` and the discharge-only freeze stay refused. See [Actions](actions.md#tesla_tedapicharge_to--tesla_tedapidischarge_to). |
| **Battery commands through Tesla's cloud when the firmware refuses them** | Off | | Signed connection with a cloud backup. When the firmware refuses battery dispatch or resume from the key (Powerwall 3 firmware 27.2.0), the same command is sent again through Tesla's cloud with that key, which the gateway takes while **Remote Service Access** is on in the Tesla app (Settings → Manage Access; 30 days). While it's off, the integration opens it for 30 minutes at a time and closes it again when the commands end; for that time Tesla's support can reach the gateway too. A window you opened in the Tesla app is never changed. Commands then cover 5 minutes and are renewed every 2½ minutes: about 24 cloud requests an hour, free through your Tesla account; on your own Tesla Fleet app they go through an endpoint Tesla hasn't priced, so they may be billed. The local path is tried first at every renewal. The **Remote service access** sensor shows the grant and its expiry. Cloud only, with **Read the gateway through Tesla's cloud** on: every battery command goes this way, and its limits are checked against a battery level up to 2½ polls (12½ minutes) old; a max backup is started and cancelled this way too. See [Actions](actions.md#tesla_tedapicharge_to--tesla_tedapidischarge_to). |
| **Tesla tariff (cloud)** | Off | | Adds the **Tesla tariff** sensor, the **Tariff buy price** / **Tariff sell price** sensors, the **Buy tariff** / **Sell tariff** calendars and the `get_tariff` / `set_tariff` actions. In the **Advanced** section (collapsed), and only there once a cloud backup is set up: first **Link a Tesla account** or **Sign in to Tesla Fleet or Teslemetry** from the **Configure** menu. See [Tesla tariff](tesla-tariff.md). |
| **Read the gateway through Tesla's cloud** | Off | | Cloud-only entries with a registered key. The gateway itself is read through Tesla's cloud every 5 minutes, so the entry has the gateway's own entities (alerts, battery packs, firmware, phases…). Settings still go through the cloud backup; battery commands and going off-grid through Tesla's cloud have options of their own (**Battery commands through Tesla's cloud when the firmware refuses them**, **Go off-grid through Tesla's cloud**). On your own Tesla Fleet app each read is several requests to an endpoint Tesla hasn't priced, so they may be billed. See [Cloud only](setup.md#d-cloud-only-no-local-connection). In the **Advanced** section. *Reloads the integration.* |
| **Go off-grid through Tesla's cloud** | Off | | Cloud-only entries with **Read the gateway through Tesla's cloud** on. `go_off_grid`, `reconnect_grid` and their buttons send the command through Tesla's cloud with the registered key. The reconnect at the end of a run goes the same way, so it needs Tesla's cloud and your internet connection; the battery level that ends a run is read every 5 minutes. Not for curtailment runs, and it can't be turned off during a run. Tested on a Powerwall 3 (26.42.2), with the manual and the timed reconnect. Read [Safety](safety.md#going-off-grid) first. In the **Advanced** section. *Reloads the integration.* |
| **Cloud readings while the gateway is unreachable** | Off | | While the gateway can't be reached, power, battery level, **Battery energy remaining**, and **Battery full capacity** use the cloud backup (attribute `source: cloud` and sample time `last_updated`, typically up to 1–5 minutes ago). **Grid status** and **Grid connected** can also use a recent cloud reading. See [Cloud backup](cloud-backup.md#how-it-behaves). Energy counters stay *unavailable*. Through Teslemetry or your own Tesla Fleet app the cloud is then read every minute, through the Owner API every 5 minutes: those calls count on your Teslemetry plan; on your own Tesla Fleet app Tesla doesn't charge for them. In the **Advanced** section, once a cloud backup is set up. |
| **Gateway configuration in diagnostics** | Off | | Adds the gateway's own configuration to diagnostics downloads, with serial numbers, MAC addresses, location (the country, grid code and time zone stay), names, the tariff's plan and retailer, and credentials removed. Useful for bug reports. |

> [!NOTE]
> The settings above apply straight away, except **Fast polling interval for power**, **One device per Powerwall**, **Tesla tariff (cloud)**, **Read the gateway through Tesla's cloud**, **Go off-grid through Tesla's cloud** and, on a cloud-only entry, **Battery commands through Tesla's cloud when the firmware refuses them**. Changing any of those, the **MQTT** options, the cloud backup, a linked account or the connection (**Reconfigure**) reloads the integration: **a battery dispatch that is running ends** (reason `unloaded`) and the battery goes back to normal. An off-grid run continues: it's saved and picked up again.

## Local only

A signed connection needs a Tesla sign-in once, to register its key. After that it can run with no Tesla sign-in kept: choose *Remove it: local only* at the end of setup, or **Configure → Local only** later. Nothing the integration does then reaches Tesla's servers.

What stops working:

- Storm Watch, grid services, VPP events, the Tesla app's day figures (**Self-powered today**, **Estimated energy value yesterday**), the off-grid reserve, Wall Connectors and the Tesla tariff, and what only Tesla reports about the site (**Backup capable**, **Permission to operate**). Their entities are removed; their history is kept.
- Changing settings while Home Assistant can't reach the gateway.
- Registering a new key needs a Tesla sign-in again; you can remove it again afterwards ([below](#when-the-powerwall-stops-accepting-home-assistant)).

To keep the sign-in but not use it, choose **Configure → Cloud backup → None** instead. To go back, **Link a Tesla account** or **Sign in to Tesla Fleet or Teslemetry**.

## Reconfigure

**⋮ → Reconfigure** on the integration changes the connection without setting it up again:

| Field | |
|---|---|
| **Gateway address** | The gateway's address on your home network. You rarely need this: a new address is picked up by itself through DHCP discovery once the gateway's MAC address is known. |
| **Gateway password** | The whole QR-sticker password (upper case). Most gateways only use its last 5 characters for the customer login, but enter the whole password: some gateways need it, and so does the Wi-Fi connection. On a Backup Gateway 1 (part number `1118431-…`) it's usually the Legacy password set in the Tesla One app, not the sticker password. See [Which password?](setup.md#which-password) |
| **Signed connection without the customer login** | For a gateway that refuses the login when you don't have its customer password. Signed only; the **Customer password** field is then ignored, and the [sensors made from the energy counters](entities.md) aren't created (with a cloud backup, the lifetime and today ones come from Tesla's history). Untick it to use the login again. See [Which password?](setup.md#which-password) |
| **Customer password** (optional) | Only if the gateway's customer login password was changed and no longer matches the sticker, or the gateway no longer takes its default password (some do since firmware 24.36). Used as it is for that login; the sticker password is still needed for the Powerwall's Wi-Fi, and is checked at the Wi-Fi fallback address if you enter one and it answers. Leave it empty otherwise. |
| **Use Tesla's cloud only** | Only with a cloud backup. Stops using the local connection; see [Cloud only](setup.md#d-cloud-only-no-local-connection). Not while an off-grid run started here is on. |
| **RSA private key file** | Full path to the key on the Home Assistant host, for example `/config/tesla_tedapi/tedapi_rsa_private.pem`. Giving a key switches a Wi-Fi password entry to signed. Leave it empty for the Wi-Fi password connection. |
| **Wi-Fi fallback address (signed only)** | Usually `192.168.91.1`, used when the home-network address stops answering, and to read follower Powerwall 3s (see [Several Powerwalls](setup.md#several-powerwalls)). A Powerwall 2 also gives its network status only over it. Leave it empty if Home Assistant can't reach the Powerwall's Wi-Fi, or if the signed connection already uses `192.168.91.1` (followers are then read over it). Home Assistant checks every 30 minutes that it answers, and raises a repair after an hour without an answer. |

The gateway must still be the same Powerwall (same DIN); to add a different one, add the integration again.

<details>
<summary>Screenshot: the end of the Reconfigure form</summary>

<img src="images/setup-15-reconfigure.png" alt="Reconfigure: key file, Wi-Fi fallback, customer password and the two choices new in 2.10.0" width="640">

</details>

On a cloud-only entry the same form adds the local connection (there is no cloud-only box to untick): enter the gateway address and password. A signed connection needs the file of a key that is already registered ([path B](setup.md#b-upload-a-key-that-is-already-registered)); the wizard's key registration isn't offered here. The sign-in stays as the cloud backup.

For a cloud-only entry, the **Polling interval**, **Tesla tariff (cloud)** and, with a registered key, **Read the gateway through Tesla's cloud** settings matter. Without that last one, readings always come from the cloud and the other options act on a local connection the entry doesn't have; with it, the entry has the gateway's own readings, so **One device per Powerwall**, the **Alerts** options and **Gateway configuration in diagnostics** apply too, and **Battery commands through Tesla's cloud when the firmware refuses them** and **Go off-grid through Tesla's cloud** decide which commands it can send.

## When the Powerwall stops accepting Home Assistant

On a signed connection, if the gateway keeps refusing the password (3 polls in a row) or the key (10 polls), Home Assistant shows **Reauthenticate** on the integration's card. Choose:

- **Enter the gateway password again**,
- **Register the key again** (Tesla account, Tesla Fleet or Teslemetry sign-in), or
- **Upload a different key**, or
- **Sign in to Tesla Fleet or Teslemetry again** (when the entry has that sign-in).

When it's the key that's refused (the password still works), the prompt says so and offers a new key first. Meanwhile the settings keep working through the cloud backup, if you have one, and with a **Wi-Fi fallback address** the readings come over the Powerwall's own Wi-Fi, read-only.

A signed connection without the customer login has no password to refuse. If its gateway starts asking for the login, that counts as a refused password, and **Enter the gateway password again** turns the login back on.

On a [local only](#local-only) setup, registering a new key needs a Tesla sign-in once; afterwards you choose whether to keep it as the cloud backup or remove it again.

On the Wi-Fi password connection there's no such prompt: the readings go *unavailable* (or come from the cloud backup, with **Cloud readings while the gateway is unreachable**). Enter the password again under [**Reconfigure**](#reconfigure).

Common causes: the key was removed in the Tesla app, the Powerwall was reset, or a firmware update changed signed access (a separate repair says so after an update).

If the **Tesla sign-in** for the cloud backup stops working, **Settings → Repairs** offers *Sign in to Tesla again*.

## Removing the integration

1. **Settings → Devices & services → Tesla Powerwall TEDAPI → ⋮ → Delete.** This removes the entities and the integration's saved state (alert start times, the settings it restores, outage counts).
2. The key and the Tesla sign-in stay in `config/tesla_tedapi/`, because another entry may use them. If you don't set the Powerwall up again, delete that folder.
3. The key stays registered on the Powerwall. Remove it in the Tesla app if you don't want it any more.
4. If you installed through the Marketplace (HACS): **Marketplace (HACS) → Tesla Powerwall TEDAPI → ⋮ → Remove**, then restart Home Assistant. For a manual install, delete `config/custom_components/tesla_tedapi/` and restart.
5. Check your automations, scripts and dashboards for entities that no longer exist.
