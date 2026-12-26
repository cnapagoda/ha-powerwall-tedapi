"""Powerwall gateway alerts: what they mean and how serious they are.

Tesla does not document these codes. The descriptions below come from the
code names and from how the alerts behave on real systems (pypowerwall and
community reports); anything not listed is shown under its raw name as a
notice. The English texts here are the fallback: the translations live in
strings.json (selector.alert_description and selector.alert_short, keyed by
the lower-case code)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from .texts import ALERT_DESCRIPTION, ALERT_SHORT, ENGLISH, Texts

SEVERITY_STATUS = "status"    # normal operation, nothing to do
SEVERITY_NOTICE = "notice"    # unusual but harmless, or unknown
SEVERITY_WARNING = "warning"  # fine if brief (restarts, switch toggles); a problem if it lasts
SEVERITY_FAULT = "fault"      # the Powerwall reports a fault

SEVERITIES = (SEVERITY_STATUS, SEVERITY_NOTICE, SEVERITY_WARNING, SEVERITY_FAULT)
PROBLEM_SEVERITIES = (SEVERITY_WARNING, SEVERITY_FAULT)
# A warning or fault must last this long before it counts as a problem;
# restarts and the On/Off switch raise many of them for a few minutes.
PROBLEM_AFTER = timedelta(minutes=10)

# One text for the arc-fault detector's numbered data codes (#49).
_ARC_FAULT_DATA = "Detail data from the Powerwall's arc-fault detector (seen together with other arc-fault alerts)"

CATALOGUE: dict[str, tuple[str, str]] = {
    # Status
    "SystemConnectedToGrid": (SEVERITY_STATUS, "Connected to the grid"),
    "FWUpdateSucceeded": (SEVERITY_STATUS, "The last firmware update installed successfully"),
    "BAGGR_a007_EndOfCharge": (SEVERITY_STATUS, "Battery is full"),
    "BackfeedLimited": (SEVERITY_STATUS, "Export to the grid is being limited (export setting or export limit)"),
    # Listed while grid charging is on, not while it is off (one Powerwall 3,
    # three weeks of history; 2.1.0 to 2.9.1 said the opposite). Not always
    # listed while it is on.
    "ChargeOnlyFromSolarOverride": (
        SEVERITY_STATUS,
        "Charging from the grid is allowed; the solar-only charging rule is overridden",
    ),
    # Seen on a Powerwall 3 while a charge was asked for (a charging dispatch,
    # max backup) with grid charging off at night, cleared when it ended
    # (2.9.0; also on #36's Powerwall 3). Also raised with grid charging on,
    # on a site that may only charge from the grid for Storm Watch (#47).
    "SolarChargeOnlyLimited": (
        SEVERITY_STATUS,
        "A charge was asked for, but only solar may charge the battery right now",
    ),
    "SelfConsumptionReservedLimit": (SEVERITY_STATUS, "Battery is at the backup reserve"),
    # Came and went about 50 times while a Powerwall 3 charged from the grid
    # in a Storm Watch event on firmware 26.42.1 (#40). Tesla doesn't say what
    # it means: the description only restates the code.
    "RampRateLimited": (
        SEVERITY_STATUS,
        "How fast the power may change is being limited (seen often while charging)",
    ),
    "PCH_a054_pwsDisabledMpptEnableLine": (
        SEVERITY_STATUS,
        "The Powerwall's built-in solar inputs (MPPT) are off, normal when solar uses a separate inverter",
    ),
    "BMS_a045_SW_SOC_Change": (SEVERITY_STATUS, "Battery recalibrated its state of charge"),
    "BatteryCalibration": (SEVERITY_STATUS, "Battery is calibrating its charge level"),
    # On two Powerwall 3 sites (26.34.3) raised in the same reading as the
    # calibration's discharge started, and listed while it ran and while a
    # calibration postponed in the Tesla app waited; BatteryCalibration was
    # never reported. The calibration exported at full power whatever the
    # operation mode and export settings (#42).
    "CalibrationRequested": (
        SEVERITY_STATUS,
        "A battery calibration has started, or one postponed in the Tesla app is waiting: it may run the "
        "battery almost empty, exporting whatever the settings, then charge it to full",
    ),
    "RealPowerConfigLimited": (SEVERITY_STATUS, "Power is held below a configured limit"),
    "GridCodesWrite": (SEVERITY_STATUS, "The gateway is writing its grid-code settings"),
    "PodCommissionTime": (SEVERITY_STATUS, "A battery is recording its commissioning time"),
    "BMS_a089_LifeModel_StoDcrGrowth_Change": (SEVERITY_STATUS, "Battery updated its ageing estimate"),
    # Notices
    "EnergyAccumulatorIrrational": (SEVERITY_NOTICE, "An energy counter jumped implausibly"),
    "OpticasterRetry": (SEVERITY_NOTICE, "The gateway's energy optimiser is retrying"),
    "EVSEMIA": (SEVERITY_NOTICE, "The gateway can't reach an EV charger (Wall Connector)"),
    "UserEVSEMIA": (SEVERITY_NOTICE, "The gateway can't reach an EV charger (Wall Connector), user-facing alert"),
    "EVSENotChargingWhenAllowed": (
        SEVERITY_NOTICE,
        "An EV charger (Wall Connector) is not charging although it is allowed to",
    ),
    # Notice, not warning (2.8.1, #29): a healthy Powerwall 3 and its Expansion
    # Pack reported it for days after a firmware update, so it isn't a problem
    # on its own.
    "BMS_a023_SW_Assertion": (SEVERITY_NOTICE, "Battery management software reported an internal error"),
    # With FullPackEnergyCapped below, on an owner's Powerwall 2 (December 2026,
    # a public report): about 300 W went to the grid for 16 hours whatever the
    # home used, then it cleared and normal power was back.
    "SafeDischargeActive": (
        SEVERITY_NOTICE,
        "The battery is discharging slowly by itself (seen on a Powerwall 2 for about 16 hours when its "
        "capacity was capped)",
    ),
    # Seen for about 30 s at a time, each while exporting at full power up to
    # a site export limit (#37): notices.
    "PWS_a082_PowerLimits": (
        SEVERITY_NOTICE,
        "The Powerwall held its power at a limit for a moment (seen while exporting at the site's export limit)",
    ),
    "HighControlLoopJitter": (
        SEVERITY_NOTICE,
        "The gateway's control timing was briefly irregular (seen during full-power export)",
    ),
    # On a Powerwall 3 and its Expansion Pack since firmware 26.42.1 (#36).
    # Tesla doesn't say what they mean: the descriptions only restate the
    # codes. Notices, like an unknown code.
    "BMS_a083_Nvram_Filecache": (
        SEVERITY_NOTICE,
        "Battery management reported a problem with its stored-data cache (seen after a firmware update)",
    ),
    "PWS_a091_NvmmMigrateStuck": (
        SEVERITY_NOTICE,
        "A memory migration in the Powerwall hasn't finished (seen after a firmware update)",
    ),
    # Around sunrise on a Powerwall 3 on firmware 26.42.1, for half an hour
    # (#40). Tesla doesn't say what it means: the description only restates
    # the code.
    "PWS_a007_MciPvIrrationalABC": (
        SEVERITY_NOTICE,
        "The Powerwall found its solar input readings (A–C) implausible (seen around sunrise)",
    ),
    # On a Powerwall 3 with an Expansion Pack on firmware 26.42.1 and 26.42.2
    # (#49). Tesla doesn't say what they mean: the descriptions only restate
    # the codes. The arc-fault (AFCI) codes came as one cluster, for up to
    # 10 minutes; PWS_a088 also on its own.
    "PWS_a008_MciPvIrrationalDEF": (SEVERITY_NOTICE, "The Powerwall found its solar input readings (D–F) implausible"),
    "PWS_a039_PvUnavailable": (
        SEVERITY_NOTICE,
        "The Powerwall reported its solar inputs as unavailable (seen for a few seconds)",
    ),
    "PCH_a032_invLostCurrentControl": (
        SEVERITY_NOTICE,
        "The Powerwall's inverter reported that it lost control of its current",
    ),
    "PWS_a088_AfciSvmBaselineArc": (
        SEVERITY_NOTICE,
        "The Powerwall's arc-fault detector reported an arc in its baseline measurement",
    ),
    "PWS_a083_AfciSvmTriggered": (SEVERITY_NOTICE, "The Powerwall's arc-fault detector was triggered"),
    "PWS_a067_AfciEarlyWarning": (SEVERITY_NOTICE, "The Powerwall's arc-fault detector raised an early warning"),
    "PWS_a068_AfciLateWarning": (SEVERITY_NOTICE, "The Powerwall's arc-fault detector raised a late warning"),
    "PWS_a011_AfciFaultData1": (SEVERITY_NOTICE, _ARC_FAULT_DATA),
    "PWS_a022_AfciFaultData2": (SEVERITY_NOTICE, _ARC_FAULT_DATA),
    "PWS_a023_AfciFaultData3": (SEVERITY_NOTICE, _ARC_FAULT_DATA),
    "PWS_a026_AfciFaultData6": (SEVERITY_NOTICE, _ARC_FAULT_DATA),
    # Warnings: expected during restarts or switch toggles, a problem if they last
    "IslandChecksFailed": (
        SEVERITY_WARNING,
        "Backup readiness check failed (normal for a few minutes when the battery fills or after a restart)",
    ),
    "BatteryComms": (SEVERITY_WARNING, "The gateway can't communicate with a battery"),
    "PVInverterComms": (SEVERITY_WARNING, "Lost communication with the solar inverter"),
    "SolarMeterComms": (SEVERITY_WARNING, "Lost communication with the solar meter (brief dropouts are common)"),
    "IEEE1547Trip": (SEVERITY_WARNING, "Grid-connection protection tripped (grid voltage or frequency out of range)"),
    "DisallowService": (SEVERITY_WARNING, "Gateway is not ready for service"),
    "PCH_a053_pwsDisabledInvEnableLine": (SEVERITY_WARNING, "Inverter is disabled"),
    "PCH_a055_pwsDisabledDcdcEnableLine": (SEVERITY_WARNING, "Battery DC-DC converter is disabled"),
    "PWS_a014_HvpNotActive": (SEVERITY_WARNING, "Battery high-voltage controller is not active"),
    "PWS_a021_HvpMia": (SEVERITY_WARNING, "Battery high-voltage controller is not responding"),
    # With the arc-fault notices above (#49). A fault by its name, so a
    # warning: a problem if it lasts.
    "PWS_a010_AfciFault": (SEVERITY_WARNING, "The Powerwall's arc-fault detector reported a fault"),
    "BAGGR_a005_NumBatteriesExpectedMismatch": (SEVERITY_WARNING, "Fewer battery packs found than expected"),
    "BMS_a037_SW_NVRAM_Config_Error": (SEVERITY_WARNING, "Battery management settings could not be read"),
    # On an owner's Powerwall 2 whose full capacity fell to 6.95 kWh (December
    # 2026, a public report); it stayed on. A warning, so Problem also turns
    # on for a battery capped before the integration was installed, which the
    # capacity check (wear.CapacityDrops) can't see.
    "FullPackEnergyCapped": (
        SEVERITY_WARNING,
        "The battery's capacity is capped: it holds less energy than normal (seen on a Powerwall 2 that fell to "
        "about half its capacity)",
    ),
    # Faults
    "BatteryFault": (SEVERITY_FAULT, "Battery fault"),
    "SystemShutdown": (SEVERITY_FAULT, "System shut down"),
    "PWS_a009_Rsd": (SEVERITY_FAULT, "Rapid shutdown is active (On/Off switch or rapid-shutdown button)"),
    "PWS_a014_HvpFault": (SEVERITY_FAULT, "Battery high-voltage controller fault"),
    "PWS_a044_HvpRsdFault": (SEVERITY_FAULT, "Battery rapid-shutdown fault"),
    "PWS_a045_BattVRationality": (SEVERITY_FAULT, "Battery voltage reading is implausible"),
}


# Short labels for the "Active alerts" sensor; codes not listed use their
# description (or raw name).
SHORT: dict[str, str] = {
    "FWUpdateSucceeded": "Firmware update succeeded",
    "BackfeedLimited": "Export limited",
    "ChargeOnlyFromSolarOverride": "Grid charging allowed",
    "SolarChargeOnlyLimited": "Charge limited to solar",
    "SelfConsumptionReservedLimit": "At backup reserve",
    "RampRateLimited": "Power ramp limited",
    "PCH_a054_pwsDisabledMpptEnableLine": "Built-in solar inputs off",
    "BMS_a045_SW_SOC_Change": "Charge level recalibrated",
    "BatteryCalibration": "Battery calibrating",
    "CalibrationRequested": "Calibration requested",
    "RealPowerConfigLimited": "Power limited by settings",
    "GridCodesWrite": "Writing grid settings",
    "PodCommissionTime": "Battery commissioning",
    "BatteryComms": "Battery comms lost",
    "BMS_a089_LifeModel_StoDcrGrowth_Change": "Ageing estimate updated",
    "EnergyAccumulatorIrrational": "Energy counter jump",
    "OpticasterRetry": "Optimiser retrying",
    "EVSEMIA": "EV charger not responding",
    "UserEVSEMIA": "EV charger not responding (user alert)",
    "EVSENotChargingWhenAllowed": "EV charger not charging",
    "IslandChecksFailed": "Backup check failed",
    "PVInverterComms": "Solar inverter comms lost",
    "SolarMeterComms": "Solar meter comms lost",
    "IEEE1547Trip": "Grid protection trip",
    "DisallowService": "Gateway not ready",
    "PCH_a053_pwsDisabledInvEnableLine": "Inverter disabled",
    "PCH_a055_pwsDisabledDcdcEnableLine": "DC-DC converter disabled",
    "PWS_a014_HvpNotActive": "Battery controller inactive",
    "PWS_a021_HvpMia": "Battery controller not responding",
    "BAGGR_a005_NumBatteriesExpectedMismatch": "Battery packs missing",
    "BMS_a037_SW_NVRAM_Config_Error": "Battery settings error",
    "BMS_a023_SW_Assertion": "Battery software error",
    "SafeDischargeActive": "Slow discharge running",
    "FullPackEnergyCapped": "Battery capacity capped",
    "PWS_a082_PowerLimits": "Power held at a limit",
    "HighControlLoopJitter": "Control timing irregular",
    "BMS_a083_Nvram_Filecache": "Battery data cache problem",
    "PWS_a091_NvmmMigrateStuck": "Memory migration unfinished",
    "PWS_a007_MciPvIrrationalABC": "Solar readings implausible",
    "PWS_a008_MciPvIrrationalDEF": "Solar readings implausible (D–F)",
    "PWS_a039_PvUnavailable": "Solar inputs unavailable",
    "PCH_a032_invLostCurrentControl": "Inverter lost current control",
    "PWS_a088_AfciSvmBaselineArc": "Arc-fault baseline arc",
    "PWS_a083_AfciSvmTriggered": "Arc-fault detector triggered",
    "PWS_a067_AfciEarlyWarning": "Arc-fault early warning",
    "PWS_a068_AfciLateWarning": "Arc-fault late warning",
    "PWS_a011_AfciFaultData1": "Arc-fault data 1",
    "PWS_a022_AfciFaultData2": "Arc-fault data 2",
    "PWS_a023_AfciFaultData3": "Arc-fault data 3",
    "PWS_a026_AfciFaultData6": "Arc-fault data 6",
    "PWS_a010_AfciFault": "Arc-fault detector fault",
    "PWS_a009_Rsd": "Rapid shutdown active",
    "PWS_a014_HvpFault": "Battery controller fault",
    "PWS_a044_HvpRsdFault": "Rapid-shutdown fault",
    "PWS_a045_BattVRationality": "Battery voltage implausible",
}

# Alert level sensor states: the most serious active alert ("ok" when only
# status alerts are active).
LEVELS = ("ok", SEVERITY_NOTICE, SEVERITY_WARNING, SEVERITY_FAULT)

# Warnings that are routinely brief need to last longer before they become a
# Problem/repair: "Backup check failed" shows for a few minutes most days when
# the battery reaches full while charging hard, and after restarts.
MIN_PROBLEM_AFTER: dict[str, timedelta] = {
    "IslandChecksFailed": timedelta(minutes=30),
}


def problem_after(name: str, after: timedelta) -> timedelta:
    """How long an alert must last before it counts as a Problem."""
    return max(after, MIN_PROBLEM_AFTER.get(name, timedelta(0)))
MAX_STATE_LENGTH = 255


# The Active alerts state when there are none (selector.alert_short.options).
NO_ALERTS_KEY = "no_alerts"


def short(name: str, texts: Texts = ENGLISH) -> str:
    if name in SHORT:
        return texts.get(ALERT_SHORT, name, SHORT[name])
    return describe(name, texts)[1]


def level(names: list[str]) -> str:
    worst = "ok"
    for name in names:
        severity = describe(name)[0]
        if severity != SEVERITY_STATUS and LEVELS.index(severity) > LEVELS.index(worst):
            worst = severity
    return worst


def summary(names: list[str], texts: Texts = ENGLISH) -> str:
    """Short labels, most serious first, within a state's 255 characters."""
    order = {s: i for i, s in enumerate(reversed(SEVERITIES))}
    labels = [short(n, texts) for n in sorted(names, key=lambda n: (order[describe(n)[0]], short(n, texts)))]
    text = " · ".join(labels) if labels else texts.get(ALERT_SHORT, NO_ALERTS_KEY, "None")
    if len(text) > MAX_STATE_LENGTH:
        text = text[: MAX_STATE_LENGTH - 1].rstrip(" ·") + "…"
    return text


def describe(name: str, texts: Texts = ENGLISH) -> tuple[str, str]:
    """(severity, description) for an alert code, the description in the
    language of `texts`. Unknown codes are notices described by their name."""
    if name not in CATALOGUE:
        return SEVERITY_NOTICE, name
    severity, description = CATALOGUE[name]
    return severity, texts.get(ALERT_DESCRIPTION, name, description)


# A Powerwall 3 (26.34.3) never reports BatteryCalibration. It lists
# CalibrationRequested from the moment the calibration starts (also while one
# postponed in the Tesla app waits), and can keep listing it after the
# calibration has ended. One of these appeared from the batteries as a
# calibration ended (#42): BMS_a045 on one site, BMS_a023 on another, there
# in the same reading the request cleared.
CALIBRATION_ENDED = {"BMS_a045_SW_SOC_Change": "recalibrated", "BMS_a023_SW_Assertion": "software_error"}
CALIBRATION_ENDS = ("recalibrated", "software_error", "cleared")
# Kept through one full reading that doesn't list them: on 11-27 a single reading
# mid-calibration came back without CalibrationRequested (and other gateway
# alerts), which ended the calibration and announced it again a minute later.
HELD_ALERTS = ("BatteryCalibration", "CalibrationRequested")
# A request says that a calibration waits, not that it runs: on one Powerwall 3
# it was listed for nine days with no discharge and nothing in the Tesla app
# (#68), then the app said "Calibration in Progress" (#70). It runs once the
# battery discharges against the settings, and is taken to run this long after
# that was last seen (it may pause, or charge the battery again).
CALIBRATION_RUNS = timedelta(hours=6)
# On two Powerwall 3 sites (26.34.3) the request came as the calibration began,
# in the same reading as a discharge of 8 to 9 kW. So a discharge like that
# with a request this new is the calibration, also when export is allowed.
REQUEST_NEW_FOR = timedelta(minutes=10)
CALIBRATION_START_W = 3000
CALIBRATION_START_EXPORT_W = 1000
# How a calibration's discharge looks: the battery exports although it may not
# (9 kW of 9.4 on a Powerwall 3), and how long it has to last. A load switching
# off exports for a moment too, and a VPP event can be 5 minutes old when
# Tesla's answer is read. In 17 days of a Powerwall 3 without a calibration,
# the longest such export of 200 W or more was under 5 minutes.
CALIBRATION_EXPORT_W = 200
CALIBRATION_FORCED_FOR = timedelta(minutes=10)
# Readings without it in between, together at most this long, don't start the
# count again: the home's use can dip for a moment.
CALIBRATION_DIPS = timedelta(minutes=2)
# Another one only followed the home's use, about 1.5 kW, and went on below the
# backup reserve (#70: 19.8 % with a 25 % reserve), where the battery is
# otherwise held at 0 W.
CALIBRATION_BELOW_RESERVE_W = 200
CALIBRATION_BELOW_RESERVE_PCT = 1
# Nothing else does that with the grid there, so it has to last less long: a
# reserve just raised takes the battery a moment to follow. Not where a VPP
# event Tesla hasn't told us of yet can be behind it (below_reserve_for_sure).
CALIBRATION_BELOW_RESERVE_FOR = timedelta(minutes=2)
# A second reading without them counts only this long after the first: a
# refresh sooner (after a setting change, a dispatch call) can be the client's
# cached copy of the same reading, kept up to 5 s.
HELD_FOR = timedelta(seconds=8)
# Listed by the gateway while it is off-grid because it was asked to be ("Go
# off-grid" in the Tesla app, an off-grid run from here or from another
# integration), and not in a grid outage (seen on a Powerwall 3, 26.42.2).
REQUESTED_ISLAND_ALERT = "ScheduledIslandContactorOpen"
# The alert the client adds for the grid status (one of these, always).
GRID_ALERTS = frozenset({
    "SystemConnectedToGrid", "SystemGridConnected", "SystemIslandedActive", "SystemIslandedReady",
    "SystemTransitionToGrid", "SystemTransitionToIsland", "SystemMicroGridFaulted", "SystemWaitForUser",
    "GridServicesActive",
})


def _since_times(details: list[dict[str, Any]]) -> dict[str, datetime | None]:
    times: dict[str, datetime | None] = {}
    for row in details:
        try:
            times[str(row.get("alert"))] = datetime.fromisoformat(str(row.get("since")))
        except ValueError:
            times[str(row.get("alert"))] = None
    return times


def _ended_since(times: dict[str, datetime | None], start: datetime | None) -> str | None:
    """How a calibration that began at `start` ended, by an end alert raised
    with it or later (an older one doesn't count: BMS_a023 stayed listed for
    days). A time that can't be read counts."""
    for code, end in CALIBRATION_ENDED.items():
        if code in times:
            raised = times[code]
            if start is None or raised is None or raised >= start:
                return end
    return None


def calibrating(details: list[dict[str, Any]]) -> bool:
    """BatteryCalibration listed, or CalibrationRequested listed with no end
    alert raised since the request."""
    times = _since_times(details)
    if "BatteryCalibration" in times:
        return True
    if "CalibrationRequested" not in times:
        return False
    return _ended_since(times, times["CalibrationRequested"]) is None


def _battery_is_asked_for(data: dict[str, Any], dispatching: bool) -> bool:
    """A dispatch or a VPP event discharges the battery, whatever the settings."""
    return bool(dispatching or (data.get("vpp") or {}).get("event_active")
                or (data.get("cloud_extras") or {}).get("grid_services_active"))


def forced_discharge(data: dict[str, Any], dispatching: bool) -> bool:
    """The battery discharges although the settings don't let it: what a
    calibration does. Either it exports (forced_export), or it goes on below
    the backup reserve (below_reserve)."""
    return not _battery_is_asked_for(data, dispatching) and (forced_export(data) or below_reserve(data))


def strong_export(data: dict[str, Any], dispatching: bool) -> bool:
    """The battery exports at high power, allowed or not: with a request that
    is new, the start of its calibration (REQUEST_NEW_FOR)."""
    battery, grid = data.get("battery_power"), data.get("grid_power")
    if battery is None or grid is None or _battery_is_asked_for(data, dispatching):
        return False
    return bool(battery >= CALIBRATION_START_W and grid <= -CALIBRATION_START_EXPORT_W)


def below_reserve(data: dict[str, Any]) -> bool:
    """The battery discharges below the backup reserve while the grid is
    there. A calibration that only followed the home's use, without the export
    at high power, did (#70). In an outage it's normal."""
    battery, charge, reserve = data.get("battery_power"), data.get("battery_level"), data.get("reserve")
    if battery is None or charge is None or reserve is None or data.get("grid_status") != "UP":
        return False
    return bool(battery >= CALIBRATION_BELOW_RESERVE_W and charge <= reserve - CALIBRATION_BELOW_RESERVE_PCT)


def below_reserve_for_sure(data: dict[str, Any], dispatching: bool) -> bool:
    """below_reserve(), and no VPP event can be the reason: the site is in no
    program, or the battery is below the reserve such an event keeps."""
    if _battery_is_asked_for(data, dispatching) or not below_reserve(data):
        return False
    extras = data.get("cloud_extras") or {}
    if data.get("vpp") is None and not extras.get("grid_services_enabled"):
        return True
    kept = extras.get("vpp_backup_reserve")
    return kept is not None and bool(data["battery_level"] <= kept - CALIBRATION_BELOW_RESERVE_PCT)


def forced_export(data: dict[str, Any]) -> bool:
    """The battery exports, and the settings don't allow it. Only the export
    beyond the solar power is the battery's: exporting solar is allowed."""
    battery, grid = data.get("battery_power"), data.get("grid_power")
    if battery is None or grid is None:
        return False
    mode, export = data.get("operation_mode"), data.get("grid_export")
    forbidden = mode in ("self_consumption", "backup") or export in ("pv_only", "never")
    from_battery = min(battery, -grid - max(data.get("solar_power") or 0, 0))
    return bool(forbidden and from_battery >= CALIBRATION_EXPORT_W)


class CalibrationTracker:
    """Whether a calibration waits or runs, when the running one started, and
    when and how the last one ended: `recalibrated` (BMS_a045),
    `software_error` (BMS_a023) or `cleared` (the calibration alert went
    without either).

    CalibrationRequested alone means that one waits. It runs while the gateway
    lists BatteryCalibration, or once the battery discharges against the
    settings with a request listed."""

    def __init__(self) -> None:
        self.waiting_since: datetime | None = None
        self.started: datetime | None = None
        self.last_ended: datetime | None = None
        self.last_end: str | None = None
        # The request (its start time) still listed when the last calibration
        # ended: once its end alert clears, it doesn't stand for another.
        self.ended_request: datetime | None = None
        # Until when the calibration is taken to run without another sign.
        self.until: datetime | None = None
        # Since when the battery discharges against the settings.
        self._forced: datetime | None = None
        # How long it didn't in between, and the last reading: when, and whether it did.
        self._dips = timedelta()
        self._read: datetime | None = None
        self._read_forced = False
        # Since when it discharges below the reserve for sure.
        self._below: datetime | None = None
        # Postponed from here: the new request's first discharge is dealt with.
        self._postponed = False

    def calibrating(self, details: list[dict[str, Any]]) -> bool:
        """calibrating(), except for a request whose calibration has ended:
        one waits or runs."""
        if not calibrating(details):
            return False
        times = _since_times(details)
        return (
            "BatteryCalibration" in times
            or self.ended_request is None
            or times["CalibrationRequested"] != self.ended_request
        )

    def postponed(self) -> None:
        """The calibration was postponed from here: it waits again. If the
        battery goes on discharging, it counts as running again."""
        self.started = self.until = self._forced = self._below = None
        self._postponed = True

    def _track_forced(self, now: datetime, forced: bool) -> None:
        """Since when the battery discharges against the settings, short dips
        (CALIBRATION_DIPS) aside."""
        if self._forced is None:
            self._forced, self._dips = (now if forced else None), timedelta()
        elif not (forced and self._read_forced):
            # From the reading before a dip to the one after it.
            self._dips += now - (self._read or now)
            if self._dips > CALIBRATION_DIPS:
                self._forced, self._dips = (now if forced else None), timedelta()
        self._read, self._read_forced = now, forced

    def _running_since(self, times: dict[str, datetime | None], now: datetime, forced: bool,
                       strong: bool, below: bool) -> datetime | None:
        """When the calibration started, if this reading shows that it runs."""
        self._track_forced(now, forced)
        self._below = (self._below or now) if below else None
        if "BatteryCalibration" in times:
            return times["BatteryCalibration"] or now
        if forced and self._forced is not None and now - self._forced >= CALIBRATION_FORCED_FOR:
            return self._forced
        if self._below is not None and now - self._below >= CALIBRATION_BELOW_RESERVE_FOR:
            return self._below
        requested = times.get("CalibrationRequested") or now
        if strong and not self._postponed and now - requested <= REQUEST_NEW_FOR:
            return requested
        return None

    def update(self, details: list[dict[str, Any]], now: datetime, *, first: bool = False,
               forced: bool = False, strong: bool = False, below: bool = False) -> None:
        """One reading's alerts. first: the first reading ever, so an alert's
        start time isn't known. forced, strong, below: see
        forced_discharge(), strong_export() and below_reserve_for_sure()."""
        times = _since_times(details)
        if self.calibrating(details):
            since = self._running_since(times, now, forced, strong and not first, below)
            if since is not None:
                self.started = self.started or since
                self.until = now + CALIBRATION_RUNS
            elif self.started is not None and (self.until is None or now >= self.until):
                # No sign of it any more, and no end alert either.
                self.started = self.until = None
            self.waiting_since = None if self.started else times.get("CalibrationRequested") or now
            return
        self.waiting_since = self.until = self._forced = self._below = None
        if "CalibrationRequested" not in times:
            self._postponed = False
        if self.started is None:
            return
        self.last_end = _ended_since(times, self.started) or "cleared"
        self.last_ended = now
        self.started = None
        self.ended_request = times.get("CalibrationRequested")

    def attributes(self) -> dict[str, Any]:
        return {
            "started": self.started.isoformat() if self.started else None,
            "last_ended": self.last_ended.isoformat() if self.last_ended else None,
            "last_end": self.last_end,
        }

    def as_dict(self) -> dict[str, Any]:
        return {**self.attributes(),
                "ended_request": self.ended_request.isoformat() if self.ended_request else None,
                "running_until": self.until.isoformat() if self.until else None}

    def restore(self, saved: dict[str, Any]) -> None:
        def when(key: str) -> datetime | None:
            try:
                value = datetime.fromisoformat(str(saved.get(key)))
            except ValueError:
                return None
            return value if value.tzinfo is not None else None

        # Not saved before 2.13.2, when a request alone counted as a running
        # calibration: one that does run is seen again within minutes.
        self.until = when("running_until")
        self.started = when("started") if self.until is not None else None
        self.last_ended = when("last_ended")
        self.ended_request = when("ended_request")
        end = saved.get("last_end")
        self.last_end = end if end in CALIBRATION_ENDS else None


@dataclass
class AlertChange:
    kind: str  # "raised" or "cleared"
    name: str
    severity: str
    description: str
    sources: list[str]


class AlertTracker:
    """Remembers when each alert appeared, so changes and lasting problems
    can be reported."""

    def __init__(self, texts: Texts = ENGLISH) -> None:
        self.since: dict[str, datetime] = {}
        self.sources: dict[str, list[str]] = {}
        self._initialised = False
        # Held alerts missing from the last reading, and since when (see
        # HELD_ALERTS).
        self._held: dict[str, datetime] = {}
        # Language of the descriptions in changes and details.
        self.texts = texts

    @property
    def initialised(self) -> bool:
        """Whether there was a reading before, here or saved."""
        return self._initialised

    def update(self, gateway: list[str] | None, packs: dict[str, list[str]], now: datetime) -> list[AlertChange]:
        """Feed one reading; returns what was raised or cleared since the last one.
        The first reading only sets the baseline (no changes reported)."""
        current: dict[str, list[str]] = {}
        for name in gateway or []:
            current.setdefault(name, []).append("gateway")
        for pack, names in packs.items():
            for name in names:
                current.setdefault(name, []).append(pack)
        held = {name: self._held.get(name, now) for name in HELD_ALERTS
                if name in self.since and name not in current}
        held = {name: missed for name, missed in held.items() if now - missed < HELD_FOR}
        for name in held:
            current[name] = self.sources.get(name, [])
        self._held = held

        changes: list[AlertChange] = []
        if self._initialised:
            for name in sorted(current.keys() - self.since.keys()):
                changes.append(AlertChange("raised", name, *describe(name, self.texts), current[name]))
            for name in sorted(self.since.keys() - current.keys()):
                changes.append(AlertChange("cleared", name, *describe(name, self.texts),
                                           self.sources.get(name, [])))
        self._initialised = True

        self.since = {name: self.since.get(name, now) for name in current}
        self.sources = current
        return changes

    def as_dict(self) -> dict[str, Any]:
        """Saved between restarts (alert -> first seen, and where)."""
        return {name: {"since": since.isoformat(), "sources": self.sources.get(name, [])}
                for name, since in self.since.items()}

    def restore(self, saved: dict[str, Any]) -> None:
        """Start from saved alerts: the first reading after a restart then
        reports what changed while Home Assistant was down, and alerts keep
        their original start time."""
        since: dict[str, datetime] = {}
        for name, item in saved.items():
            try:
                since[name] = datetime.fromisoformat(item["since"])
            except (KeyError, TypeError, ValueError):
                continue
            self.sources[name] = list(item.get("sources") or [])
        self.since = since
        self._initialised = bool(since)

    def details(self) -> list[dict[str, Any]]:
        order = {s: i for i, s in enumerate(reversed(SEVERITIES))}
        rows = []
        for name, since in self.since.items():
            severity, description = describe(name, self.texts)
            rows.append({
                "alert": name,
                "severity": severity,
                "description": description,
                "since": since.isoformat(),
                "sources": self.sources.get(name, []),
            })
        return sorted(rows, key=lambda r: (order[r["severity"]], r["alert"]))

    def problems(self, now: datetime, after: timedelta = PROBLEM_AFTER) -> list[str]:
        """Warnings and faults that have lasted at least `after` (longer for
        alerts in MIN_PROBLEM_AFTER)."""
        return sorted(
            name for name, since in self.since.items()
            if describe(name)[0] in PROBLEM_SEVERITIES and now - since >= problem_after(name, after)
        )
