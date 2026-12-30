# FAQ

## Getting started

**Do I need a Tesla account?**
For the signed connection, you need **one** Tesla sign-in, once, to register the access key with your Powerwall: your Tesla account, a Teslemetry token or your own Tesla Fleet developer app ([which one](setup.md#which-connection-and-which-sign-in)). The Wi-Fi password connection needs none. [Cloud only](setup.md#d-cloud-only-no-local-connection) needs one and keeps it. After the key is registered, local control never uses the sign-in. Keeping it linked gives you a [cloud backup](cloud-backup.md) for when Home Assistant can't reach the gateway, and access to Storm Watch and the tariff. Or remove it at the end of setup: [local only](configuration.md#local-only).

**Why can't the key be registered locally, with just the gateway password?**
The Powerwall accepts a key sent over its own Wi-Fi, but in testing such a key never verified. Keys only verify when the registration comes through Tesla's cloud.

**Do I need to reserve the gateway's IP address?**
Usually not. When your router gives the gateway a new address, Home Assistant notices it (DHCP discovery) and updates the address if it recognises the gateway by its network (MAC) address. It learns that the first time it sees the gateway at the address you set up. Your gateway password is never sent to a newly discovered device. If the gateway shows up under **Discovered** instead, select **Add** and enter the password once: it's then recognised from then on.

**Does my Home Assistant need a second Wi-Fi adapter?**
Not with the recommended signed connection, which works over your normal home network. Only the Wi-Fi password connection needs Home Assistant on the Powerwall's own Wi-Fi.

**Does this expose Home Assistant or my Powerwall to the internet?**
No. Everything runs on your network (a cloud-only entry reads from Tesla instead). The Tesla sign-in that registers the key, and the cloud backup if you keep one, only make outgoing calls: to Tesla, or to Teslemetry with a Teslemetry sign-in.

**The gateway refuses its password, and I don't have a customer password. Can I still get local control?**
Yes, with a **signed connection without the customer login**: tick the box on the gateway page and register or upload a key. You lose the gateway's energy counters and the sensors made from them (with a cloud backup, Tesla's history stands in for the energy sensors), nothing else. See [Which password?](setup.md#which-password)

**Home Assistant can't reach my Powerwall on the network. Can I still use it?**
Yes, with [cloud only](setup.md#d-cloud-only-no-local-connection): power, battery level, grid status, energy (kWh) from Tesla's history and the settings through a Tesla sign-in; with a registered key, the gateway's own readings through Tesla's cloud too, and optionally battery dispatch, max backup and going off-grid through it. A local connection can be added later.

**Does it work with a Powerwall 2?**
Yes, and users have tested it. On a Powerwall 2 with a Backup Gateway 1, readings, settings, force charge and discharge, max backup and going off-grid work over the signed connection on the home network. Another user reads five Powerwall 2s behind a Backup Gateway 2, with each battery's temperature, power and voltage. A Powerwall+ is expected to work too, but nobody has reported on one yet. The firmware versions are in [Compatibility](compatibility.md#firmware).

**Does it work with more than one Powerwall?**
Yes. Several Powerwalls and Expansion Packs behind one gateway are read together, and each can have its own device. One user runs it with four Powerwall 3s behind a Backup Gateway 2, another with five Powerwall 2s. See [Compatibility](compatibility.md#models).

**Does it still work on the latest Powerwall firmware?**
Yes, as of December 2026. On a Powerwall 3 with firmware 26.34 to 26.42.2 everything runs locally. Firmware 27.2.0 refuses force charge and discharge on the local connection; readings, settings and max backup stay local, and force charge and discharge can go through Tesla's cloud (an option). [Compatibility](compatibility.md#firmware) lists each firmware that was reported.

**I read that the Powerwall 3 has no local API. How does this work?**
A Powerwall 3 doesn't offer the older local interface that Home Assistant's own Powerwall integration uses on the home network. This integration uses the gateway's TEDAPI interface instead, with an access key that the setup wizard registers once. That works on a Powerwall 3 over your home network.

**Where's the gateway password?**
On the QR sticker inside the Powerwall's cover. On a Powerwall 3 it's behind the front glass, lower left; that is the one to use also with a Backup Gateway 2, whose own password is refused. A Backup Gateway 1, or a gateway that no longer takes its default password, needs another one: see [Which password?](setup.md#which-password)

## Readings

**Why is Battery level different from Battery state of energy?**
**Battery level** uses the Tesla app's scale, which hides the bottom 5 %. **Battery state of energy** is the gateway's raw value, 2–4 points higher. Use **Battery level** everywhere.

**Why is Battery health above 100 %?**
It compares the measured capacity with Tesla's rated 13.5 kWh per pack. New batteries have more capacity than rated.

**Can I use the sensors in the Energy dashboard?**
Yes: the lifetime energy sensors are made for it. See [Energy dashboard](energy-dashboard.md). A cloud-only entry gets them from Tesla's own history, as does a signed connection without the customer login when it has a cloud backup; without one, use Home Assistant's **Integral** helper on the power sensors.

**How often does it update?**
Every 30 seconds by default (10–300 s in the options). Power, battery level and grid status can be read as often as every 5 seconds with **Fast polling interval for power**. See [Data updates](how-it-works.md#data-updates).

**Can I see where my energy goes?**
Yes: the [energy flow](entities.md#energy-flows) sensors split solar, battery and grid energy into seven flows (solar to home, battery to grid, and so on), in kWh.

**Why don't the energy flows add up to Home energy consumed?**
The flows are the energy delivered at the gateway. The gateway's **Home energy consumed** also counts the Powerwall's own conversion and standby use, typically 80–220 W. For the same reason, **Battery round-trip efficiency** is measured at the battery and reads higher than the round trip seen from the grid: a figure in the high 90s is normal. Its attributes show the two lifetime counters it divides (`charged_kwh`, `discharged_kwh`) and `basis: battery_side_lifetime`. To chart that use, see [What the Powerwall uses itself](dashboards.md#what-the-powerwall-uses-itself).

**Why does Solar energy produced rise a little at night?**
With solar on a separate inverter, measured by one of the gateway's current transformers, the gateway's own solar counter can step up by a few Wh during the night (steps of 0.004 kWh, a few kWh a year at most) while **Solar power** reads 0 or a few watts below. Most likely the gateway adds up measurement noise. The sensor passes the gateway's counter on unchanged, so its total matches the gateway's.

**What happens during a power cut?**
**Grid connected** turns off within one poll, the outage is counted, and `tesla_tedapi_grid_outage` fires, as long as Home Assistant and your network have power (a UPS helps). The cut itself doesn't turn on **Problem**; the alerts the Powerwall lists during it, such as *Off-grid* and *Grid fault disconnect*, are notices.

## Control

**Will it conflict with the Tesla app?**
No: they change the same settings, and the last change wins. The integration shows changes made in the app within one poll.

**Will it conflict with my retailer or virtual power plant (VPP)?**
It can. They control the Powerwall from Tesla's cloud and may change modes, the reserve or grid charging. If your settings keep changing back, that's the likely cause. Keep automations that fight them to a minimum. With a cloud backup, **VPP event active** and **VPP event** show when Tesla runs an event and when the next one starts ([Entities](entities.md)), so automations can stand aside.

**Why does my grid charging setting turn back on by itself?**
The Powerwall sometimes drops the setting from its own configuration. The integration writes it back. See [Dropped settings](dropped-settings.md).

**Why does the backup reserve stop at 80 %?**
When the change goes through Tesla's cloud, Tesla caps it at 80 %. Over the signed local connection any value up to 100 % works. To charge to full, use [max backup](actions.md#tesla_tedapistart_max_backup).

**Why did my Powerwall empty itself into the grid, although export is off?**
Most likely a battery calibration: the Powerwall runs the battery almost empty at full power, whatever the operation mode and export setting, and may then charge it to full. **Battery calibrating** is on while it runs. See [Battery calibration](alerts.md#battery-calibration).

**What's the difference between dispatch and changing the operation mode?**
Changing the mode or reserve is what the Tesla app does: the Powerwall still decides how to run. A dispatch tells it exactly what power to charge or discharge at, overriding the export setting. Dispatching may affect your warranty; see [Safety](safety.md).

**What happens to a dispatch if Home Assistant restarts or crashes?**
A normal stop or restart ends the dispatch straight away and hands the battery back. After a crash or power loss, the Powerwall returns to normal within 2 minutes (5 when commands go through Tesla's cloud), because commands are sent in steps of that length. A dispatch isn't resumed after a restart.

**What happens to an off-grid run if Home Assistant restarts?**
The run is saved and picked up again, so it still reconnects on time. If Home Assistant stays down, nothing reconnects: reconnect in the Tesla app.

**Can it charge my car on surplus solar, or keep the Powerwall from emptying into the car?**
Yes, with two [blueprints](automations.md#blueprints). *Charge a car on surplus solar* sets the charging current through the car or charger integration you already use; this integration sends nothing to the car. *Keep the battery out of car charging* stops the Powerwall discharging while the charger draws power.

**Can I use it to make money exporting?**
The [blueprints](automations.md#blueprints) can discharge during price spikes. Whether that's worth it depends on your tariff and your warranty. Tesla's own Time-Based Control with a [tariff](tesla-tariff.md) is a dispatch-free alternative.

## Other integrations

**Which integration should I use for my Powerwall?**
This one if you want local readings and control, alerts, outage history and price automations with no subscription. Teslemetry or Tesla Fleet if you also want your Tesla vehicles in the same integration; they can run next to this one. [Which Powerwall integration?](comparison.md) has the full comparison, including where the others are stronger.

**Is it still maintained?**
Yes. Releases are listed on the [releases page](https://github.com/cnapagoda/ha-powerwall-tedapi/releases), each with what was tested on a real Powerwall and what was not. It is developed in the open with its users: several have contributed code (new sensors and fixes), and more send hardware and firmware reports.

**Can I keep Tesla Fleet or Teslemetry?**
Yes. This integration signs in to Tesla Fleet or Teslemetry on its own for the cloud backup and key registration, so the two don't affect each other. See [Migrating](migration.md).

**Can I share a Tesla refresh token with another integration?**
No. Each refresh replaces the token, so whichever refreshes second is signed out. Make a new token for each.

**Does this replace the core Tesla Powerwall integration?**
For local monitoring and control, yes, including on a Powerwall 3. See [Migrating](migration.md) to keep your history.

## Security

**Is it safe to keep the key on my Home Assistant?**
It's stored with owner-only permissions in `config/tesla_tedapi/`. Anyone with the key and access to your network can control the Powerwall, so keep your backups private. See [SECURITY.md](../SECURITY.md).

**How do I remove the key?**
The key this integration uses: in the Tesla app (the integration refuses to remove its own). See [Removing the integration](configuration.md#removing-the-integration). Other keys registered with the gateway, for example one that never verified, can be removed with [`remove_registered_key`](actions.md#tesla_tedapiremove_registered_key).

**Is it affiliated with Tesla?**
No. It's an independent project, and a Powerwall firmware update can change what works.
