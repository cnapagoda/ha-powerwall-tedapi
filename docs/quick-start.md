# Quick start

This is the recommended path: a **signed (v1r) connection** over your home network, with the key registered through a Tesla sign-in. For the other options, see [Which connection and which sign-in?](setup.md#which-connection-and-which-sign-in) It takes about 15 minutes, most of it waiting for the Powerwall.

**No way for Home Assistant to reach the Powerwall?** Skip this page and set up [cloud only](setup.md#d-cloud-only-no-local-connection): a Tesla sign-in is all it needs, and a local connection can be added later. Not sure which fits? See [Which setup fits me?](setup.md#which-setup-fits-me)

## Before you start

You need:

- **Home Assistant 2026.1 or newer.** The Marketplace is built in from 2026.11; on older versions, install [HACS](https://hacs.xyz) first.
- **The gateway password.** It's printed on the QR sticker inside the Powerwall's cover. On a Powerwall 3 it's behind the front glass, lower left. Take a photo of it.
- **One Tesla sign-in**, needed once to register the key: your **Tesla account** (most people), a **Teslemetry** token, or your own **Tesla Fleet** developer app. See [which sign-in](setup.md#which-connection-and-which-sign-in).
- **Physical access to the Powerwall** for a few minutes: you'll switch it off and on once.
- **The Powerwall on your home network** (Wi-Fi or Ethernet), so Home Assistant can reach it.

## 1. Install

1. In Home Assistant open **Marketplace (HACS)**, search for **Tesla Powerwall TEDAPI**, open it and select **Download**.
2. **Restart Home Assistant.**

[![Open in Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=cnapagoda&repository=ha-powerwall-tedapi&category=integration)

It's in the Marketplace (HACS) default store, so you don't need to add a custom repository.

Without the Marketplace (HACS): download the latest release, copy `custom_components/tesla_tedapi` into your `config/custom_components/` folder, and restart.

## 2. Add the integration

Go to **Settings → Devices & services**. If Home Assistant has already found the gateway, it's listed under **Discovered**: select **Add**. Otherwise select **Add integration → Tesla Powerwall TEDAPI**.

[![Add integration](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=tesla_tedapi)

1. **Find the gateway.** Choose **Search my network** (about 20 seconds) and pick your Powerwall, or **Enter the gateway address** yourself. If Home Assistant's own Powerwall integration is set up, you can choose **Use the settings of Home Assistant's Powerwall integration** instead: the address is filled in for you. Your router usually lists it as `teslapw_…`. (If Home Assistant has no way to reach the Powerwall, choose **Cloud only** instead: see [Setup](setup.md#d-cloud-only-no-local-connection).)
2. **Enter the gateway password** from the QR sticker. It's checked straight away.
3. Leave **Wi-Fi fallback address** empty unless Home Assistant can also reach the Powerwall's own Wi-Fi, and leave **Signed connection without the customer login** unticked.

<img src="images/setup-03-gateway.png" alt="Gateway address and password" width="560">

## 3. Register the key

1. Choose **Register a new key (recommended)**.

   <img src="images/setup-04-access.png" alt="Choose how to connect" width="560">

2. **Sign in to Tesla.** Choose *Tesla account*, *Teslemetry* or *Tesla Fleet*. For a Tesla account, the easiest way is a **refresh token** from a token app such as *Auth app for Tesla* (iOS, macOS, Android) or *Tesla Tokens* (Android): sign in there and paste the refresh token. You can also sign in in a browser; that needs your browser's developer tools ([steps](setup.md#browser-sign-in)).

   <img src="images/setup-05-tesla-sign-in.png" alt="Tesla sign-in" width="560">

3. **Confirm at the Powerwall.** Once the wizard says it's waiting, within about 10 minutes:
   - **Powerwall 3:** switch the **On/Off switch** on its left side **OFF, wait about 15 seconds, then switch it back ON**. A quick flick is ignored.
   - **Other models:** switching the Powerwall's AC breaker off for about 15 seconds works on some units.

   The wizard checks every 10 seconds and moves on by itself when the Powerwall confirms the key.

   <img src="images/setup-06-confirm-key.png" alt="Waiting for the switch toggle" width="560">

4. **Keep the Tesla sign-in?** *Keep it as a cloud backup* is the usual choice. *Remove it: local only* keeps no Tesla sign-in at all ([what that means](configuration.md#local-only)).

   <img src="images/setup-06a-keep-sign-in.png" alt="Keep the Tesla sign-in?" width="560">

That's it. You now have a **Powerwall TEDAPI** device with its sensors and controls.

<img src="images/setup-07-done.png" alt="Setup complete" width="560">

## 4. Next steps

- **[Add the Energy dashboard sensors](energy-dashboard.md).** This is the first thing most people want.
- **[Add a dashboard card](dashboards.md)** for power flows, battery level and settings.
- **Check Setup health.** The **Setup health** sensor on the device page should say *OK*. If it says *Needs attention*, its attributes name the problem.
- **Optional: set up a [cloud backup](cloud-backup.md)**, so you can still change settings if Home Assistant can't reach the gateway. If you kept the Tesla sign-in above, it's already set up.
- **Coming from another Powerwall integration?** See [Migrating](migration.md) to keep your Energy dashboard history.
- **Want to charge or discharge on command?** Use the action `tesla_tedapi.dispatch_battery_power` (or `charge_to` / `discharge_to`). See [Battery dispatch: start here](actions.md#battery-dispatch-start-here), and read [Safety](safety.md) first.
- **Want automations?** Start with the [blueprints](automations.md#blueprints). Read [Safety](safety.md) before anything that dispatches the battery.

## If something goes wrong

| Message | What to do |
|---|---|
| *The gateway refused this password* | Use the whole password from the QR sticker, in upper case. With a Powerwall 3, the sticker inside the Powerwall 3, also when it has a Backup Gateway 2. More cases in [Which password?](setup.md#which-password) |
| *The gateway no longer takes its default password* | Some gateways need a customer password of your own since firmware 24.36: set one in the Tesla One app, or ask your installer to, and enter it under **Customer password**. If you can't, tick **Signed connection without the customer login** ([what that means](setup.md#which-password)). See [Troubleshooting](troubleshooting.md#setup). |
| *The gateway is refusing logins after too many attempts* | Wait about 15 minutes, then try again. |
| *Could not reach the Powerwall* | Check the address; make sure Home Assistant and the Powerwall are on the same network. |
| The wizard keeps waiting at the switch step | Leave the switch **off for a full 15 seconds**. If the window closes, the wizard registers the key once more by itself; after that it asks you to try again. |
| *The Tesla Owner API refused the token (HTTP 403)* | Sign in again. If it keeps coming back, see [Troubleshooting](troubleshooting.md#tesla-sign-in). |

More in [Troubleshooting](troubleshooting.md).
