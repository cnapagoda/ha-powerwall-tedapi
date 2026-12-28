# Events

The integration fires these events on Home Assistant's event bus. Use them as automation triggers (**Trigger → Event**). Each one carries `config_entry_id`, so with several Powerwalls you can tell them apart. The five bus events also appear in the **Logbook** with a description; the alert event entity appears there as any entity does.

| Event | When |
|---|---|
| [`tesla_tedapi_grid_outage`](#tesla_tedapi_grid_outage) | A grid outage starts or ends. |
| [`tesla_tedapi_dispatch_ended`](#tesla_tedapi_dispatch_ended) | A battery dispatch ends. |
| [`tesla_tedapi_off_grid_ended`](#tesla_tedapi_off_grid_ended) | An off-grid run ends. |
| [`tesla_tedapi_firmware_updated`](#tesla_tedapi_firmware_updated) | The gateway reports a new firmware version. |
| [`tesla_tedapi_calibration`](#tesla_tedapi_calibration) | A battery calibration starts or ends. |
| [Alert event entity](#alert-event-entity) | The Powerwall raises or clears an alert. |

They all come from the gateway's own readings: a [cloud-only](setup.md#d-cloud-only-no-local-connection) entry fires none of them and has no alert event entity, unless it reads the gateway through Tesla's cloud (then it has the alert, outage, firmware and calibration events, and the dispatch and off-grid events with its cloud command options on).

To see events as they happen: **Developer tools → Events → Listen to events**, and enter the event type.

---

## `tesla_tedapi_grid_outage`

| Field | |
|---|---|
| `config_entry_id` | The Powerwall. |
| `phase` | `started` or `ended`. |
| `start` | When the outage started (ISO 8601). |
| `duration_seconds` | How long it lasted (`ended`; `null` when `started`). |

Only real outages count: an off-grid run (started here, in the Tesla app or by another integration), or a gateway that can't be reached, doesn't fire it. If the gateway says only a reading later that it is an off-grid run, `started` has fired: `ended` then follows when the grid is back, and the outage sensors don't count it. Home Assistant and your network need power during the outage to see it.

```yaml
triggers:
  - trigger: event
    event_type: tesla_tedapi_grid_outage
    event_data:
      phase: started
actions:
  - action: notify.notify
    data:
      message: >-
        Grid down. Battery at
        {{ states('sensor.powerwall_tedapi_battery_level') }} %.
```

The **[Grid outage alert](automations.md#blueprints)** blueprint does this for you.

---

## `tesla_tedapi_dispatch_ended`

| Field | |
|---|---|
| `config_entry_id` | The Powerwall. |
| `reason` | Why it ended (below). |
| `power_watts` | The dispatch power (for a freeze, the last power sent). |
| `battery_level` | **Battery level** when it ended. |
| `freeze` | `charge_only` or `discharge_only` for a [freeze](actions.md#tesla_tedapifreeze_battery) (also `discharge_to` with `follow_load`), otherwise empty. |

| `reason` | |
|---|---|
| `completed` | The duration ran out. |
| `target_reached` | `charge_to` / `discharge_to` reached the target level. |
| `min_soc` | A discharge reached `min_soc` (or the backup reserve). |
| `settings_changed` | A dispatch running through the backup reserve (the firmware refuses battery commands; option) ended because the reserve was changed elsewhere. It isn't put back. |
| `max_soc` | A charge reached `max_soc`. |
| `stopped` | `resume_battery_operation` was called, **Stop battery dispatch** was pressed, or the MQTT `resume` command came. (A new dispatch that replaces a running one doesn't fire this event.) |
| `connection_lost` | Three renewals in a row failed. The Powerwall returns to normal by itself within 2 minutes (5 when commands go through Tesla's cloud). |
| `battery_level_unknown` | The gateway stopped giving a battery level, so the limits couldn't be checked. A charge or discharge isn't renewed once the level is 2 minutes old by default (**Battery level may be this old**, 1–5 minutes; or 2½ polling intervals, if longer), and ends when its last command has run out, up to 2 minutes later (5 through Tesla's cloud). A 0 W hold doesn't end this way. |
| `unloaded` | The integration was unloaded or reloaded ([which changes reload it](configuration.md#settings)), or Home Assistant stopped or restarted. |

---

## `tesla_tedapi_off_grid_ended`

| Field | |
|---|---|
| `config_entry_id` | The Powerwall. |
| `reason` | `completed` (the duration ran out), `min_soc` (the battery fell to the reconnect level), `requested` (`reconnect_grid` was called, or **Reconnect to the grid** was pressed), or `reconnected_elsewhere` (for example in the Tesla app). |
| `battery_level` | **Battery level** when it ended. |
| `curtailment` | Whether the run was started with `curtailment`. |

---

## `tesla_tedapi_firmware_updated`

| Field | |
|---|---|
| `config_entry_id` | The Powerwall. |
| `previous_version` | For example `26.30.0`. |
| `version` | For example `26.34.1`. |
| `build` | The build hash. |

On a signed connection, the first reading on the new firmware also checks that signed access still works. If it stopped working, a repair says so (and clears when it works again).

```yaml
triggers:
  - trigger: event
    event_type: tesla_tedapi_firmware_updated
actions:
  - action: persistent_notification.create
    data:
      title: Powerwall firmware updated
      message: >-
        {{ trigger.event.data.previous_version }} → {{ trigger.event.data.version }}
```

---

## `tesla_tedapi_calibration`

Fired when **[Battery calibrating](alerts.md#battery-calibration)** turns on or off, so it knows what that sensor knows: a calibration that looks like normal use isn't seen.

| Field | |
|---|---|
| `config_entry_id` | The Powerwall. |
| `phase` | `started` or `ended`. |
| `start` | When the calibration started (ISO 8601). |
| `end` | How it ended (`ended`; `null` when `started`): `recalibrated` or `software_error` (the Powerwall's own end alerts), `cleared` (the calibration alert went), `postponed` (from Home Assistant) or `no_sign` (nothing seen of it for 6 hours, for example after it was postponed in the Tesla app). |
| `duration_seconds` | How long it ran (`ended`; `null` when `started`). |

After `postponed` and `no_sign`, **Battery calibration waiting** is on again. The Logbook says *postponed* for the first, and *ended* for the others.

```yaml
triggers:
  - trigger: event
    event_type: tesla_tedapi_calibration
actions:
  - action: notify.notify
    data:
      message: >-
        Powerwall calibration {{ trigger.event.data.phase }}
        {{ trigger.event.data.end or '' }}
```

---

## Alert event entity

Powerwall alerts are an **event entity**, `event.powerwall_tedapi_alert`, rather than a bus event. Its event types are `raised` and `cleared`, with `alert` (the code), `severity`, `description` and `sources`. Status alerts are left out unless you turn on **Alert events for status alerts too**.

```yaml
triggers:
  - trigger: state
    entity_id: event.powerwall_tedapi_alert
conditions:
  - condition: template
    value_template: >-
      {{ trigger.to_state.attributes.event_type == 'raised'
         and trigger.to_state.attributes.severity in ['warning', 'fault'] }}
actions:
  - action: notify.notify
    data:
      title: Powerwall alert
      message: "{{ trigger.to_state.attributes.description }}"
```

See [Alerts](alerts.md).
