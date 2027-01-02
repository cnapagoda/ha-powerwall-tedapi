"""Alert tracking, problem sensor, events and repairs."""
from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import patch

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.tesla_tedapi.alerts import (
    PROBLEM_AFTER,
    SEVERITY_FAULT,
    SEVERITY_NOTICE,
    SEVERITY_STATUS,
    SEVERITY_WARNING,
    AlertTracker,
    CalibrationTracker,
    describe,
    forced_discharge,
    level,
    problem_after,
    strong_export,
    summary,
)
from custom_components.tesla_tedapi.const import DOMAIN

from .conftest import DIN

V1R = {"connection_mode": "v1r", "host": "192.168.1.50", "rsa_key_path": "/tmp/key.pem", "gw_pwd": "ABCDE12345",
       "scan_interval": 30}


def test_describe() -> None:
    assert describe("SystemConnectedToGrid")[0] == SEVERITY_STATUS
    assert describe("BatteryFault")[0] == SEVERITY_FAULT
    assert describe("SomethingNew") == (SEVERITY_NOTICE, "SomethingNew")


def test_level_and_summary() -> None:
    assert level(["SystemConnectedToGrid", "BackfeedLimited"]) == "ok"
    assert level(["SystemConnectedToGrid", "EnergyAccumulatorIrrational"]) == "notice"
    assert level(["IslandChecksFailed", "BatteryFault"]) == "fault"
    assert summary([]) == "None"
    assert summary(["SystemConnectedToGrid", "PWS_a009_Rsd"]) == "Rapid shutdown active · Connected to the grid"
    long_text = summary([f"Unknown{i:03d}LongAlertName" for i in range(20)])
    assert len(long_text) <= 255 and long_text.endswith("…")


def test_tracker() -> None:
    t = AlertTracker()
    now = dt_util.utcnow()
    assert t.update(["SystemConnectedToGrid"], {}, now) == []  # baseline only
    changes = t.update(["SystemConnectedToGrid", "BatteryFault"], {"Powerwall 3": ["BatteryFault"]}, now)
    assert [(c.kind, c.name, c.sources) for c in changes] == [("raised", "BatteryFault", ["gateway", "Powerwall 3"])]
    assert t.details()[0]["alert"] == "BatteryFault"  # most severe first
    assert t.problems(now + timedelta(minutes=5)) == []
    assert t.problems(now + timedelta(minutes=10)) == ["BatteryFault"]
    changes = t.update(["SystemConnectedToGrid"], {}, now + timedelta(minutes=11))
    assert [(c.kind, c.name) for c in changes] == [("cleared", "BatteryFault")]
    assert t.problems(now + timedelta(minutes=11)) == []


def test_backup_check_failed_needs_30_minutes() -> None:
    """"Backup check failed" is routinely brief: it only becomes a Problem
    after 30 minutes, even with a shorter problem time configured."""
    t = AlertTracker()
    now = dt_util.utcnow()
    t.update(["SystemConnectedToGrid"], {}, now)
    t.update(["SystemConnectedToGrid", "IslandChecksFailed", "BatteryFault"], {}, now)
    assert t.problems(now + timedelta(minutes=10)) == ["BatteryFault"]
    assert t.problems(now + timedelta(minutes=29)) == ["BatteryFault"]
    assert t.problems(now + timedelta(minutes=30)) == ["BatteryFault", "IslandChecksFailed"]
    assert t.problems(now + timedelta(minutes=45), timedelta(minutes=60)) == []  # a longer option wins
    assert level(["IslandChecksFailed"]) == "warning"  # still shown as a warning meanwhile


async def test_brief_backup_check_failed_raises_no_repair(hass: HomeAssistant, fake_powerwall) -> None:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DIN, data=V1R, title="Powerwall")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data.coordinator
    fake_powerwall.alert_list = ["SystemConnectedToGrid", "IslandChecksFailed"]
    await coordinator.async_refresh()
    raised = coordinator.alerts.since["IslandChecksFailed"]
    issue_id = f"alert_{entry.entry_id}_IslandChecksFailed"
    registry = ir.async_get(hass)
    with patch("custom_components.tesla_tedapi.coordinator.dt_util.utcnow",
               return_value=raised + timedelta(minutes=12)):
        await coordinator.async_refresh()
    assert registry.async_get_issue(DOMAIN, issue_id) is None  # past the 10 min option, under 30
    with patch("custom_components.tesla_tedapi.coordinator.dt_util.utcnow",
               return_value=raised + timedelta(minutes=31)):
        await coordinator.async_refresh()
    issue = registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None and issue.translation_placeholders["minutes"] == "30"


def _eid(hass: HomeAssistant, platform: str, key: str) -> str:
    return er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{DIN}_{key}")


async def test_alert_entities_and_repairs(hass: HomeAssistant, fake_powerwall, freezer) -> None:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DIN, data=V1R)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data.coordinator
    problem = _eid(hass, "binary_sensor", "alert_problem")
    event = _eid(hass, "event", "alert_event")
    assert hass.states.get(problem).state == "off"
    assert hass.states.get(_eid(hass, "sensor", "alert_level")).state == "ok"
    assert hass.states.get(_eid(hass, "sensor", "active_alerts")).state == "Connected to the grid"

    # A fault appears: an event, but not yet a problem
    fake_powerwall.alert_list = ["SystemConnectedToGrid", "BatteryFault"]
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    ev = hass.states.get(event)
    assert ev.attributes["event_type"] == "raised"
    assert ev.attributes["alert"] == "BatteryFault"
    assert ev.attributes["severity"] == SEVERITY_FAULT
    assert hass.states.get(problem).state == "off"
    assert hass.states.get(_eid(hass, "sensor", "alert_level")).state == "fault"
    assert hass.states.get(_eid(hass, "sensor", "active_alerts")).state == "Battery fault · Connected to the grid"
    details = hass.states.get(_eid(hass, "sensor", "alerts")).attributes["details"]
    assert details[0]["description"] == "Battery fault"

    # Still there after 10 minutes: problem + repair issue
    freezer.tick(timedelta(minutes=11))
    async_fire_time_changed(hass)
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(problem).state == "on"
    issue_id = f"alert_{entry.entry_id}_BatteryFault"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue is not None and issue.severity == ir.IssueSeverity.ERROR
    # 2.8.1 (#29): no repair is named after the gateway DIN (it holds the
    # serial number, and repair names appear unredacted in diagnostics).
    assert not [i for (domain, i) in ir.async_get(hass).issues if domain == DOMAIN and DIN in i]

    # Cleared: problem off, repair gone, "cleared" event
    fake_powerwall.alert_list = ["SystemConnectedToGrid"]
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(problem).state == "off"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    assert hass.states.get(event).attributes["event_type"] == "cleared"


async def test_alert_event_records_every_change_of_one_reading(hass: HomeAssistant, fake_powerwall) -> None:
    """#55: a reading that raises or clears several alerts writes one state
    per change, so the entity's history and automations see them all."""
    from homeassistant.const import EVENT_STATE_CHANGED

    entry = MockConfigEntry(domain=DOMAIN, unique_id=DIN, data=V1R)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    event = _eid(hass, "event", "alert_event")
    seen: list[tuple[str, str]] = []

    @callback
    def _record(ev) -> None:
        new = ev.data.get("new_state")
        if ev.data["entity_id"] == event and new is not None and new.attributes.get("event_type"):
            seen.append((new.attributes["event_type"], new.attributes["alert"]))

    hass.bus.async_listen(EVENT_STATE_CHANGED, _record)
    fake_powerwall.alert_list = ["SystemConnectedToGrid", "BatteryFault", "PVInverterComms"]
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert sorted(seen) == [("raised", "BatteryFault"), ("raised", "PVInverterComms")]

    seen.clear()
    fake_powerwall.alert_list = ["SystemConnectedToGrid", "BMS_a023_SW_Assertion"]
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert sorted(seen) == [("cleared", "BatteryFault"), ("cleared", "PVInverterComms"),
                            ("raised", "BMS_a023_SW_Assertion")]


def test_calibration_comms_and_power_limit_alerts() -> None:
    assert describe("BatteryCalibration")[0] == SEVERITY_STATUS
    assert describe("RealPowerConfigLimited")[0] == SEVERITY_STATUS
    assert describe("BatteryComms")[0] == "warning"
    # Calibrating or a configured power limit is normal operation.
    assert level(["SystemConnectedToGrid", "BatteryCalibration", "RealPowerConfigLimited"]) == "ok"
    assert level(["BatteryComms"]) == "warning"
    assert summary(["BatteryCalibration"]) == "Battery calibrating"


def test_calibration_requested_is_a_status() -> None:
    severity, text = describe("CalibrationRequested")
    assert severity == SEVERITY_STATUS
    assert "asked for a battery calibration" in text
    # Listed while a calibration runs or waits: it must not raise the level.
    assert level(["SystemConnectedToGrid", "CalibrationRequested"]) == "ok"
    assert summary(["CalibrationRequested"]) == "Calibration requested"


def test_ramp_rate_limited_is_a_status_and_implausible_solar_a_notice() -> None:
    """2.9.0 (#40): RampRateLimited comes and goes while the battery charges,
    so it must not change the alert level; PWS_a007 is a known notice."""
    assert describe("RampRateLimited")[0] == SEVERITY_STATUS
    assert level(["SystemConnectedToGrid", "RampRateLimited"]) == "ok"
    assert summary(["RampRateLimited"]) == "Power ramp limited"
    severity, text = describe("PWS_a007_MciPvIrrationalABC")
    assert severity == SEVERITY_NOTICE and text != "PWS_a007_MciPvIrrationalABC"
    assert level(["SystemConnectedToGrid", "PWS_a007_MciPvIrrationalABC"]) == "notice"
    assert summary(["PWS_a007_MciPvIrrationalABC"]) == "Solar readings implausible"


def test_charge_only_from_solar_override_means_grid_charging_is_allowed() -> None:
    """2.10.0: the alert is listed while grid charging is on (three weeks on a
    Powerwall 3); the text said grid charging was not allowed."""
    severity, text = describe("ChargeOnlyFromSolarOverride")
    assert severity == SEVERITY_STATUS
    assert text.startswith("Charging from the grid is allowed") and "not allowed" not in text
    assert summary(["ChargeOnlyFromSolarOverride"]) == "Grid charging allowed"
    # Still a status: it must not raise the level.
    assert level(["SystemConnectedToGrid", "ChargeOnlyFromSolarOverride"]) == "ok"
    # The other solar-only code keeps its own meaning.
    assert summary(["SolarChargeOnlyLimited"]) == "Charge limited to solar"


def test_powerwall_3_solar_and_arc_fault_codes_are_described() -> None:
    """2.10.0 (#49): 12 codes seen on a Powerwall 3 on firmware 26.42.1 and
    26.42.2. Notices, except the arc-fault detector's fault."""
    for code in ("PWS_a003_MciSelfTestCD", "PWS_a004_MciSelfTestEF"):  # 2.13.3 (#70)
        assert describe(code)[0] == SEVERITY_NOTICE and "self-test" in describe(code)[1]
        assert summary([code]).startswith("Solar input self-test")
    notices = ["PWS_a008_MciPvIrrationalDEF", "PWS_a039_PvUnavailable", "PCH_a032_invLostCurrentControl",
               "PWS_a088_AfciSvmBaselineArc", "PWS_a083_AfciSvmTriggered", "PWS_a067_AfciEarlyWarning",
               "PWS_a068_AfciLateWarning", "PWS_a011_AfciFaultData1", "PWS_a022_AfciFaultData2",
               "PWS_a023_AfciFaultData3", "PWS_a026_AfciFaultData6"]
    for code in notices:
        severity, text = describe(code)
        assert severity == SEVERITY_NOTICE and text != code, code
        assert summary([code]) not in (code, text), code  # a short label of its own
    assert level(["SystemConnectedToGrid", *notices]) == "notice"
    # Inputs D–F read like A–C, and the two can be told apart when both are listed.
    assert describe("PWS_a008_MciPvIrrationalDEF")[1].startswith(
        describe("PWS_a007_MciPvIrrationalABC")[1].split(" (A–C)")[0])
    assert summary(["PWS_a007_MciPvIrrationalABC", "PWS_a008_MciPvIrrationalDEF"]) == \
        "Solar readings implausible · Solar readings implausible (D–F)"
    # The detector's data codes share one description and keep their numbers.
    assert len({describe(code)[1] for code in notices[-4:]}) == 1
    assert summary(notices[-4:]) == "Arc-fault data 1 · Arc-fault data 2 · Arc-fault data 3 · Arc-fault data 6"
    # A fault by its name: a warning, a problem once it has lasted.
    assert describe("PWS_a010_AfciFault") == (SEVERITY_WARNING, "The Powerwall's arc-fault detector reported a fault")
    assert level(["SystemConnectedToGrid", *notices, "PWS_a010_AfciFault"]) == "warning"
    assert problem_after("PWS_a010_AfciFault", PROBLEM_AFTER) == PROBLEM_AFTER


def test_grid_codes_commissioning_and_solar_meter_alerts() -> None:
    assert describe("GridCodesWrite")[0] == SEVERITY_STATUS
    assert describe("PodCommissionTime")[0] == SEVERITY_STATUS
    assert describe("SolarMeterComms")[0] == "warning"
    assert level(["SystemConnectedToGrid", "GridCodesWrite", "PodCommissionTime"]) == "ok"
    assert level(["SolarMeterComms"]) == "warning"
    assert summary(["SolarMeterComms"]) == "Solar meter comms lost"


def test_battery_software_optimiser_and_ev_charger_alerts() -> None:
    assert describe("BMS_a023_SW_Assertion") == (
        SEVERITY_NOTICE, "Battery management software reported an internal error")
    assert describe("OpticasterRetry")[0] == SEVERITY_NOTICE
    assert describe("EVSEMIA")[0] == SEVERITY_NOTICE
    assert describe("UserEVSEMIA")[0] == SEVERITY_NOTICE
    assert describe("EVSENotChargingWhenAllowed") == (
        SEVERITY_NOTICE, "An EV charger (Wall Connector) is not charging although it is allowed to")
    assert level(["SystemConnectedToGrid", "OpticasterRetry", "EVSEMIA"]) == "notice"
    assert level(["EVSEMIA", "UserEVSEMIA", "EVSENotChargingWhenAllowed"]) == "notice"
    assert summary(["UserEVSEMIA", "EVSENotChargingWhenAllowed"]) == (
        "EV charger not charging · EV charger not responding (user alert)")
    assert level(["EVSEMIA", "BMS_a023_SW_Assertion"]) == "notice"
    assert summary(["EVSEMIA", "OpticasterRetry", "BMS_a023_SW_Assertion"]) == (
        "Battery software error · EV charger not responding · Optimiser retrying")
    # 2.8.1 (#29): a battery software error that lasts for days (seen on a
    # healthy Powerwall 3 after a firmware update) is not a Problem, nor are the
    # other notices.
    t = AlertTracker()
    now = dt_util.utcnow()
    t.update([], {}, now)
    t.update(["BMS_a023_SW_Assertion", "OpticasterRetry", "EVSEMIA", "UserEVSEMIA",
              "EVSENotChargingWhenAllowed"], {}, now)
    assert t.problems(now + timedelta(minutes=9)) == []
    assert t.problems(now + timedelta(days=7)) == []


def test_capped_battery_is_a_problem_and_its_slow_discharge_a_notice() -> None:
    # A Powerwall 2 owner's report (December 2026): both were raised together;
    # the discharge ended after 16 hours, the cap stayed.
    severity, text = describe("FullPackEnergyCapped")
    assert severity == SEVERITY_WARNING and "capacity is capped" in text
    severity, text = describe("SafeDischargeActive")
    assert severity == SEVERITY_NOTICE and "discharging slowly" in text
    assert summary(["SafeDischargeActive", "FullPackEnergyCapped"]) == (
        "Battery capacity capped · Slow discharge running")
    # Already listed at the first reading: it was capped before the setup.
    t = AlertTracker()
    now = dt_util.utcnow()
    t.update(["FullPackEnergyCapped", "SafeDischargeActive"], {}, now)
    assert t.problems(now + timedelta(minutes=9)) == []
    assert t.problems(now + timedelta(minutes=10)) == ["FullPackEnergyCapped"]
    t.update(["FullPackEnergyCapped"], {}, now + timedelta(hours=16))
    assert t.problems(now + timedelta(days=7)) == ["FullPackEnergyCapped"]


async def test_battery_calibrating_sensor(hass: HomeAssistant, fake_powerwall, freezer) -> None:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DIN, data=V1R, title="Powerwall")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    calibrating = _eid(hass, "binary_sensor", "battery_calibrating")
    state = hass.states.get(calibrating)
    assert state.state == "off" and state.attributes["device_class"] == "running"

    waiting = _eid(hass, "binary_sensor", "calibration_waiting")
    assert waiting == "binary_sensor.powerwall_tedapi_battery_calibration_waiting"
    assert hass.states.get(waiting).state == "off"

    async def reading(*alerts: str, strong: bool = False) -> None:
        freezer.tick(timedelta(seconds=30))
        fake_powerwall.alert_list = ["SystemConnectedToGrid", *alerts]
        with patch("custom_components.tesla_tedapi.coordinator.strong_export", return_value=strong):
            await entry.runtime_data.coordinator.async_refresh()
        await hass.async_block_till_done()

    # A request alone: it waits.
    await reading("CalibrationRequested")
    assert hass.states.get(calibrating).state == "off"
    assert hass.states.get(waiting).state == "on"
    assert hass.states.get(waiting).attributes["since"]
    # A Powerwall 3 lists only CalibrationRequested while it calibrates.
    await reading("CalibrationRequested", strong=True)
    assert hass.states.get(calibrating).state == "on"
    assert hass.states.get(waiting).state == "off"
    assert hass.states.get(_eid(hass, "sensor", "alert_level")).state == "ok"
    # Still listed after the calibration ended, with an end alert: off.
    await reading("CalibrationRequested", "BMS_a045_SW_SOC_Change")
    assert hass.states.get(calibrating).state == "off"
    attrs = hass.states.get(calibrating).attributes
    assert attrs["last_end"] == "recalibrated" and attrs["last_ended"] and attrs["started"] is None
    assert hass.states.get(waiting).state == "off"  # that request is done
    # The end alert clears before the request: still off, still the same end.
    await reading("CalibrationRequested")
    assert hass.states.get(calibrating).state == "off"
    assert hass.states.get(calibrating).attributes == attrs
    await reading()
    await reading()
    assert hass.states.get(calibrating).attributes == attrs
    saved = entry.runtime_data.coordinator._state_to_save()["calibration"]
    assert saved["last_end"] == "recalibrated"
    # Other firmware reports BatteryCalibration: on until two readings miss it.
    await reading("BatteryCalibration")
    assert hass.states.get(calibrating).state == "on"
    await reading()
    assert hass.states.get(calibrating).state == "on"
    await reading()
    assert hass.states.get(calibrating).state == "off"
    assert hass.states.get(calibrating).attributes["last_end"] == "cleared"


def test_calibration_alert_kept_through_one_reading_without_it() -> None:
    """11-27: one reading mid-calibration listed neither CalibrationRequested
    nor FWUpdateSucceeded. A calibration alert is cleared only when the next
    reading misses it too; other alerts clear at once."""
    t = AlertTracker()
    now = _t("2026-11-27T07:00:00+00:00")
    t.update(["SystemConnectedToGrid", "FWUpdateSucceeded"], {}, now)
    t.update(["SystemConnectedToGrid", "FWUpdateSucceeded", "CalibrationRequested"], {}, now + timedelta(minutes=1))
    changes = t.update(["SystemConnectedToGrid"], {}, now + timedelta(minutes=2))
    assert [(c.kind, c.name) for c in changes] == [("cleared", "FWUpdateSucceeded")]
    assert t.since["CalibrationRequested"] == now + timedelta(minutes=1)
    # Back in the next reading: no change, same start time.
    assert t.update(["SystemConnectedToGrid", "CalibrationRequested"], {}, now + timedelta(minutes=3)) == []
    assert t.since["CalibrationRequested"] == now + timedelta(minutes=1)
    # Missing from two readings in a row: cleared at the second. A refresh
    # seconds after the first can be the same reading from pypowerwall's
    # cache, and doesn't count.
    assert t.update(["SystemConnectedToGrid"], {}, now + timedelta(minutes=4)) == []
    assert t.update(["SystemConnectedToGrid"], {}, now + timedelta(minutes=4, seconds=2)) == []
    changes = t.update(["SystemConnectedToGrid"], {}, now + timedelta(minutes=5))
    assert [(c.kind, c.name) for c in changes] == [("cleared", "CalibrationRequested")]
    # An end alert in the reading that misses the request still ends it at once.
    t.update(["CalibrationRequested"], {}, now + timedelta(minutes=6))
    t.update([], {"Powerwall 3": ["BMS_a045_SW_SOC_Change"]}, now + timedelta(minutes=7))
    assert "CalibrationRequested" in t.since


def _row(alert: str, since: str) -> dict:
    return {"alert": alert, "since": since}


def _t(text: str):
    return datetime.fromisoformat(text)


def test_calibration_tracker_says_how_it_ended() -> None:
    t = CalibrationTracker()
    req = _row("CalibrationRequested", "2026-11-27T07:12:44+00:00")
    old_error = _row("BMS_a023_SW_Assertion", "2026-11-20T00:00:00+00:00")
    t.update([old_error], _t("2026-11-27T07:00:00+00:00"))
    assert t.attributes() == {"started": None, "last_ended": None, "last_end": None}
    t.update([old_error, req], _t("2026-11-27T07:12:44+00:00"), strong=True)
    assert t.attributes()["started"] == "2026-11-27T07:12:44+00:00"
    # Ours: the request cleared in the reading the batteries raised BMS_a023.
    t.update([_row("BMS_a023_SW_Assertion", "2026-11-27T14:05:00+00:00")], _t("2026-11-27T14:05:00+00:00"))
    assert t.attributes() == {"started": None, "last_ended": "2026-11-27T14:05:00+00:00",
                              "last_end": "software_error"}
    # An end alert left over from before the calibration: just "cleared".
    t.update([old_error, _row("CalibrationRequested", "2026-11-28T01:00:00+00:00")],
             _t("2026-11-28T01:00:00+00:00"), strong=True)
    t.update([old_error], _t("2026-11-28T02:00:00+00:00"))
    assert t.last_end == "cleared"
    # Saved and restored; rubbish is dropped.
    again = CalibrationTracker()
    again.restore(t.as_dict())
    assert again.attributes() == t.attributes()
    again.restore({"started": "not a time", "last_ended": "2026-11-28T02:00:00", "last_end": "exploded"})
    assert again.attributes() == {"started": None, "last_ended": None, "last_end": None}
    # A request whose time can't be read starts now.
    t.update([{"alert": "CalibrationRequested", "since": None}], _t("2026-11-29T00:00:00+00:00"), strong=True)
    assert t.attributes()["started"] == "2026-11-29T00:00:00+00:00"


def test_calibration_does_not_start_again_when_its_end_alert_clears() -> None:
    """The request can stay listed after the calibration ended. When the end
    alert (BMS_a045, short-lived) clears first, that request doesn't start
    another calibration; BatteryCalibration or a new request does."""
    t = CalibrationTracker()
    req = _row("CalibrationRequested", "2026-12-01T02:00:00+00:00")
    t.update([req], _t("2026-12-01T02:00:00+00:00"), strong=True)
    t.update([req, _row("BMS_a045_SW_SOC_Change", "2026-12-01T08:00:00+00:00")], _t("2026-12-01T08:00:00+00:00"))
    ended = {"started": None, "last_ended": "2026-12-01T08:00:00+00:00", "last_end": "recalibrated"}
    assert t.attributes() == ended
    t.update([req], _t("2026-12-01T08:05:00+00:00"))
    assert t.attributes() == ended and t.waiting_since is None
    # Kept across a restart.
    again = CalibrationTracker()
    again.restore(t.as_dict())
    again.update([req], _t("2026-12-01T08:10:00+00:00"))
    assert again.attributes() == ended and again.waiting_since is None
    again.update([_row("CalibrationRequested", "2026-12-05T02:00:00+00:00")], _t("2026-12-05T02:00:00+00:00"),
                 strong=True)
    assert again.attributes()["started"] == "2026-12-05T02:00:00+00:00"


async def test_calibration_hold_lasts_until_the_next_full_read(hass: HomeAssistant, fake_powerwall, freezer) -> None:
    """With fast polling, a fast poll carries the last full read's alerts: a
    calibration alert missing from one full read is kept until the next full
    read, not cleared at the next fast poll. Nor by a refresh asked for
    seconds later (a setting change, a dispatch call): pypowerwall may answer
    that from its cache."""
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DIN, data=V1R, options={"power_interval": 5}, title="Powerwall")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data.coordinator
    calibrating_id = _eid(hass, "binary_sensor", "battery_calibrating")

    async def poll(full: bool) -> None:
        if full:
            freezer.tick(timedelta(seconds=30))
            coordinator._full_at -= 60  # noqa: SLF001 (the polling interval has passed)
        await coordinator._async_refresh(log_failures=True, scheduled=True)  # noqa: SLF001
        await hass.async_block_till_done()
        assert coordinator.data["full_read"] is full

    fake_powerwall.alert_list = ["SystemConnectedToGrid", "CalibrationRequested"]
    with patch("custom_components.tesla_tedapi.coordinator.strong_export", return_value=True):
        await poll(True)
    since = coordinator.alerts.since["CalibrationRequested"]
    fake_powerwall.alert_list = ["SystemConnectedToGrid"]
    await poll(True)
    await poll(False)
    freezer.tick(timedelta(seconds=2))
    await coordinator.async_refresh()  # asked for: a full read
    await hass.async_block_till_done()
    assert coordinator.data["full_read"] is True
    await poll(False)
    assert coordinator.alerts.since.get("CalibrationRequested") == since
    assert hass.states.get(calibrating_id).state == "on"
    fake_powerwall.alert_list = ["SystemConnectedToGrid", "CalibrationRequested"]
    await poll(True)
    assert coordinator.alerts.since["CalibrationRequested"] == since
    assert coordinator.calibration.last_end is None
    # Missing from two full reads: cleared.
    fake_powerwall.alert_list = ["SystemConnectedToGrid"]
    await poll(True)
    await poll(False)
    await poll(True)
    assert "CalibrationRequested" not in coordinator.alerts.since
    assert hass.states.get(calibrating_id).state == "off"
    assert coordinator.calibration.last_end == "cleared"


# ---- 2.13.2 (#68, #70): a request waits; the calibration runs once the battery discharges ----

REQUESTED = "2026-12-16T02:04:28+00:00"
NOTHING = {"started": None, "last_ended": None, "last_end": None}


def _hours(hours: float) -> datetime:
    return _t(REQUESTED) + timedelta(hours=hours)


def test_request_alone_waits_however_long_it_is_listed() -> None:
    req = _row("CalibrationRequested", REQUESTED)
    for first in (True, False):
        t = CalibrationTracker()
        t.update([req], _hours(0), first=first)
        t.update([req], _hours(9 * 24))
        assert t.attributes() == NOTHING and t.waiting_since == _t(REQUESTED)
        # It went without a calibration: none ended.
        t.update([], _hours(9 * 24 + 1))
        assert t.attributes() == NOTHING and t.waiting_since is None


def test_discharge_against_the_settings_starts_a_waiting_calibration() -> None:
    t = CalibrationTracker()
    req = _row("CalibrationRequested", REQUESTED)
    t.update([req], _hours(0), first=True)
    t.update([req], _hours(200), forced=True)
    t.update([req], _hours(200.1), forced=True)
    assert t.started is None  # too short: a load switched off, a VPP event not read yet
    t.update([req], _hours(200.12))
    t.update([req], _hours(201), forced=True)
    t.update([req], _hours(201.1), forced=True)
    t.update([req], _hours(201.2), forced=True)
    assert t.started == _hours(201) and t.waiting_since is None
    # It may pause; kept across a restart.
    again = CalibrationTracker()
    again.restore(t.as_dict())
    again.update([req], _hours(207))
    assert again.started == _hours(201)
    again.update([req, _row("BMS_a045_SW_SOC_Change", _hours(207.1).isoformat())], _hours(207.1))
    assert again.started is None and again.last_end == "recalibrated" and again.waiting_since is None
    # No sign of it for 6 hours and no end alert (postponed in the Tesla app): it waits.
    t.update([req], _hours(207.3))
    assert t.attributes() == NOTHING and t.waiting_since == _t(REQUESTED)


def test_short_dips_do_not_start_the_ten_minutes_again() -> None:
    req = _row("CalibrationRequested", REQUESTED)

    def runs(pattern: list[bool]) -> bool:
        """A reading every 30 s for 20 minutes, the pattern repeated."""
        t = CalibrationTracker()
        for i in range(41):
            t.update([req], _hours(200) + timedelta(seconds=30 * i), forced=pattern[i % len(pattern)])
            if t.started is not None:
                assert t.started == _hours(200) and i == 20
                return True
        return False

    assert runs([True])
    assert runs([True] * 9 + [False] + [True] * 11)  # one dip after 4.5 minutes
    assert runs([True] * 7 + [False] + [True])
    # A load that switches on and off, exporting for a moment each time: no.
    assert not runs([True, False])
    assert not runs([True, False, False, False])
    assert not runs([True] * 8 + [False] * 6)


def test_new_request_with_a_strong_export_runs_at_once() -> None:
    req = _row("CalibrationRequested", REQUESTED)
    t = CalibrationTracker()
    t.update([req], _hours(0.1), strong=True)
    assert t.started == _t(REQUESTED)
    # Not with an older request, nor one there at the first reading: that can be a sale.
    t = CalibrationTracker()
    t.update([req], _hours(1), strong=True)
    assert t.started is None
    t = CalibrationTracker()
    t.update([req], _hours(0), first=True, strong=True)
    assert t.started is None


def test_calibration_postponed_from_here_waits_again() -> None:
    req = _row("CalibrationRequested", REQUESTED)
    t = CalibrationTracker()
    t.postponed(_hours(0))
    assert t.attributes() == NOTHING and t.waiting_since is None  # none ran
    t = CalibrationTracker()
    t.update([req], _hours(0), strong=True)
    t.postponed(_hours(0))
    # At once, without another reading.
    postponed = {"started": None, "last_ended": _hours(0).isoformat(), "last_end": "postponed"}
    assert t.attributes() == postponed and t.waiting_since == _t(REQUESTED)
    again = CalibrationTracker()
    again.restore(t.as_dict())
    assert again.attributes() == postponed
    # The battery may take a moment to stop.
    t.update([req], _hours(0.01), forced=True, strong=True)
    assert t.attributes() == postponed and t.waiting_since == _t(REQUESTED)
    # It didn't stop, or the postponed one starts.
    t.update([req], _hours(0.1), forced=True, strong=True)
    t.update([req], _hours(0.2), forced=True, strong=True)
    assert t.started == _hours(0.01)
    # A new request starts afresh.
    t.postponed(_hours(0.3))
    t.update([], _hours(1))
    t.update([_row("CalibrationRequested", _hours(30).isoformat())], _hours(30), strong=True)
    assert t.started == _hours(30)


def test_postponed_calibration_not_restarted_by_the_alert_still_listed() -> None:
    """The running alert can be listed a little longer after a postponement
    (held over one reading, or a reading that began before it)."""
    req = _row("CalibrationRequested", REQUESTED)
    run = _row("BatteryCalibration", _hours(0).isoformat())
    t = CalibrationTracker()
    t.update([req, run], _hours(0))
    assert t.started == _hours(0)
    t.postponed(_hours(0.1))
    t.update([req, run], _hours(0.11))
    assert t.started is None and t.last_end == "postponed" and t.waiting_since == _t(REQUESTED)
    t.update([req], _hours(0.12))
    assert t.started is None and t.waiting_since == _t(REQUESTED)
    # Listed again after it went, or with a later start: it runs.
    t.update([req, run], _hours(0.2))
    assert t.started == _hours(0)
    t.postponed(_hours(0.3))
    t.update([req, _row("BatteryCalibration", _hours(0.4).isoformat())], _hours(0.4))
    assert t.started == _hours(0.4)
    # Still discharging against the settings with the old alert listed: it wasn't postponed.
    t.postponed(_hours(0.5))
    for step in (0.51, 0.6, 0.7):
        t.update([req, _row("BatteryCalibration", _hours(0.4).isoformat())], _hours(step), forced=True)
    assert t.started is not None


def test_running_calibration_saved_by_an_older_version_is_worked_out_again() -> None:
    # Up to 2.13.1 a request alone counted as a running calibration.
    t = CalibrationTracker()
    t.restore({"started": REQUESTED, "last_ended": None, "last_end": None, "ended_request": None,
               "request": REQUESTED, "until": _hours(96).isoformat()})
    t.update([_row("CalibrationRequested", REQUESTED)], _hours(2))
    assert t.attributes() == NOTHING and t.waiting_since == _t(REQUESTED)


def test_end_alerts_say_nothing_about_a_waiting_calibration() -> None:
    """Both also come without a calibration: BMS_a045 six times in 20 days,
    BMS_a023 after a firmware update (#36)."""
    req = _row("CalibrationRequested", REQUESTED)
    error = _row("BMS_a023_SW_Assertion", _hours(60).isoformat())
    t = CalibrationTracker()
    t.update([req], _hours(0))
    for rows in ([req, _row("BMS_a045_SW_SOC_Change", _hours(50).isoformat())], [req, error], [req]):
        t.update(rows, _hours(61))
        assert t.attributes() == NOTHING and t.waiting_since == _t(REQUESTED)
    # One that runs with an older BMS_a023 still listed is seen, and ends with its own alert.
    t.update([req, error], _hours(200), forced=True)
    t.update([req, error], _hours(200.1), forced=True)
    t.update([req, error], _hours(200.2), forced=True)
    assert t.started == _hours(200) and t.waiting_since is None
    t.update([req, error, _row("BMS_a045_SW_SOC_Change", _hours(202).isoformat())], _hours(202))
    assert t.started is None and t.last_end == "recalibrated" and t.waiting_since is None


def test_end_alert_from_before_the_calibration_was_seen_is_not_its_end() -> None:
    """BMS_a045 also comes on its own: in the 10 minutes it takes to see the
    calibration, it turned the sensor off and on again."""
    req = _row("CalibrationRequested", REQUESTED)
    early = _row("BMS_a045_SW_SOC_Change", _hours(200.05).isoformat())
    t = CalibrationTracker()
    t.update([req], _hours(0))
    t.update([req], _hours(200), forced=True)
    for at in (200.05, 200.1, 200.2, 200.3):
        t.update([req, early], _hours(at), forced=True)
    assert t.started == _hours(200) and t.seen == _hours(200.2)
    # Nor after a restart.
    again = CalibrationTracker()
    again.restore(t.as_dict())
    again.update([req, early], _hours(200.4))
    assert again.started == _hours(200)
    # One that comes later is.
    again.update([req, early, _row("BMS_a023_SW_Assertion", _hours(203).isoformat())], _hours(203))
    assert again.started is None and again.last_end == "software_error"
    # Saved by 2.13.2, without the reading: from the start.
    old = CalibrationTracker()
    old.restore({key: value for key, value in t.as_dict().items() if key != "seen"})
    assert old.seen == _hours(200)


def test_readings_far_apart_do_not_show_ten_minutes_of_discharge() -> None:
    """The gateway was unreachable in between: two readings say nothing about
    the time between them."""
    req = _row("CalibrationRequested", REQUESTED)
    t = CalibrationTracker()
    t.update([req], _hours(0))
    t.update([req], _hours(200), forced=True)
    t.update([req], _hours(200.2), forced=True)
    assert t.attributes() == NOTHING and t.waiting_since == _t(REQUESTED)
    # From there it counts again, also with the slowest polling (5 minutes).
    t.update([req], _hours(200.28), forced=True)
    assert t.started is None
    t.update([req], _hours(200.37), forced=True)
    assert t.started == _hours(200.2)


def test_request_marked_as_done_does_not_wait() -> None:
    """Mark calibration as done: for a request whose calibration ran unseen."""
    req = _row("CalibrationRequested", REQUESTED)
    t = CalibrationTracker()
    assert not t.dismissed()  # nothing listed
    t.update([req], _hours(0))
    assert t.dismissed() and t.waiting_since is None
    t.update([req], _hours(1))
    assert t.attributes() == NOTHING and t.waiting_since is None
    # Kept across a restart.
    again = CalibrationTracker()
    again.restore(t.as_dict())
    again.update([req], _hours(2))
    assert again.waiting_since is None
    # A discharge against the settings still counts as running, and can't be marked.
    for at in (3, 3.1, 3.2):
        again.update([req], _hours(at), forced=True)
    assert again.started == _hours(3) and not again.dismissed()
    # A new request waits.
    t.update([], _hours(5))
    new = _hours(40).isoformat()
    t.update([_row("CalibrationRequested", new)], _hours(40))
    assert t.waiting_since == _t(new)


async def test_calibration_event(hass: HomeAssistant, fake_powerwall, freezer) -> None:
    """2.14.0: tesla_tedapi_calibration when Battery calibrating turns on and off."""
    from pytest_homeassistant_custom_component.common import async_capture_events

    from custom_components.tesla_tedapi.const import EVENT_CALIBRATION

    fake_powerwall.alert_list = ["SystemConnectedToGrid", "CalibrationRequested"]
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DIN, data=V1R, title="Powerwall")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    events = async_capture_events(hass, EVENT_CALIBRATION)
    coordinator = entry.runtime_data.coordinator

    async def read(minutes: float) -> None:
        freezer.tick(timedelta(minutes=minutes))
        await coordinator.async_refresh()
        await hass.async_block_till_done()

    await read(1)
    assert events == []  # it only waits
    with patch("custom_components.tesla_tedapi.coordinator.forced_discharge", return_value=True):
        for _ in range(4):
            await read(5)
    assert [event.data["phase"] for event in events] == ["started"]
    started = events[0].data
    assert started["config_entry_id"] == entry.entry_id and started["end"] is None
    assert started["start"] == coordinator.calibration.started.isoformat()
    # Postponed from here.
    await coordinator.async_delay_calibration(24)
    await hass.async_block_till_done()
    assert events[1].data["phase"] == "ended" and events[1].data["end"] == "postponed"
    assert events[1].data["start"] == started["start"] and events[1].data["duration_seconds"] >= 0
    # The sensors follow at once, not at the next full reading.
    calibrating = hass.states.get(_eid(hass, "binary_sensor", "battery_calibrating"))
    assert calibrating.state == "off" and calibrating.attributes["last_end"] == "postponed"
    assert hass.states.get(_eid(hass, "binary_sensor", "calibration_waiting")).state == "on"
    # It runs again, and ends with the Powerwall's own alert.
    with patch("custom_components.tesla_tedapi.coordinator.forced_discharge", return_value=True):
        for _ in range(4):
            await read(5)
    fake_powerwall.alert_list = ["SystemConnectedToGrid", "CalibrationRequested", "BMS_a045_SW_SOC_Change"]
    await read(5)
    assert [event.data["phase"] for event in events] == ["started", "ended", "started", "ended"]
    assert events[3].data["end"] == "recalibrated" and events[3].data["duration_seconds"] >= 600
    await read(5)
    assert len(events) == 4


def test_battery_calibration_alert_always_runs() -> None:
    t = CalibrationTracker()
    rows = [_row("CalibrationRequested", REQUESTED), _row("BatteryCalibration", REQUESTED)]
    t.update(rows, _hours(0), first=True)
    t.update(rows, _hours(200))
    assert t.started == _t(REQUESTED) and t.waiting_since is None


def test_strong_export() -> None:
    data = {"battery_power": 9300, "grid_power": -8800, "operation_mode": "autonomous", "grid_export": "battery_ok"}
    assert strong_export(data, False)
    assert not strong_export(data, True)
    assert not strong_export({**data, "vpp": {"event_active": True}}, False)
    assert not strong_export({**data, "battery_power": 1500}, False)
    assert not strong_export({**data, "grid_power": -300}, False)
    assert not strong_export({**data, "grid_power": None}, False)


def test_forced_export() -> None:
    data = {"battery_power": 9400, "grid_power": -8800, "operation_mode": "autonomous", "grid_export": "pv_only"}
    assert forced_discharge(data, False)
    assert forced_discharge({**data, "operation_mode": "self_consumption", "grid_export": "battery_ok"}, False)
    assert not forced_discharge({**data, "grid_export": "battery_ok"}, False)  # allowed
    assert not forced_discharge({**data, "operation_mode": None, "grid_export": None}, False)
    assert not forced_discharge(data, True)  # a dispatch from here
    assert not forced_discharge({**data, "vpp": {"event_active": True}}, False)
    assert not forced_discharge({**data, "cloud_extras": {"grid_services_active": True}}, False)
    assert not forced_discharge({**data, "grid_power": -100}, False)
    assert not forced_discharge({**data, "battery_power": 100}, False)
    # A little is enough, but only beyond the solar power.
    small = {**data, "battery_power": 1300, "grid_power": -300, "solar_power": 0}
    assert forced_discharge(small, False)
    assert forced_discharge({**small, "solar_power": -4}, False)
    assert forced_discharge({**small, "solar_power": None}, False)
    assert not forced_discharge({**small, "solar_power": 250}, False)
    assert not forced_discharge({**data, "battery_power": 3500, "grid_power": -4000, "solar_power": 4000}, False)
    assert not forced_discharge({**data, "grid_power": None}, False)


def test_discharge_below_the_backup_reserve_is_forced() -> None:
    # #70: the Tesla app showed "Calibration in Progress".
    data = {"battery_power": 791, "grid_power": -525, "solar_power": 514.5, "battery_level": 19.8, "reserve": 25.0,
            "grid_status": "UP", "operation_mode": "autonomous", "grid_export": "pv_only",
            "vpp": {"event_active": False}}
    assert forced_discharge(data, False)
    assert forced_discharge({**data, "operation_mode": "self_consumption", "grid_export": "battery_ok"}, False)
    assert not forced_discharge(data, True)
    assert not forced_discharge({**data, "vpp": {"event_active": True}}, False)
    assert not forced_discharge({**data, "grid_status": "DOWN"}, False)  # an outage uses the reserve
    assert not forced_discharge({**data, "grid_status": None}, False)
    assert not forced_discharge({**data, "battery_power": 60}, False)  # held at the reserve
    assert not forced_discharge({**data, "battery_power": -1500}, False)  # charging back up to it
    assert not forced_discharge({**data, "battery_level": 24.5}, False)
    for key in ("battery_power", "battery_level", "reserve"):
        assert not forced_discharge({**data, key: None}, False)


async def test_request_there_at_setup_waits_then_runs(hass: HomeAssistant, fake_powerwall, freezer) -> None:
    fake_powerwall.alert_list = ["SystemConnectedToGrid", "CalibrationRequested"]
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DIN, data=V1R, title="Powerwall")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    calibrating_id = _eid(hass, "binary_sensor", "battery_calibrating")
    assert hass.states.get(calibrating_id).state == "off"
    coordinator = entry.runtime_data.coordinator
    freezer.tick(timedelta(seconds=30))
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(calibrating_id).state == "off"
    waiting_id = _eid(hass, "binary_sensor", "calibration_waiting")
    assert hass.states.get(waiting_id).state == "on"
    # A real calibration, against the settings.
    with patch("custom_components.tesla_tedapi.coordinator.forced_discharge", return_value=True):
        for _ in range(4):
            freezer.tick(timedelta(minutes=5))
            await coordinator.async_refresh()
            await hass.async_block_till_done()
    assert hass.states.get(calibrating_id).state == "on"
    assert hass.states.get(waiting_id).state == "off"


def test_gateway_not_ready_is_no_problem_while_off_grid() -> None:
    """DisallowService is listed for as long as the Powerwall is off-grid (a
    user's power cut, December 2026): only the time on the grid counts."""
    t, minute = AlertTracker(), timedelta(minutes=1)
    now = _t("2026-12-28T12:00:00+00:00")
    t.update(["DisallowService", "BatteryComms"], {}, now)
    t.note_grid("DOWN", now)
    t.note_grid("DOWN", now + 60 * minute)
    assert t.problems(now + 60 * minute) == ["BatteryComms"]  # other alerts count as always
    # Not known, and not back yet: still off-grid.
    t.note_grid(None, now + 70 * minute)
    assert t.problems(now + 70 * minute) == ["BatteryComms"]
    t.note_grid("SYNCING", now + 80 * minute)
    assert t.problems(now + 80 * minute) == ["BatteryComms"]
    # Listed a moment longer once the grid is back.
    t.note_grid("UP", now + 81 * minute)
    assert t.problems(now + 81 * minute) == ["BatteryComms"]
    # It stays: a problem after all.
    t.note_grid("UP", now + 90 * minute)
    assert t.problems(now + 90 * minute) == ["BatteryComms", "DisallowService"]


async def test_no_repair_for_gateway_not_ready_in_a_power_cut(hass: HomeAssistant, fake_powerwall, freezer) -> None:
    cut = ["DisallowService", "GridFaultContactorTrip", "SiteMeterOpenCurrentSensor", "SystemIslandedActive",
           "UnscheduledIslandContactorOpen"]
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DIN, data=V1R, title="Powerwall")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data.coordinator
    issue = f"alert_{entry.entry_id}_DisallowService"

    async def read(minutes: float) -> str:
        freezer.tick(timedelta(minutes=minutes))
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        return hass.states.get(_eid(hass, "binary_sensor", "alert_problem")).state

    fake_powerwall.grid, fake_powerwall.alert_list = "DOWN", cut
    for _ in range(5):
        assert await read(9) == "off"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue) is None
    details = {row["alert"]: row for row in coordinator.data["alert_details"]}
    # Normal off-grid: no warning in the level, the details or the event.
    assert details["DisallowService"]["severity"] == "notice"
    assert hass.states.get(_eid(hass, "sensor", "alert_level")).state == "notice"
    assert all(details[code]["severity"] == "notice" and details[code]["description"] != code
               for code in cut if code != "DisallowService")
    # On the grid it is a problem once it lasts.
    fake_powerwall.grid, fake_powerwall.alert_list = "UP", ["SystemConnectedToGrid", "DisallowService"]
    assert await read(1) == "off"
    assert hass.states.get(_eid(hass, "sensor", "alert_level")).state == "warning"
    assert await read(11) == "on"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue) is not None


def test_gateway_not_ready_is_reported_as_a_notice_off_grid() -> None:
    t, minute = AlertTracker(), timedelta(minutes=1)
    now = _t("2026-12-28T12:00:00+00:00")

    def read(status: str, names: list[str], minutes: int) -> list[tuple[str, str, str]]:
        t.note_grid(status, now + minutes * minute)
        return [(c.kind, c.name, c.severity) for c in t.update(names, {}, now + minutes * minute)]

    assert read("UP", [], 0) == []
    assert read("DOWN", ["DisallowService"], 1) == [("raised", "DisallowService", "notice")]
    assert read("UP", [], 2) == [("cleared", "DisallowService", "notice")]
    # On the grid, as when the gateway restarts, it is a warning.
    assert read("UP", ["DisallowService"], 3) == [("raised", "DisallowService", "warning")]
    assert read("UP", [], 4) == [("cleared", "DisallowService", "warning")]
