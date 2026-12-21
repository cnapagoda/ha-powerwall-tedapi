"""Per-phase readings from the gateway's vitals.

Where the gateway reports them (it depends on the model: a Backup Gateway's
sync board and its meters do; a Powerwall 3 on its own may not), vitals carry:

- ISLAND_VL{1,2,3}N_Main / _Load: the voltage of each phase on the grid side
  and on the home side of the gateway's contactor;
- ISLAND_FreqL{1,2,3}_Main / _Load: the frequency of each phase on those two
  sides;
- METER_{X,Y,Z}_CT{A,B,C}_I / _InstRealPower / _InstReactivePower: the current
  (A), real power (W) and reactive power (var) at each current transformer of
  the gateway's meters. Which circuit a meter measures (grid, solar, ...) is
  set at installation, so the meters keep Tesla's letters here.

Nothing is assumed about which block of vitals carries a signal: every block
is searched, and the first number found for a signal wins.

No Home Assistant imports: the extraction is tested on its own.
"""
from __future__ import annotations

from typing import Any, TypeGuard

PHASES = ("1", "2", "3")
METERS = ("X", "Y", "Z")
CTS = ("A", "B", "C")
# What each current transformer reports: our name -> the signal's ending.
CT_SIGNALS = {"power": "InstRealPower", "current": "I", "reactive_power": "InstReactivePower"}

# A phase that isn't wired reads 0 V (or a few volts of noise); a current
# transformer that isn't fitted reads 0. Only what is in use gets sensors.
IN_USE_VOLTS = 20.0
# A phase without voltage reads 0 Hz.
IN_USE_HERTZ = 1.0
# Our name for a side of the gateway's contactor -> the signal's ending.
SIDES = {"grid": "Main", "home": "Load"}
IN_USE_AMPS = 0.05
IN_USE_WATTS = 1.0


def _number(value: Any) -> TypeGuard[float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _find(vitals: dict[str, Any], signal: str) -> float | None:
    for block in vitals.values():
        if isinstance(block, dict) and _number(block.get(signal)):
            return float(block[signal])
    return None


def extract(vitals: dict[str, Any] | None) -> dict[str, Any]:
    """{"grid_voltage": {"1": V, ...}, "home_voltage": {...},
    "meters": {"X": {"A": {"power": W, "current": A, "reactive_power": var}}}}
    with only the signals the gateway reports a number for."""
    result: dict[str, Any] = {"grid_voltage": {}, "home_voltage": {}, "meters": {}}
    if not isinstance(vitals, dict):
        return result
    for phase in PHASES:
        for key, side in (("grid_voltage", "Main"), ("home_voltage", "Load")):
            value = _find(vitals, f"ISLAND_VL{phase}N_{side}")
            if value is not None:
                result[key][phase] = round(value, 1)
    for meter in METERS:
        for ct in CTS:
            values = {name: _find(vitals, f"METER_{meter}_CT{ct}_{ending}") for name, ending in CT_SIGNALS.items()}
            values = {name: round(value, 2) for name, value in values.items() if value is not None}
            if values:
                result["meters"].setdefault(meter, {})[ct] = values
    return result


def frequency(vitals: dict[str, Any] | None, side: str) -> float | None:
    """The frequency (Hz) on the grid side ("grid") or the home side ("home")
    of the gateway's contactor: that of the first phase with one, 0.0 when
    every phase reads 0 (the grid side during an outage), None when the
    gateway doesn't report it."""
    if not isinstance(vitals, dict):
        return None
    values = [value for phase in PHASES
              if (value := _find(vitals, f"ISLAND_FreqL{phase}_{SIDES[side]}")) is not None]
    live = [value for value in values if value >= IN_USE_HERTZ]
    return round(live[0], 2) if live else (0.0 if values else None)


def voltage_in_use(value: Any) -> bool:
    return _number(value) and abs(value) >= IN_USE_VOLTS


def grid_phases(found: dict[str, Any] | None) -> int:
    """How many grid phases carry voltage, from extract()'s result."""
    volts = (found or {}).get("grid_voltage") or {}
    return sum(1 for value in volts.values() if voltage_in_use(value))


def ct_in_use(values: dict[str, Any]) -> bool:
    """Whether a current transformer measures anything now."""
    current, power = values.get("current"), values.get("power")
    return bool((_number(current) and abs(current) >= IN_USE_AMPS) or (_number(power) and abs(power) >= IN_USE_WATTS))
