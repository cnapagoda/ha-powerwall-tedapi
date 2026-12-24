"""2.12.0 (#62): a VPP event can run on a site Tesla lists as not enrolled
in grid services (grid_services_enabled false). Grid services active is
shown whenever Tesla reports grid services at all, and the diagnostics
download carries Tesla's VPP programs answer, to learn its shape."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.tesla_tedapi.const import DOMAIN
from custom_components.tesla_tedapi.diagnostics import REDACTED, async_get_config_entry_diagnostics
from custom_components.tesla_tedapi.vpp import vpp_edge, vpp_status, vpp_time

from .conftest import DIN, TESLEMETRY, FakePowerwall
from .test_cloud_only import _live
from .test_fleet import _setup as _setup_fleet
from .test_storm import ACCOUNT, V1R, WIFI, _eid, _refresh, _setup

PROGRAMS = {"programs": [{"id": "prog-1", "name": "Summer VPP", "status": "enrolled",
                          "events": [{"start": "2026-12-14T16:00:00-05:00", "end": "2026-12-14T18:00:00-05:00"}]}],
            "partners": [{"name": "Some Installer Pty Ltd"}]}


async def test_grid_services_shown_on_a_site_not_enrolled(hass: HomeAssistant, fake_powerwall, fleet) -> None:
    fleet.info["components"]["grid_services_enabled"] = False
    fleet.live = {"island_status": "on_grid", "percentage_charged": 30.0, "grid_services_active": True,
                  "grid_services_power": 1280.0, "timestamp": datetime.now(UTC).isoformat()}
    entry = await _setup_fleet(hass, {"connection_mode": "cloud", "scan_interval": 30, **TESLEMETRY})
    assert hass.states.get(_eid(hass, "binary_sensor", "grid_services_active")).state == "on"
    assert hass.states.get(_eid(hass, "sensor", "grid_services_power")).state == "1280.0"
    assert entry.runtime_data.coordinator.data["cloud_extras"]["grid_services_enabled"] is False


async def test_nothing_reported_no_entities(hass: HomeAssistant, fake_powerwall, fleet) -> None:
    fleet.info["components"].pop("grid_services_enabled", None)
    fleet.live = {"island_status": "on_grid", "percentage_charged": 30.0, "timestamp": datetime.now(UTC).isoformat()}
    await _setup_fleet(hass, {"connection_mode": "cloud", "scan_interval": 30, **TESLEMETRY})
    assert _eid(hass, "binary_sensor", "grid_services_active") is None
    assert _eid(hass, "sensor", "grid_services_power") is None


async def test_diagnostics_carry_the_vpp_programs(hass: HomeAssistant, fake_powerwall) -> None:
    FakePowerwall.programs = PROGRAMS
    entry = await _setup(hass, {**V1R, **ACCOUNT})
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    programs = diagnostics["vpp_programs"]["owner_api"]
    assert programs["programs"] == [{"id": REDACTED, "name": REDACTED, "status": "enrolled",
                                     "events": PROGRAMS["programs"][0]["events"]}]
    assert programs["partners"] == [{"name": REDACTED}]  # the installer's name
    assert any(request.endswith("/programs") for request in FakePowerwall.cloud_requests)
    assert DIN not in str(diagnostics)


# An enrolled site's answer, in the shape Tesla sent it before and during an
# event (#62, shaggyblue 2026-12-17/18): the dispatch state is the program's,
# every time is {"seconds", "nanos"}. The values here are made up.
EVENT_START = 1797602400  # 2026-12-18 14:00 UTC


def _enrolled(state: str = "not_active", start: int = EVENT_START, hours: int = 2) -> dict:
    return {
        "programs": [{
            "program_id": "0f8e2c4a-1b3d-4e5f-9a7b-6c5d4e3f2a10",
            "program_name": "Example Power Connected Solutions",
            "program_type": "voluntary_participation_vpp", "program_sub_type": "vpp2.0",
            "participation_state": "participating", "plan_type": 0,
            "enrollment_application_id": "A1B2C3",
            "program_verbiage": {"program_settings_description": "Example Power pays you",
                                 "vpp_tour_subtitle": "Example",
                                 "program_learn_more_url": "https://example.com/example-power/vpp"},
            "program_options": {"vpp_backup_reserve_min": 20, "vpp_backup_reserve_max": 100,
                                "notification_toggles": {"vpp_event_scheduled": True}},
            "event_dispatch_state": state,
            "active_watch_event_id": "0f8e2c4a-1b3d-4e5f-9a7b-6c5d4e3f2a11",
            "active_watch_event_opted_in": True,
            "event_dispatch_priority": "storm_watch",
            "events": [{
                "watch_event_id": "0f8e2c4a-1b3d-4e5f-9a7b-6c5d4e3f2a11", "event_type": 3,
                "start": {"seconds": start}, "end": {"seconds": start + hours * 3600}, "opted_in": True,
                "dispatches": [{"watch_event_id": "0f8e2c4a-1b3d-4e5f-9a7b-6c5d4e3f2a11",
                                "dispatch_uuid": "0f8e2c4a-1b3d-4e5f-9a7b-6c5d4e3f2a1b",
                                "dispatch_time": {"seconds": start - 66553, "nanos": 23000000},
                                "dispatch_start": {"seconds": start}, "dispatch_end": {"seconds": start + hours * 3600},
                                "dispatch_status": 2, "dispatch_type": 5,
                                "note": "Free text From The Utility",
                                "ref": "0f8e2c4a-1b3d-4e5f-9a7b-6c5d4e3f2a1c"}],
            }],
        }],
        "partners": [{"name": "Some Installer Pty Ltd"}, {"name": "Example Power"}],
    }


async def test_diagnostics_vpp_programs_keep_only_codes_times_and_numbers(hass: HomeAssistant,
                                                                         fake_powerwall) -> None:
    FakePowerwall.programs = _enrolled()
    entry = await _setup(hass, {**V1R, **ACCOUNT})
    answer = (await async_get_config_entry_diagnostics(hass, entry))["vpp_programs"]["owner_api"]
    program, sent = answer["programs"][0], _enrolled()["programs"][0]
    # Ids (a UUID is one under any field name: shaggyblue, rc2), names, links, text.
    for key in ("program_id", "program_name", "enrollment_application_id", "program_verbiage",
                "active_watch_event_id"):
        assert program[key] == REDACTED
    assert "example" not in str(answer).lower() and "A1B2C3" not in str(answer) and "0f8e2c4a" not in str(answer)
    assert answer["partners"] == [{"name": REDACTED}, {"name": REDACTED}]
    for key in ("program_type", "program_sub_type", "participation_state", "event_dispatch_state",
                "event_dispatch_priority", "program_options", "active_watch_event_opted_in"):
        assert program[key] == sent[key]
    event, sent_event = program["events"][0], sent["events"][0]
    dispatch = event.pop("dispatches")[0]
    assert event == {**{k: v for k, v in sent_event.items() if k != "dispatches"}, "watch_event_id": REDACTED}
    assert dispatch == {**sent_event["dispatches"][0], "watch_event_id": REDACTED, "dispatch_uuid": REDACTED,
                        "note": REDACTED, "ref": REDACTED}


async def test_diagnostics_vpp_programs_refused_and_through_the_fleet_api(hass: HomeAssistant, fake_powerwall,
                                                                         fleet) -> None:
    entry = await _setup(hass, {**V1R, **ACCOUNT})
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert "404" in diagnostics["vpp_programs"]["owner_api"]["error"]
    await hass.config_entries.async_unload(entry.entry_id)

    fleet.programs = {"programs": [], "partners": []}
    with patch.object(FakePowerwall, "_site_power", _live):
        cloud_only = await _setup_fleet(hass, {"connection_mode": "cloud", "scan_interval": 30, **TESLEMETRY})
    diagnostics = await async_get_config_entry_diagnostics(hass, cloud_only)
    assert diagnostics["vpp_programs"] == {"tesla_fleet": {"programs": [], "partners": []}}
    assert any(path.endswith("/programs") for _method, path, _body in fleet.calls)


async def test_no_cloud_backup_no_vpp_programs(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, WIFI)
    await _refresh(hass, entry)
    assert "vpp_programs" not in await async_get_config_entry_diagnostics(hass, entry)


def _at(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def test_vpp_status_follows_the_dispatch_state_not_the_window() -> None:
    assert vpp_status({"programs": [], "partners": []}, _at("2026-12-18T00:00")) is None
    assert vpp_status(None, _at("2026-12-18T00:00")) is None
    # Scheduled, the hold running since the dispatch time.
    status = vpp_status(_enrolled(), _at("2026-12-18T02:24"))
    assert status == {"event_active": False, "dispatch_state": "not_active", "participation_state": "participating",
                      "program_type": "voluntary_participation_vpp", "priority": "storm_watch",
                      "event": {"start": _at("2026-12-18T14:00"), "end": _at("2026-12-18T16:00"),
                                "hold_start": _at("2026-12-17T19:30:47"), "opted_in": True}}
    # Running.
    assert vpp_status(_enrolled("active"), _at("2026-12-18T14:03"))["event_active"] is True
    # Ended early: Tesla says not_active inside the window, then drops the event.
    assert vpp_status(_enrolled(), _at("2026-12-18T14:55"))["event_active"] is False
    ended = _enrolled()
    ended["programs"][0]["events"] = []
    assert vpp_status(ended, _at("2026-12-18T15:32"))["event"] is None
    # An event that has ended isn't the next one.
    assert vpp_status(_enrolled(), _at("2026-12-18T16:00"))["event"] is None
    # Not a list of objects: skipped.
    odd = _enrolled()
    odd["programs"][0]["events"].insert(0, "soon")
    odd["programs"].append("other")
    assert vpp_status(odd, _at("2026-12-18T02:24"))["event"]["start"] == _at("2026-12-18T14:00")


def test_vpp_times_as_tesla_sends_them() -> None:
    assert vpp_time({"seconds": EVENT_START, "nanos": 5}) == _at("2026-12-18T14:00")
    assert vpp_time(EVENT_START) == _at("2026-12-18T14:00")
    assert vpp_time("2026-12-18T09:00:00-05:00") == _at("2026-12-18T14:00")
    for value in (None, True, "2026-12-18T09:00:00", "soon", {"nanos": 1}, 1e20):
        assert vpp_time(value) is None


async def test_vpp_entities_through_an_event(hass: HomeAssistant, fake_powerwall, freezer) -> None:
    freezer.move_to(_at("2026-12-18T02:24"))
    FakePowerwall.programs = _enrolled()
    entry = await _setup(hass, {**V1R, **ACCOUNT})
    active, event = _eid(hass, "binary_sensor", "vpp_event_active"), _eid(hass, "sensor", "vpp_event")
    assert hass.states.get(active).state == "off"
    assert hass.states.get(active).attributes["event_dispatch_state"] == "not_active"
    state = hass.states.get(event)
    assert state.state == "2026-12-18T14:00:00+00:00"
    assert state.attributes["end"] == "2026-12-18T16:00:00+00:00"
    assert state.attributes["hold_start"] == "2026-12-17T19:30:47+00:00"
    assert state.attributes["opted_in"] is True

    coordinator = entry.runtime_data.coordinator
    owner = next(b for b in coordinator.backends if b.name == "owner_api")

    def reads() -> int:
        return sum(request.endswith("/programs") for request in FakePowerwall.cloud_requests)

    def read_ago(minutes: float) -> None:
        # The read runs in an executor thread, where freezegun leaves the
        # monotonic clock alone: age the last read instead.
        owner.vpp = (owner.vpp[0] - minutes * 60, owner.vpp[1])

    async def step(minutes: float) -> None:
        freezer.tick(timedelta(minutes=minutes))
        read_ago(minutes)
        await _refresh(hass, entry)

    # A program listed for the site: every 5 minutes, also far from an event
    # (one can come with 30 seconds' notice).
    before = reads()
    await step(3)
    assert reads() == before
    await step(3)
    assert reads() == before + 1
    freezer.move_to(_at("2026-12-18T14:01"))
    FakePowerwall.programs = _enrolled("active")
    await step(5)
    assert hass.states.get(active).state == "on"
    # Tesla drops the event while it still reports it active: it stays shown.
    no_events = {**_enrolled(), "programs": [{**_enrolled("active")["programs"][0], "events": []}]}
    FakePowerwall.programs = no_events
    await step(5)
    assert hass.states.get(active).state == "on"
    assert hass.states.get(event).state == "2026-12-18T14:00:00+00:00"
    # Then it ends: off within 5 minutes.
    ended = {**no_events["programs"][0], "event_dispatch_state": "not_active"}
    FakePowerwall.programs = {**no_events, "programs": [ended]}
    await step(5)
    assert hass.states.get(active).state == "off"
    assert hass.states.get(event).state == "unknown"
    # The cloud doesn't answer: the last answer stays.
    FakePowerwall.programs = None
    await step(31)
    assert hass.states.get(active).state == "off"
    assert hass.states.get(active).attributes["participation_state"] == "participating"


async def test_vpp_entities_go_with_the_cloud_backup(hass: HomeAssistant, fake_powerwall) -> None:
    """2.13.0: without a cloud backup the VPP entities, and the site's
    cloud-reported states, are removed like Storm Watch, not left unavailable."""
    FakePowerwall.programs = _enrolled()
    entry = await _setup(hass, {**V1R, **ACCOUNT})
    # Reported by Tesla on an earlier load.
    seen = (("binary_sensor", "backup_capable"), ("binary_sensor", "permission_to_operate"),
            ("sensor", "vpp_backup_reserve"))
    for platform, key in seen:
        er.async_get(hass).async_get_or_create(platform, DOMAIN, f"{DIN}_{key}", config_entry=entry)
    cloud = (*seen, ("binary_sensor", "vpp_event_active"), ("sensor", "vpp_event"))
    assert all(_eid(hass, platform, key) for platform, key in cloud)

    hass.config_entries.async_update_entry(entry, options={"cloud_backends": "none"})
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert not entry.runtime_data.coordinator.cloud_enabled
    assert not any(_eid(hass, platform, key) for platform, key in cloud)
    assert _eid(hass, "sensor", "battery_level")  # the local entities stay


async def test_no_vpp_program_no_entities(hass: HomeAssistant, fake_powerwall, fleet) -> None:
    FakePowerwall.programs = {"programs": [], "partners": []}
    entry = await _setup(hass, {**V1R, **ACCOUNT})
    await _refresh(hass, entry)
    assert _eid(hass, "binary_sensor", "vpp_event_active") is None
    assert _eid(hass, "sensor", "vpp_event") is None
    # No program: read every 30 minutes only.
    owner = next(b for b in entry.runtime_data.coordinator.backends if b.name == "owner_api")
    asked = sum(request.endswith("/programs") for request in FakePowerwall.cloud_requests)
    owner.vpp = (owner.vpp[0] - 600, owner.vpp[1])
    await _refresh(hass, entry)
    assert sum(request.endswith("/programs") for request in FakePowerwall.cloud_requests) == asked
    owner.vpp = (owner.vpp[0] - 1200, owner.vpp[1])
    await _refresh(hass, entry)
    assert sum(request.endswith("/programs") for request in FakePowerwall.cloud_requests) == asked + 1


async def test_vpp_endpoint_missing_is_not_asked_again(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, {**V1R, **ACCOUNT})  # programs None: HTTP 404
    asked = sum(request.endswith("/programs") for request in FakePowerwall.cloud_requests)
    assert asked == 1
    owner = next(b for b in entry.runtime_data.coordinator.backends if b.name == "owner_api")
    assert owner.vpp_unsupported
    owner.vpp = (owner.vpp[0] - 7200, None)
    await _refresh(hass, entry)
    assert sum(request.endswith("/programs") for request in FakePowerwall.cloud_requests) == asked
    assert _eid(hass, "binary_sensor", "vpp_event_active") is None


async def test_vpp_through_the_fleet_api_cloud_only(hass: HomeAssistant, fake_powerwall, fleet, freezer) -> None:
    freezer.move_to(_at("2026-12-18T14:03"))
    fleet.programs = _enrolled("active")
    with patch.object(FakePowerwall, "_site_power", _live):
        await _setup_fleet(hass, {"connection_mode": "cloud", "scan_interval": 30, **TESLEMETRY})
    assert hass.states.get(_eid(hass, "binary_sensor", "vpp_event_active")).state == "on"


def _program_reads() -> int:
    return sum(request.endswith("/programs") for request in FakePowerwall.cloud_requests)


async def _later(hass: HomeAssistant, freezer, seconds: float) -> None:
    # Timers run their jobs, and the polls, in the background.
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_vpp_read_again_at_a_listed_events_start_and_end(hass: HomeAssistant, fake_powerwall,
                                                              freezer) -> None:
    """2.13.0 (#62): the start and end of an event Tesla lists ahead are
    known, so its answer is read right after each, not up to 5 minutes later."""
    freezer.move_to(_at("2026-12-18T13:59"))
    FakePowerwall.programs = _enrolled()
    entry = await _setup(hass, {**V1R, **ACCOUNT})
    active, event = _eid(hass, "binary_sensor", "vpp_event_active"), _eid(hass, "sensor", "vpp_event")
    assert hass.states.get(active).state == "off"
    reads = _program_reads()

    # Nothing extra before the start.
    await _later(hass, freezer, 58)
    assert _program_reads() == reads
    # A few seconds after it: read, and Tesla reports the event running.
    FakePowerwall.programs = _enrolled("active")
    await _later(hass, freezer, 8)
    assert _program_reads() == reads + 1
    assert hass.states.get(active).state == "on"
    # Once is enough.
    await _later(hass, freezer, 240)
    assert _program_reads() == reads + 1

    # The end: Tesla still reports it running at first, so the sensor stays
    # on, and it is asked again a little later.
    freezer.move_to(_at("2026-12-18T16:00:05"))
    await _later(hass, freezer, 1)
    assert _program_reads() == reads + 2
    assert hass.states.get(active).state == "on"
    assert hass.states.get(event).state == "2026-12-18T14:00:00+00:00"
    await _later(hass, freezer, 20)
    assert _program_reads() == reads + 2
    FakePowerwall.programs = _enrolled()
    await _later(hass, freezer, 11)
    assert _program_reads() == reads + 3
    assert hass.states.get(active).state == "off"
    assert hass.states.get(event).state == "unknown"
    await _later(hass, freezer, 400)
    assert _program_reads() == reads + 3
    assert entry.runtime_data.coordinator._vpp_edge is None


async def test_vpp_reads_at_an_events_start_are_bounded(hass: HomeAssistant, fake_powerwall, freezer) -> None:
    """Tesla never reports the event running (it may not start one, #62):
    four reads after the start, then the regular ones again."""
    freezer.move_to(_at("2026-12-18T13:59"))
    FakePowerwall.programs = _enrolled()
    entry = await _setup(hass, {**V1R, **ACCOUNT})
    reads = _program_reads()
    for wait, asked in ((66, 1), (30, 2), (60, 3), (120, 4), (120, 4), (240, 4)):
        await _later(hass, freezer, wait)
        assert _program_reads() == reads + asked, wait
    assert hass.states.get(_eid(hass, "binary_sensor", "vpp_event_active")).state == "off"
    # The end is next.
    coordinator = entry.runtime_data.coordinator
    assert coordinator._vpp_edge == (_at("2026-12-18T16:00"), False)

    # Tesla moves the event: so does the read. Then drops it: no read is left.
    owner = next(b for b in coordinator.backends if b.name == "owner_api")
    FakePowerwall.programs = _enrolled(start=EVENT_START + 3600)
    owner.vpp = (owner.vpp[0] - 300, owner.vpp[1])
    await _refresh(hass, entry)
    assert coordinator._vpp_edge == (_at("2026-12-18T15:00"), True)
    FakePowerwall.programs = {**_enrolled(), "programs": [{**_enrolled()["programs"][0], "events": []}]}
    owner.vpp = (owner.vpp[0] - 300, owner.vpp[1])
    await _refresh(hass, entry)
    assert coordinator._vpp_edge is None and coordinator._vpp_edge_unsub is None


async def test_vpp_read_at_the_start_waits_for_a_poll_that_works(hass: HomeAssistant, fake_powerwall,
                                                                freezer) -> None:
    """A regular poll between the start and its read leaves the read alone,
    and unloading the entry takes the read with it."""
    freezer.move_to(_at("2026-12-18T13:59:58"))
    FakePowerwall.programs = _enrolled()
    entry = await _setup(hass, {**V1R, **ACCOUNT})
    coordinator = entry.runtime_data.coordinator
    reads = _program_reads()
    freezer.tick(timedelta(seconds=3))
    await _refresh(hass, entry)
    assert _program_reads() == reads
    assert coordinator._vpp_edge == (_at("2026-12-18T14:00"), True)
    assert coordinator._vpp_edge_unsub is not None
    await hass.config_entries.async_unload(entry.entry_id)
    assert coordinator._vpp_edge_unsub is None


def test_vpp_edge() -> None:
    status = vpp_status(_enrolled(), _at("2026-12-18T02:24"))
    assert vpp_edge(status, _at("2026-12-18T02:24")) == (_at("2026-12-18T14:00"), True)
    assert vpp_edge(status, _at("2026-12-18T14:00")) == (_at("2026-12-18T16:00"), False)
    assert vpp_edge(status, _at("2026-12-18T16:00")) is None
    assert vpp_edge({**status, "event": None}, _at("2026-12-18T02:24")) is None
    assert vpp_edge(None, _at("2026-12-18T02:24")) is None
