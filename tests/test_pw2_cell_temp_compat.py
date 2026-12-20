"""Test the released aiopytedapi vitals against the integration's sensors."""

from aiopytedapi.queries import QueryRole, get_query
from aiopytedapi.vitals import build_vitals

from custom_components.tesla_tedapi.coordinator import _extract_packs
from custom_components.tesla_tedapi.sensor import _pack_cell_temp_sensors


def test_cell_temperature_library_to_sensor_path():
    assert "POD_MinCellTemp" in get_query(QueryRole.DEVICE_CONTROLLER_FULL).variables
    assert "POD_MaxCellTemp" in get_query(QueryRole.DEVICE_CONTROLLER_FULL).variables

    part = "3012170-05-C"
    modules = []
    for package, module, minimum, maximum in (
        ("PACKAGE_A", "MODULE_A", 18.5, 34.2),
        ("PACKAGE_B", "MODULE_B", 0, 28.1),
    ):
        modules.extend([
            {"serialNumber": package, "signals": [{"name": "THC_AmbientTemp", "value": 22}]},
            {"serialNumber": module, "signals": [{"name": "PINV_HeatsinkTemp", "value": 36}]},
            {"serialNumber": module, "signals": [
                {"name": "POD_MinCellTemp", "value": minimum},
                {"name": "POD_MaxCellTemp", "value": maximum},
            ]},
        ])
    controller = {
        "components": {"msa": modules},
        "esCan": {"bus": {
            "THC": [{"packageSerialNumber": serial, "packagePartNumber": part}
                    for serial in ("PACKAGE_A", "PACKAGE_B")],
            "POD": [{}, {}],
            "PINV": [{}, {}],
        }},
    }
    vitals = build_vitals(controller, {"vin": "GATEWAY"})
    assert vitals is not None
    packs = _extract_packs(vitals)
    for serial, minimum, maximum in (("PACKAGE_A", 18.5, 34.2), ("PACKAGE_B", 0, 28.1)):
        descriptions = _pack_cell_temp_sensors(serial, "Battery")
        assert [description.value_fn({"packs": packs}) for description in descriptions] == [minimum, maximum]
