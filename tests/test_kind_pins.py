"""Pins of what each kind of unit polls and sends, recorded on the old code.

These tests hold the refactor of the device kinds into feature components to
the behaviour it started from. Each one drives a real bind against a fake
unit, and compares two things with values that were recorded on master
`652904e`, before the refactor:

- the ordered poll columns of each kind of unit;
- the commands one user action sends, in wire order, and what the device
  reads back after it.

The order matters. A push sends the mode and the temperature first and power
and the beeper last, and the other values in the order they were set. So a
change in the order of the cross-feature rules shows up for those values.

Every device call goes through `act` and `snapshot`, so a change of the
device API only changes those helpers, not the expected values.

Other pins that this refactor relies on live elsewhere: the empty status that
does not prune (test_device.py, test_a_unit_that_answers_an_empty_status_is_not_pruned),
the VRF hold (test_device.py, test_a_stale_read_after_a_command_keeps_the_sent_value
and test_a_unit_that_is_not_behind_a_gateway_is_never_held), and the Quiet
fallback that a sub-unit and a unit in Energy Saving do not get (test_device.py,
test_a_sub_unit_gets_no_quiet_fallback and
test_no_quiet_fallback_while_energy_saving_is_on).
"""

# pylint: disable=redefined-outer-name
# A test takes a fixture as an argument with the same name. That is the
# pytest pattern, not shadowing.

from collections.abc import AsyncIterator, Callable
from enum import Enum
from typing import Any

from aiogree.api import (
    FanSpeed,
    GreeProp,
    HumidityControlMode,
    OperationMode,
    SleepMode,
    TemperatureUnits,
)
from aiogree.device import GreeDevice
from aiogree.features import Feature
from aiogree.features.comfort import EnergySaving, Sleep, SmartHeat
from aiogree.features.fan import Fan, Quiet, Turbo
from aiogree.features.humidity import HumidityControl
from aiogree.features.mode import Mode
from aiogree.features.on_off import Light, XFan
from aiogree.features.power import Power
from aiogree.features.temperature import TargetTemperature, TemperatureUnit
from aiogree.transport_udp import GreeUdpTransport
import pytest

from .fakes.device import FakeGreeDevice
from .fakes.vrf import FakeVrfGateway
from .fakes.zone import FakeZoneController

# A standalone unit with a value for every column a pin depends on. A column
# the fake has no value for is answered with 0, so it is kept too.
AC_VALUES: dict[str, Any] = {
    "Pow": 1,
    "Mod": 1,
    "WdSpd": 0,
    "SwingLfRig": 0,
    "SwUpDn": 0,
    "SetTem": 21,
    "TemRec": 0,
    "Add0.5": 0,
    "Add0.1": 0,
    "TemUn": 0,
    "Quiet": 0,
    "Tur": 0,
    "Blo": 0,
    "Lig": 1,
    "SlpMod": 0,
    "SwhSlp": 0,
    "StHt": 0,
    "SvSt": 0,
    "Dmod": 15,
    "Dwet": 6,
    "TemSen": 61,
    "TemsSenOut": 52,
    "DwatSen": 55,
}

ALL_BUT_QUIET = [prop for prop in GreeProp if prop is not GreeProp.FEAT_QUIET_MODE]
ALL_BUT_ENERGY_SAVING = [
    prop for prop in GreeProp if prop is not GreeProp.FEAT_ENERGY_SAVING
]

Action = Callable[[GreeDevice], None]


#
# Helpers. Only these touch the device API.
#


async def bind_unit(
    fake: FakeGreeDevice,
    mac: str,
    capabilities: list[GreeProp] | None = None,
) -> tuple[GreeDevice, GreeUdpTransport]:
    """Bind the unit with this MAC behind the fake, with these capabilities."""
    transport = GreeUdpTransport(fake.host, fake.port, max_retries=1, timeout=0.3)
    device = GreeDevice(name="Pinned", mac_addr=mac, capabilities=capabilities)
    await device.bind_with_transport(
        local_controller_mac=fake.mac, local_transport=transport
    )
    return device, transport


def unit_values(fake: FakeGreeDevice, device: GreeDevice) -> dict[str, Any]:
    """Return the values the fake answers for this device."""
    if isinstance(fake, FakeZoneController):
        return fake.units[device.mac_address]
    return fake.values


async def prepare(
    fake: FakeGreeDevice, device: GreeDevice, values: dict[str, Any]
) -> None:
    """Give the fake these values and let the device read them."""
    unit_values(fake, device).update(values)
    await device.fetch_device_status()


async def poll_columns(fake: FakeGreeDevice, device: GreeDevice) -> list[str]:
    """Return the columns of one poll, in the order they went over the wire."""
    fake.reset_record()
    await device.fetch_device_status()
    return [
        col for pack in fake.packs if pack.get("t") == "status" for col in pack["cols"]
    ]


async def act(
    fake: FakeGreeDevice, device: GreeDevice, action: Action
) -> list[dict[str, Any]]:
    """Run one user action and push it. Return every command on the wire."""
    fake.reset_record()
    action(device)
    await device.push_device_status()
    return [
        {"opt": pack["opt"], "p": pack["p"], "sub": pack.get("sub")}
        for pack in fake.packs
        if pack.get("t") == "cmd"
    ]


def _plain(value: Any) -> Any:
    """Return a value that compares the same before and after the refactor."""
    if isinstance(value, Enum):
        return value.name
    return value


def _read(device: GreeDevice, kind: type[Feature], name: str, default: Any) -> Any:
    """Read one value of a feature, or the default of a missing value.

    A feature without a value is one the unit did not answer or the user did
    not configure. The old device properties gave these defaults for it, so
    the pins compare the same.
    """
    feature = device.features.get(kind)
    value = None if feature is None else getattr(feature, name)
    return default if value is None else value


def snapshot(device: GreeDevice) -> dict[str, Any]:
    """Return what the device reads, the way the entities read it."""
    return {
        key: _plain(value)
        for key, value in {
            "power": _read(device, Power, "value", False),
            "mode": _read(device, Mode, "value", OperationMode.auto),
            "fan_speed": _read(device, Fan, "value", FanSpeed.auto),
            "turbo": _read(device, Turbo, "value", False),
            "quiet": _read(device, Quiet, "value", False),
            "sleep": _read(device, Sleep, "value", SleepMode.disabled),
            "smart_heat": _read(device, SmartHeat, "value", False),
            "energy_saving": _read(device, EnergySaving, "value", False),
            "humidity_control": _read(
                device, HumidityControl, "value", HumidityControlMode.disabled
            ),
            "humidity_target": _read(device, HumidityControl, "target", 15),
            "x_fan": _read(device, XFan, "value", False),
            "light": _read(device, Light, "value", False),
            "target_temperature": _read(device, TargetTemperature, "value", None),
            "temperature_unit": _read(
                device, TemperatureUnit, "value", TemperatureUnits.C
            ),
        }.items()
    }


#
# Actions
#


def set_target_dry_with_target(device: GreeDevice) -> None:
    """Turn target dry on and set a target in the same command."""
    device.features[HumidityControl].set(HumidityControlMode.target_dry)
    device.features[HumidityControl].set_target(50)


def set_half_degree(device: GreeDevice) -> None:
    """Set a half degree with the half degree option on."""
    device.features[TargetTemperature].set_half_degrees(True)
    device.features[TargetTemperature].set(22.5)


def set_whole_degree(device: GreeDevice) -> None:
    """Set a whole degree with the half degree option on."""
    device.features[TargetTemperature].set_half_degrees(True)
    device.features[TargetTemperature].set(23)


def turbo_then_fan_speed(device: GreeDevice) -> None:
    """Turn turbo on, then pick a fan speed before the push."""
    device.features[Turbo].set(True)
    device.features[Fan].set(FanSpeed.medium)


#
# Expected values, recorded on master 652904e
#

EXPECTED_POLL: dict[str, list[str]] = {
    "ac": [
        "Pow",
        "Mod",
        "WdSpd",
        "SwingLfRig",
        "SwUpDn",
        "SetTem",
        "TemRec",
        "Add0.5",
        "Add0.1",
        "TemUn",
        "Quiet",
        "Tur",
        "Air",
        "Blo",
        "Health",
        "UvcControl",
        "SlpMod",
        "SwhSlp",
        "Lig",
        "StHt",
        "SvSt",
        "AntiDirectBlow",
        "LigSen",
        "Dmod",
        "Dwet",
        "AssHt",
        "TemSen",
        "TemsSenOut",
        "DwatSen",
        "FaultDisplay",
        "CompressorFqy",
    ],
    "ac_without_quiet": [
        "Pow",
        "Mod",
        "WdSpd",
        "SwingLfRig",
        "SwUpDn",
        "SetTem",
        "TemRec",
        "Add0.5",
        "Add0.1",
        "TemUn",
        "Tur",
        "Air",
        "Blo",
        "Health",
        "UvcControl",
        "SlpMod",
        "SwhSlp",
        "Lig",
        "StHt",
        "SvSt",
        "AntiDirectBlow",
        "LigSen",
        "Dmod",
        "Dwet",
        "AssHt",
        "TemSen",
        "TemsSenOut",
        "DwatSen",
        "FaultDisplay",
        "CompressorFqy",
    ],
    "vrf_unit": [
        "Pow",
        "Mod",
        "WdSpd",
        "SwingLfRig",
        "SwUpDn",
        "SetTem",
        "TemRec",
        "Add0.5",
        "Add0.1",
        "TemUn",
        "Quiet",
        "Tur",
        "Air",
        "Blo",
        "Health",
        "UvcControl",
        "SlpMod",
        "SwhSlp",
        "Lig",
        "StHt",
        "SvSt",
        "AntiDirectBlow",
        "LigSen",
        "Dmod",
        "Dwet",
        "AssHt",
        "TemSen",
        "TemsSenOut",
        "DwatSen",
        "FaultDisplay",
        "CompressorFqy",
    ],
    # With Quiet, X-Fan and energy saving with its limits, which the ducted
    # unit has in its own columns
    "ducted": [
        "Pow",
        "Mod",
        "WdSpd",
        "TemUnit",
        "Quier",
        "Dry",
        "EnSvSt",
        "CoolSvStTemMin",
        "CSvStTemMinFlg",
        "HeatSvStTemMax",
        "HSvStTemMaxFlg",
    ],
    "zone": ["Pow", "Mod", "WdSpd", "StTem", "StFahFlg", "TemUnit"],
}

EXPECTED_ACTIONS: dict[str, dict[str, Any]] = {
    "power_off": {
        "sent": [
            {
                "opt": ["Pow", "Buzzer_ON_OFF", "BuzzerCtrl"],
                "p": [0, 1, 0],
                "sub": "a1b2c3d4e5f6",
            }
        ],
        "read": {
            "power": False,
            "mode": "cool",
            "fan_speed": "auto",
            "turbo": False,
            "quiet": False,
            "sleep": "disabled",
            "smart_heat": False,
            "energy_saving": False,
            "humidity_control": "disabled",
            "humidity_target": 45,
            "x_fan": False,
            "light": True,
            "target_temperature": 21.0,
            "temperature_unit": "C",
        },
    },
    "fan_speed_ends_energy_saving": {
        "sent": [
            {
                "opt": ["SvSt", "WdSpd", "Buzzer_ON_OFF", "BuzzerCtrl"],
                "p": [0, 1, 1, 0],
                "sub": "a1b2c3d4e5f6",
            }
        ],
        "read": {
            "power": True,
            "mode": "cool",
            "fan_speed": "low",
            "turbo": False,
            "quiet": False,
            "sleep": "disabled",
            "smart_heat": False,
            "energy_saving": False,
            "humidity_control": "disabled",
            "humidity_target": 45,
            "x_fan": False,
            "light": True,
            "target_temperature": 21.0,
            "temperature_unit": "C",
        },
    },
    "fan_speed_ends_smart_heat": {
        "sent": [
            {
                "opt": ["StHt", "WdSpd", "Buzzer_ON_OFF", "BuzzerCtrl"],
                "p": [0, 1, 1, 0],
                "sub": "a1b2c3d4e5f6",
            }
        ],
        "read": {
            "power": True,
            "mode": "heat",
            "fan_speed": "low",
            "turbo": False,
            "quiet": False,
            "sleep": "disabled",
            "smart_heat": False,
            "energy_saving": False,
            "humidity_control": "disabled",
            "humidity_target": 45,
            "x_fan": False,
            "light": True,
            "target_temperature": 21.0,
            "temperature_unit": "C",
        },
    },
    "fan_auto_keeps_energy_saving": {
        "sent": [
            {
                "opt": ["WdSpd", "Buzzer_ON_OFF", "BuzzerCtrl"],
                "p": [0, 1, 0],
                "sub": "a1b2c3d4e5f6",
            }
        ],
        "read": {
            "power": True,
            "mode": "cool",
            "fan_speed": "auto",
            "turbo": False,
            "quiet": False,
            "sleep": "disabled",
            "smart_heat": False,
            "energy_saving": True,
            "humidity_control": "disabled",
            "humidity_target": 45,
            "x_fan": False,
            "light": True,
            "target_temperature": 21.0,
            "temperature_unit": "C",
        },
    },
    "mode_change_ends_energy_saving": {
        "sent": [
            {
                "opt": ["Mod", "SvSt", "Buzzer_ON_OFF", "BuzzerCtrl"],
                "p": [2, 0, 1, 0],
                "sub": "a1b2c3d4e5f6",
            }
        ],
        "read": {
            "power": True,
            "mode": "dry",
            "fan_speed": "auto",
            "turbo": False,
            "quiet": False,
            "sleep": "disabled",
            "smart_heat": False,
            "energy_saving": False,
            "humidity_control": "disabled",
            "humidity_target": 45,
            "x_fan": False,
            "light": True,
            "target_temperature": 21.0,
            "temperature_unit": "C",
        },
    },
    "mode_change_ends_smart_heat": {
        "sent": [
            {
                "opt": ["Mod", "StHt", "Buzzer_ON_OFF", "BuzzerCtrl"],
                "p": [1, 0, 1, 0],
                "sub": "a1b2c3d4e5f6",
            }
        ],
        "read": {
            "power": True,
            "mode": "cool",
            "fan_speed": "auto",
            "turbo": False,
            "quiet": False,
            "sleep": "disabled",
            "smart_heat": False,
            "energy_saving": False,
            "humidity_control": "disabled",
            "humidity_target": 45,
            "x_fan": False,
            "light": True,
            "target_temperature": 21.0,
            "temperature_unit": "C",
        },
    },
    "mode_change_ends_humidity_control": {
        "sent": [
            {
                "opt": ["Mod", "Dmod", "Dwet", "Buzzer_ON_OFF", "BuzzerCtrl"],
                "p": [2, 15, 0, 1, 0],
                "sub": "a1b2c3d4e5f6",
            }
        ],
        "read": {
            "power": True,
            "mode": "dry",
            "fan_speed": "auto",
            "turbo": False,
            "quiet": False,
            "sleep": "disabled",
            "smart_heat": False,
            "energy_saving": False,
            "humidity_control": "disabled",
            "humidity_target": 15,
            "x_fan": False,
            "light": True,
            "target_temperature": 21.0,
            "temperature_unit": "C",
        },
    },
    "mode_change_ends_all_three": {
        "sent": [
            {
                "opt": [
                    "Mod",
                    "Dmod",
                    "Dwet",
                    "SvSt",
                    "StHt",
                    "Buzzer_ON_OFF",
                    "BuzzerCtrl",
                ],
                "p": [3, 15, 0, 0, 0, 1, 0],
                "sub": "a1b2c3d4e5f6",
            }
        ],
        "read": {
            "power": True,
            "mode": "fan",
            "fan_speed": "auto",
            "turbo": False,
            "quiet": False,
            "sleep": "disabled",
            "smart_heat": False,
            "energy_saving": False,
            "humidity_control": "disabled",
            "humidity_target": 15,
            "x_fan": False,
            "light": True,
            "target_temperature": 21.0,
            "temperature_unit": "C",
        },
    },
    "mode_change_keeps_turbo": {
        "sent": [
            {
                "opt": ["Mod", "Buzzer_ON_OFF", "BuzzerCtrl"],
                "p": [3, 1, 0],
                "sub": "a1b2c3d4e5f6",
            }
        ],
        "read": {
            "power": True,
            "mode": "fan",
            "fan_speed": "auto",
            "turbo": True,
            "quiet": False,
            "sleep": "disabled",
            "smart_heat": False,
            "energy_saving": False,
            "humidity_control": "disabled",
            "humidity_target": 45,
            "x_fan": False,
            "light": True,
            "target_temperature": 21.0,
            "temperature_unit": "C",
        },
    },
    "sleep_ends_energy_saving": {
        "sent": [
            {
                "opt": [
                    "SvSt",
                    "StHt",
                    "SlpMod",
                    "SwhSlp",
                    "Buzzer_ON_OFF",
                    "BuzzerCtrl",
                ],
                "p": [0, 0, 1, 1, 1, 0],
                "sub": "a1b2c3d4e5f6",
            }
        ],
        "read": {
            "power": True,
            "mode": "cool",
            "fan_speed": "auto",
            "turbo": False,
            "quiet": False,
            "sleep": "normal",
            "smart_heat": False,
            "energy_saving": False,
            "humidity_control": "disabled",
            "humidity_target": 45,
            "x_fan": False,
            "light": True,
            "target_temperature": 21.0,
            "temperature_unit": "C",
        },
    },
    "smart_heat_ends_sleep_and_energy_saving": {
        "sent": [
            {
                "opt": [
                    "SlpMod",
                    "SwhSlp",
                    "SvSt",
                    "StHt",
                    "Buzzer_ON_OFF",
                    "BuzzerCtrl",
                ],
                "p": [0, 0, 0, 1, 1, 0],
                "sub": "a1b2c3d4e5f6",
            }
        ],
        "read": {
            "power": True,
            "mode": "heat",
            "fan_speed": "auto",
            "turbo": False,
            "quiet": False,
            "sleep": "disabled",
            "smart_heat": True,
            "energy_saving": False,
            "humidity_control": "disabled",
            "humidity_target": 45,
            "x_fan": False,
            "light": True,
            "target_temperature": 21.0,
            "temperature_unit": "C",
        },
    },
    "energy_saving_ends_sleep_and_smart_heat": {
        "sent": [
            {
                "opt": [
                    "SlpMod",
                    "SwhSlp",
                    "StHt",
                    "SvSt",
                    "Buzzer_ON_OFF",
                    "BuzzerCtrl",
                ],
                "p": [0, 0, 0, 1, 1, 0],
                "sub": "a1b2c3d4e5f6",
            }
        ],
        "read": {
            "power": True,
            "mode": "cool",
            "fan_speed": "auto",
            "turbo": False,
            "quiet": False,
            "sleep": "disabled",
            "smart_heat": False,
            "energy_saving": True,
            "humidity_control": "disabled",
            "humidity_target": 45,
            "x_fan": False,
            "light": True,
            "target_temperature": 21.0,
            "temperature_unit": "C",
        },
    },
    "turbo_ends_quiet": {
        "sent": [
            {
                "opt": ["Quiet", "Tur", "Buzzer_ON_OFF", "BuzzerCtrl"],
                "p": [0, 1, 1, 0],
                "sub": "a1b2c3d4e5f6",
            }
        ],
        "read": {
            "power": True,
            "mode": "cool",
            "fan_speed": "auto",
            "turbo": True,
            "quiet": False,
            "sleep": "disabled",
            "smart_heat": False,
            "energy_saving": False,
            "humidity_control": "disabled",
            "humidity_target": 45,
            "x_fan": False,
            "light": True,
            "target_temperature": 21.0,
            "temperature_unit": "C",
        },
    },
    "quiet_ends_turbo": {
        "sent": [
            {
                "opt": ["Quiet", "Tur", "Buzzer_ON_OFF", "BuzzerCtrl"],
                "p": [2, 0, 1, 0],
                "sub": "a1b2c3d4e5f6",
            }
        ],
        "read": {
            "power": True,
            "mode": "cool",
            "fan_speed": "auto",
            "turbo": False,
            "quiet": True,
            "sleep": "disabled",
            "smart_heat": False,
            "energy_saving": False,
            "humidity_control": "disabled",
            "humidity_target": 45,
            "x_fan": False,
            "light": True,
            "target_temperature": 21.0,
            "temperature_unit": "C",
        },
    },
    "turbo_off": {
        "sent": [
            {
                "opt": ["Tur", "Buzzer_ON_OFF", "BuzzerCtrl"],
                "p": [0, 1, 0],
                "sub": "a1b2c3d4e5f6",
            }
        ],
        "read": {
            "power": True,
            "mode": "cool",
            "fan_speed": "auto",
            "turbo": False,
            "quiet": False,
            "sleep": "disabled",
            "smart_heat": False,
            "energy_saving": False,
            "humidity_control": "disabled",
            "humidity_target": 45,
            "x_fan": False,
            "light": True,
            "target_temperature": 21.0,
            "temperature_unit": "C",
        },
    },
    "quiet_off": {
        "sent": [
            {
                "opt": ["Quiet", "Buzzer_ON_OFF", "BuzzerCtrl"],
                "p": [0, 1, 0],
                "sub": "a1b2c3d4e5f6",
            }
        ],
        "read": {
            "power": True,
            "mode": "cool",
            "fan_speed": "auto",
            "turbo": False,
            "quiet": False,
            "sleep": "disabled",
            "smart_heat": False,
            "energy_saving": False,
            "humidity_control": "disabled",
            "humidity_target": 45,
            "x_fan": False,
            "light": True,
            "target_temperature": 21.0,
            "temperature_unit": "C",
        },
    },
    "smart_dry": {
        "sent": [
            {
                "opt": ["Dmod", "Dwet", "Buzzer_ON_OFF", "BuzzerCtrl"],
                "p": [2, 5, 1, 0],
                "sub": "a1b2c3d4e5f6",
            }
        ],
        "read": {
            "power": True,
            "mode": "cool",
            "fan_speed": "auto",
            "turbo": False,
            "quiet": False,
            "sleep": "disabled",
            "smart_heat": False,
            "energy_saving": False,
            "humidity_control": "smart_dry",
            "humidity_target": 40,
            "x_fan": False,
            "light": True,
            "target_temperature": 21.0,
            "temperature_unit": "C",
        },
    },
    "target_dry_with_target": {
        "sent": [
            {
                "opt": ["Dmod", "Dwet", "Buzzer_ON_OFF", "BuzzerCtrl"],
                "p": [0, 7, 1, 0],
                "sub": "a1b2c3d4e5f6",
            }
        ],
        "read": {
            "power": True,
            "mode": "cool",
            "fan_speed": "auto",
            "turbo": False,
            "quiet": False,
            "sleep": "disabled",
            "smart_heat": False,
            "energy_saving": False,
            "humidity_control": "target_dry",
            "humidity_target": 50,
            "x_fan": False,
            "light": True,
            "target_temperature": 21.0,
            "temperature_unit": "C",
        },
    },
    "x_fan": {
        "sent": [
            {
                "opt": ["Blo", "Buzzer_ON_OFF", "BuzzerCtrl"],
                "p": [1, 1, 0],
                "sub": "a1b2c3d4e5f6",
            }
        ],
        "read": {
            "power": True,
            "mode": "cool",
            "fan_speed": "auto",
            "turbo": False,
            "quiet": False,
            "sleep": "disabled",
            "smart_heat": False,
            "energy_saving": False,
            "humidity_control": "disabled",
            "humidity_target": 45,
            "x_fan": True,
            "light": True,
            "target_temperature": 21.0,
            "temperature_unit": "C",
        },
    },
    "light": {
        "sent": [
            {
                "opt": ["Lig", "Buzzer_ON_OFF", "BuzzerCtrl"],
                "p": [0, 1, 0],
                "sub": "a1b2c3d4e5f6",
            }
        ],
        "read": {
            "power": True,
            "mode": "cool",
            "fan_speed": "auto",
            "turbo": False,
            "quiet": False,
            "sleep": "disabled",
            "smart_heat": False,
            "energy_saving": False,
            "humidity_control": "disabled",
            "humidity_target": 45,
            "x_fan": False,
            "light": False,
            "target_temperature": 21.0,
            "temperature_unit": "C",
        },
    },
    "half_degree": {
        "sent": [
            {
                "opt": [
                    "TemRec",
                    "SetTem",
                    "Add0.5",
                    "Add0.1",
                    "Buzzer_ON_OFF",
                    "BuzzerCtrl",
                ],
                "p": [1, 22, 1, 5, 1, 0],
                "sub": "a1b2c3d4e5f6",
            }
        ],
        "read": {
            "power": True,
            "mode": "cool",
            "fan_speed": "auto",
            "turbo": False,
            "quiet": False,
            "sleep": "disabled",
            "smart_heat": False,
            "energy_saving": False,
            "humidity_control": "disabled",
            "humidity_target": 45,
            "x_fan": False,
            "light": True,
            "target_temperature": 22.5,
            "temperature_unit": "C",
        },
    },
    "whole_degree": {
        "sent": [
            {
                "opt": [
                    "TemRec",
                    "SetTem",
                    "Add0.5",
                    "Add0.1",
                    "Buzzer_ON_OFF",
                    "BuzzerCtrl",
                ],
                "p": [0, 23, 0, 0, 1, 0],
                "sub": "a1b2c3d4e5f6",
            }
        ],
        "read": {
            "power": True,
            "mode": "cool",
            "fan_speed": "auto",
            "turbo": False,
            "quiet": False,
            "sleep": "disabled",
            "smart_heat": False,
            "energy_saving": False,
            "humidity_control": "disabled",
            "humidity_target": 45,
            "x_fan": False,
            "light": True,
            "target_temperature": 23.0,
            "temperature_unit": "C",
        },
    },
    "turbo_without_quiet_configured": {
        "sent": [
            {
                "opt": ["Tur", "Buzzer_ON_OFF", "BuzzerCtrl"],
                "p": [1, 1, 0],
                "sub": "a1b2c3d4e5f6",
            }
        ],
        "read": {
            "power": True,
            "mode": "cool",
            "fan_speed": "auto",
            "turbo": True,
            "quiet": False,
            "sleep": "disabled",
            "smart_heat": False,
            "energy_saving": False,
            "humidity_control": "disabled",
            "humidity_target": 45,
            "x_fan": False,
            "light": True,
            "target_temperature": 21.0,
            "temperature_unit": "C",
        },
    },
    "sleep_without_energy_saving_configured": {
        "sent": [
            {
                "opt": ["StHt", "SlpMod", "SwhSlp", "Buzzer_ON_OFF", "BuzzerCtrl"],
                "p": [0, 1, 1, 1, 0],
                "sub": "a1b2c3d4e5f6",
            }
        ],
        "read": {
            "power": True,
            "mode": "cool",
            "fan_speed": "auto",
            "turbo": False,
            "quiet": False,
            "sleep": "normal",
            "smart_heat": False,
            "energy_saving": False,
            "humidity_control": "disabled",
            "humidity_target": 45,
            "x_fan": False,
            "light": True,
            "target_temperature": 21.0,
            "temperature_unit": "C",
        },
    },
    "ducted_reads_its_mode": {
        "sent": [],
        "read": {
            "power": True,
            "mode": "fan",
            "fan_speed": "high",
            "turbo": False,
            "quiet": False,
            "sleep": "disabled",
            "smart_heat": False,
            "energy_saving": False,
            "humidity_control": "disabled",
            "humidity_target": 15,
            "x_fan": False,
            "light": False,
            "target_temperature": None,
            "temperature_unit": "C",
        },
    },
    # Turbo on turns Quiet off, as on other units. The ducted unit has Quiet
    # in Quier.
    "ducted_turbo_on": {
        "sent": [
            {
                "opt": ["Quier", "WdSpd", "Buzzer_ON_OFF", "BuzzerCtrl"],
                "p": [0, 6, 1, 0],
                "sub": "9424b8c0ffee00",
            }
        ],
        "read": {
            "power": True,
            "mode": "cool",
            "fan_speed": "high",
            "turbo": True,
            "quiet": False,
            "sleep": "disabled",
            "smart_heat": False,
            "energy_saving": False,
            "humidity_control": "disabled",
            "humidity_target": 15,
            "x_fan": False,
            "light": False,
            "target_temperature": None,
            "temperature_unit": "C",
        },
    },
    "ducted_turbo_off": {
        "sent": [
            {
                "opt": ["WdSpd", "Buzzer_ON_OFF", "BuzzerCtrl"],
                "p": [5, 1, 0],
                "sub": "9424b8c0ffee00",
            }
        ],
        "read": {
            "power": True,
            "mode": "cool",
            "fan_speed": "high",
            "turbo": False,
            "quiet": False,
            "sleep": "disabled",
            "smart_heat": False,
            "energy_saving": False,
            "humidity_control": "disabled",
            "humidity_target": 15,
            "x_fan": False,
            "light": False,
            "target_temperature": None,
            "temperature_unit": "C",
        },
    },
    "ducted_turbo_off_while_not_on": {
        "sent": [],
        "read": {
            "power": True,
            "mode": "cool",
            "fan_speed": "medium",
            "turbo": False,
            "quiet": False,
            "sleep": "disabled",
            "smart_heat": False,
            "energy_saving": False,
            "humidity_control": "disabled",
            "humidity_target": 15,
            "x_fan": False,
            "light": False,
            "target_temperature": None,
            "temperature_unit": "C",
        },
    },
    "ducted_fan_speed_while_turbo": {
        "sent": [
            {
                "opt": ["WdSpd", "Buzzer_ON_OFF", "BuzzerCtrl"],
                "p": [1, 1, 0],
                "sub": "9424b8c0ffee00",
            }
        ],
        "read": {
            "power": True,
            "mode": "cool",
            "fan_speed": "low",
            "turbo": False,
            "quiet": False,
            "sleep": "disabled",
            "smart_heat": False,
            "energy_saving": False,
            "humidity_control": "disabled",
            "humidity_target": 15,
            "x_fan": False,
            "light": False,
            "target_temperature": None,
            "temperature_unit": "C",
        },
    },
    "ducted_fan_mode_while_turbo": {
        "sent": [
            {
                "opt": ["Mod", "WdSpd", "Buzzer_ON_OFF", "BuzzerCtrl"],
                "p": [4, 5, 1, 0],
                "sub": "9424b8c0ffee00",
            }
        ],
        "read": {
            "power": True,
            "mode": "fan",
            "fan_speed": "high",
            "turbo": False,
            "quiet": False,
            "sleep": "disabled",
            "smart_heat": False,
            "energy_saving": False,
            "humidity_control": "disabled",
            "humidity_target": 15,
            "x_fan": False,
            "light": False,
            "target_temperature": None,
            "temperature_unit": "C",
        },
    },
    "ducted_heat_while_turbo": {
        "sent": [
            {
                "opt": ["Mod", "Buzzer_ON_OFF", "BuzzerCtrl"],
                "p": [2, 1, 0],
                "sub": "9424b8c0ffee00",
            }
        ],
        "read": {
            "power": True,
            "mode": "heat",
            "fan_speed": "high",
            "turbo": True,
            "quiet": False,
            "sleep": "disabled",
            "smart_heat": False,
            "energy_saving": False,
            "humidity_control": "disabled",
            "humidity_target": 15,
            "x_fan": False,
            "light": False,
            "target_temperature": None,
            "temperature_unit": "C",
        },
    },
    "ducted_turbo_then_fan_speed": {
        "sent": [],
        "read": {
            "power": True,
            "mode": "cool",
            "fan_speed": "medium",
            "turbo": False,
            "quiet": False,
            "sleep": "disabled",
            "smart_heat": False,
            "energy_saving": False,
            "humidity_control": "disabled",
            "humidity_target": 15,
            "x_fan": False,
            "light": False,
            "target_temperature": None,
            "temperature_unit": "C",
        },
    },
    "zone_power_off": {
        "sent": [
            {
                "opt": ["Pow", "Buzzer_ON_OFF", "BuzzerCtrl"],
                "p": [0, 1, 0],
                "sub": "9424b8c0ffee01",
            }
        ],
        "read": {
            "power": False,
            "mode": "fan",
            "fan_speed": "high",
            "turbo": False,
            "quiet": False,
            "sleep": "disabled",
            "smart_heat": False,
            "energy_saving": False,
            "humidity_control": "disabled",
            "humidity_target": 15,
            "x_fan": False,
            "light": False,
            "target_temperature": 18.0,
            "temperature_unit": "C",
        },
    },
    "zone_target": {
        "sent": [
            {
                "opt": ["StFahFlg", "StTem", "Buzzer_ON_OFF", "BuzzerCtrl"],
                "p": [0, 8, 1, 0],
                "sub": "9424b8c0ffee01",
            }
        ],
        "read": {
            "power": True,
            "mode": "fan",
            "fan_speed": "high",
            "turbo": False,
            "quiet": False,
            "sleep": "disabled",
            "smart_heat": False,
            "energy_saving": False,
            "humidity_control": "disabled",
            "humidity_target": 15,
            "x_fan": False,
            "light": False,
            "target_temperature": 24.0,
            "temperature_unit": "C",
        },
    },
}


#
# Fixtures
#


@pytest.fixture
async def ac_fake() -> AsyncIterator[FakeGreeDevice]:
    """Start a fake standalone unit."""
    fake = FakeGreeDevice()
    fake.values.update(AC_VALUES)
    await fake.start()
    try:
        yield fake
    finally:
        fake.close()


@pytest.fixture
async def vrf_fake() -> AsyncIterator[FakeVrfGateway]:
    """Start a fake VRF gateway whose indoor units answer like the AC."""
    fake = FakeVrfGateway()
    fake.values.update(AC_VALUES)
    await fake.start()
    try:
        yield fake
    finally:
        fake.close()


@pytest.fixture
async def zone_fake() -> AsyncIterator[FakeZoneController]:
    """Start a fake zone controller."""
    fake = FakeZoneController()
    await fake.start()
    try:
        yield fake
    finally:
        fake.close()


#
# Poll columns
#


@pytest.mark.parametrize(
    ("kind", "capabilities"), [("ac", None), ("ac_without_quiet", ALL_BUT_QUIET)]
)
async def test_the_poll_of_a_standalone_unit(
    ac_fake: FakeGreeDevice, kind: str, capabilities: list[GreeProp] | None
) -> None:
    """A standalone unit polls every column it answered and that is configured."""
    device, transport = await bind_unit(ac_fake, ac_fake.mac, capabilities)
    try:
        assert await poll_columns(ac_fake, device) == EXPECTED_POLL[kind]
    finally:
        await transport.disconnect()


async def test_the_poll_of_a_vrf_unit(vrf_fake: FakeVrfGateway) -> None:
    """An indoor unit behind a VRF gateway polls like a standalone unit."""
    device, transport = await bind_unit(vrf_fake, f"{vrf_fake.mac}01")
    try:
        assert await poll_columns(vrf_fake, device) == EXPECTED_POLL["vrf_unit"]
    finally:
        await transport.disconnect()


@pytest.mark.parametrize(("kind", "suffix"), [("ducted", "00"), ("zone", "01")])
async def test_the_poll_of_a_zone_controller_unit(
    zone_fake: FakeZoneController, kind: str, suffix: str
) -> None:
    """The ducted unit and a zone poll only their own columns."""
    device, transport = await bind_unit(zone_fake, f"{zone_fake.mac}{suffix}")
    try:
        assert await poll_columns(zone_fake, device) == EXPECTED_POLL[kind]
    finally:
        await transport.disconnect()


#
# Actions on a standalone unit
#

AC_ACTIONS: list[tuple[str, dict[str, Any], Action]] = [
    ("power_off", {}, lambda d: d.features[Power].set(False)),
    (
        "fan_speed_ends_energy_saving",
        {"SvSt": 1},
        lambda d: d.features[Fan].set(FanSpeed.low),
    ),
    (
        "fan_speed_ends_smart_heat",
        {"Mod": 4, "StHt": 1},
        lambda d: d.features[Fan].set(FanSpeed.low),
    ),
    (
        "fan_auto_keeps_energy_saving",
        {"SvSt": 1, "WdSpd": 1},
        lambda d: d.features[Fan].set(FanSpeed.auto),
    ),
    (
        "mode_change_ends_energy_saving",
        {"SvSt": 1},
        lambda d: d.features[Mode].set(OperationMode.dry),
    ),
    (
        "mode_change_ends_smart_heat",
        {"Mod": 4, "StHt": 1},
        lambda d: d.features[Mode].set(OperationMode.cool),
    ),
    (
        "mode_change_ends_humidity_control",
        {"Dmod": 2},
        lambda d: d.features[Mode].set(OperationMode.dry),
    ),
    (
        "mode_change_ends_all_three",
        {"Mod": 1, "SvSt": 1, "StHt": 1, "Dmod": 2},
        lambda d: d.features[Mode].set(OperationMode.fan),
    ),
    (
        "mode_change_keeps_turbo",
        {"Tur": 1},
        lambda d: d.features[Mode].set(OperationMode.fan),
    ),
    (
        "sleep_ends_energy_saving",
        {"SvSt": 1},
        lambda d: d.features[Sleep].set(SleepMode.normal),
    ),
    (
        "smart_heat_ends_sleep_and_energy_saving",
        {"Mod": 4, "SlpMod": 1, "SwhSlp": 1, "SvSt": 1},
        lambda d: d.features[SmartHeat].set(True),
    ),
    (
        "energy_saving_ends_sleep_and_smart_heat",
        {"SlpMod": 1, "SwhSlp": 1, "StHt": 1},
        lambda d: d.features[EnergySaving].set(True),
    ),
    ("turbo_ends_quiet", {"Quiet": 2}, lambda d: d.features[Turbo].set(True)),
    ("quiet_ends_turbo", {"Tur": 1}, lambda d: d.features[Quiet].set(True)),
    ("turbo_off", {"Tur": 1}, lambda d: d.features[Turbo].set(False)),
    ("quiet_off", {"Quiet": 2}, lambda d: d.features[Quiet].set(False)),
    (
        "smart_dry",
        {},
        lambda d: d.features[HumidityControl].set(HumidityControlMode.smart_dry),
    ),
    ("target_dry_with_target", {}, set_target_dry_with_target),
    ("x_fan", {}, lambda d: d.features[XFan].set(True)),
    ("light", {}, lambda d: d.features[Light].set(False)),
    ("half_degree", {}, set_half_degree),
    ("whole_degree", {"Add0.5": 1, "TemRec": 1}, set_whole_degree),
]


@pytest.mark.parametrize(
    ("name", "values", "action"),
    AC_ACTIONS,
    ids=[name for name, _, _ in AC_ACTIONS],
)
async def test_an_action_on_a_standalone_unit(
    ac_fake: FakeGreeDevice, name: str, values: dict[str, Any], action: Action
) -> None:
    """One user action sends the same columns in the same order, and reads the same."""
    device, transport = await bind_unit(ac_fake, ac_fake.mac)
    try:
        await prepare(ac_fake, device, values)
        sent = await act(ac_fake, device, action)
        assert {"sent": sent, "read": snapshot(device)} == EXPECTED_ACTIONS[name]
    finally:
        await transport.disconnect()


#
# Capability guards: a cross-feature write never sends a column the user did
# not configure, also when the unit answers it (issue 633).
#

GUARDS: list[tuple[str, list[GreeProp], dict[str, Any], Action]] = [
    (
        "turbo_without_quiet_configured",
        ALL_BUT_QUIET,
        {"Quiet": 2},
        lambda d: d.features[Turbo].set(True),
    ),
    (
        "sleep_without_energy_saving_configured",
        ALL_BUT_ENERGY_SAVING,
        {"SvSt": 1},
        lambda d: d.features[Sleep].set(SleepMode.normal),
    ),
]


@pytest.mark.parametrize(
    ("name", "capabilities", "values", "action"),
    GUARDS,
    ids=[name for name, _, _, _ in GUARDS],
)
async def test_a_cross_feature_write_keeps_to_the_capabilities(
    ac_fake: FakeGreeDevice,
    name: str,
    capabilities: list[GreeProp],
    values: dict[str, Any],
    action: Action,
) -> None:
    """The rule between two features only writes a column that is configured."""
    device, transport = await bind_unit(ac_fake, ac_fake.mac, capabilities)
    try:
        await prepare(ac_fake, device, values)
        sent = await act(ac_fake, device, action)
        assert {"sent": sent, "read": snapshot(device)} == EXPECTED_ACTIONS[name]
    finally:
        await transport.disconnect()


#
# Actions on the units of a zone controller
#

ZONE_ACTIONS: list[tuple[str, str, dict[str, Any], Action]] = [
    ("ducted_reads_its_mode", "00", {"Mod": 4}, lambda d: None),
    ("ducted_turbo_on", "00", {"Mod": 1}, lambda d: d.features[Turbo].set(True)),
    (
        "ducted_turbo_off",
        "00",
        {"Mod": 1, "WdSpd": 6},
        lambda d: d.features[Turbo].set(False),
    ),
    (
        "ducted_turbo_off_while_not_on",
        "00",
        {"Mod": 1, "WdSpd": 3},
        lambda d: d.features[Turbo].set(False),
    ),
    (
        "ducted_fan_speed_while_turbo",
        "00",
        {"Mod": 1, "WdSpd": 6},
        lambda d: d.features[Fan].set(FanSpeed.low),
    ),
    (
        "ducted_fan_mode_while_turbo",
        "00",
        {"Mod": 1, "WdSpd": 6},
        lambda d: d.features[Mode].set(OperationMode.fan),
    ),
    (
        "ducted_heat_while_turbo",
        "00",
        {"Mod": 1, "WdSpd": 6},
        lambda d: d.features[Mode].set(OperationMode.heat),
    ),
    (
        "ducted_turbo_then_fan_speed",
        "00",
        {"Mod": 1, "WdSpd": 3},
        turbo_then_fan_speed,
    ),
    ("zone_power_off", "01", {}, lambda d: d.features[Power].set(False)),
    ("zone_target", "01", {}, lambda d: d.features[TargetTemperature].set(24)),
]


@pytest.mark.parametrize(
    ("name", "suffix", "values", "action"),
    ZONE_ACTIONS,
    ids=[name for name, _, _, _ in ZONE_ACTIONS],
)
async def test_an_action_on_a_zone_controller_unit(
    zone_fake: FakeZoneController,
    name: str,
    suffix: str,
    values: dict[str, Any],
    action: Action,
) -> None:
    """The ducted unit has turbo as fan speed 6, and its own mode numbers."""
    device, transport = await bind_unit(zone_fake, f"{zone_fake.mac}{suffix}")
    try:
        await prepare(zone_fake, device, values)
        sent = await act(zone_fake, device, action)
        assert {"sent": sent, "read": snapshot(device)} == EXPECTED_ACTIONS[name]
    finally:
        await transport.disconnect()
