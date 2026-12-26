"""The kinds of unit: the features of each one, and the facts about it.

A kind of unit is a list of features with its own settings, not a subclass of
the device. Every kind has the same features, in the same order, so a kind only
names the ones it sets up in its own way. What one unit really has is decided
after that, by what it answers at bind.

The device builds the list again when a bind finds another kind. Before the
first bind the list of a standalone unit is used, because the kind is that
until then.

The order of the list is the order in which the rules between features run, see
docs/architecture.md, section Feature components.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ..api import (
    QUIET_ON_FALLBACK,
    ZONE_CONTROLLER_FAN_TURBO,
    ZONE_CONTROLLER_MODES,
    ZONE_CONTROLLER_MODES_TO_RAW,
    DeviceType,
    GreeProp,
)
from .base import Feature
from .comfort import AuxiliaryHeat, EnergySaving, Sleep, SmartHeat, ZoneEnergySaving
from .fan import Fan, Quiet, Turbo
from .humidity import HumidityControl
from .mode import Mode
from .on_off import AntiDirectBlow, FreshAir, Health, Light, LightSensor, UvLamp, XFan
from .power import Beeper, Power
from .sensors import (
    CompressorFrequency,
    CompressorTemperature,
    EnergyTotal,
    Fault,
    Humidity,
    IndoorCoilTemperature,
    OutdoorCoilTemperature,
    OutdoorTemperature,
    RoomTemperature,
)
from .swing import HorizontalSwing, VerticalSwing
from .temperature import TargetTemperature, TemperatureUnit


@dataclass(frozen=True)
class Kind:
    """The facts about a kind of unit that do not depend on what a unit answers.

    A feature is dropped when a unit does not answer its columns. A fact here
    is never dropped, so it is safe to decide on what a unit is.
    """

    # False for a zone of a zone controller. It follows the mode of the ducted
    # unit, so it is no climate device of its own: it only has a damper and a
    # target temperature.
    has_climate: bool = True
    # True for the ducted unit of a zone controller: its mode is the mode of
    # all its zones, and its setpoint memory sets their targets.
    drives_zones: bool = False


KINDS: Mapping[DeviceType, Kind] = {
    DeviceType.AC_UNIT: Kind(),
    DeviceType.VRF_UNIT: Kind(),
    DeviceType.ZONE_CONTROLLER: Kind(drives_zones=True),
    DeviceType.ZONE: Kind(has_climate=False),
}


def _zone_system_features(kind: DeviceType) -> list[Feature[Any]]:
    """Return the features that the units of a zone system set up in their own way.

    Those are the ducted unit of a zone controller and its zones. For every
    other kind the list is empty.
    """
    if kind not in (DeviceType.ZONE_CONTROLLER, DeviceType.ZONE):
        return []

    own: list[Feature[Any]] = [
        # The units of a zone controller number their modes in their own way
        Mode(
            read_table=ZONE_CONTROLLER_MODES,
            write_table=ZONE_CONTROLLER_MODES_TO_RAW,
        ),
        # Turbo is fan speed 6 here, see Turbo
        Fan(turbo_value=ZONE_CONTROLLER_FAN_TURBO),
        Turbo(
            GreeProp.FAN_SPEED,
            fan_speed_value=ZONE_CONTROLLER_FAN_TURBO,
            off_outside_modes=True,
        ),
    ]
    if kind is DeviceType.ZONE:
        return [*own, TargetTemperature(default_half_degrees=True)]

    return [
        *own,
        # The ducted unit answers StTem and StFahFlg, always with 0. It has no
        # target temperature of its own, each zone has one.
        TargetTemperature(
            ignored_columns=(
                GreeProp.TARGET_TEMPERATURE_2,
                GreeProp.TARGET_TEMPERATURE_BIT_2,
            )
        ),
        # Its unit column sets the unit of the whole system.
        TemperatureUnit(changeable_without_bit=True),
        # Quiet, X-Fan and energy saving are for the whole system, and the
        # ducted unit has them in its own columns. The zones answer these
        # columns too, always with 0, so they keep the default columns, which
        # they do not answer. The wall panel turns Quier on with 1.
        Quiet(GreeProp.FEAT_QUIET_MODE_2, on_value=QUIET_ON_FALLBACK),
        XFan(GreeProp.FEAT_XFAN_2),
        ZoneEnergySaving(),
    ]


def features_for(kind: DeviceType) -> list[Feature[Any]]:
    """Return a new list of the features of this kind of unit."""
    own = _zone_system_features(kind)
    return [
        # A kind can also set up a subclass of a feature
        next((other for other in own if isinstance(other, type(feature))), feature)
        for feature in (
            Power(),
            Mode(),
            HumidityControl(),
            Fan(),
            Sleep(),
            EnergySaving(),
            SmartHeat(),
            AuxiliaryHeat(),
            Turbo(),
            Quiet(),
            Beeper(),
            TargetTemperature(),
            TemperatureUnit(),
            Light(),
            LightSensor(),
            FreshAir(),
            XFan(),
            Health(),
            UvLamp(),
            AntiDirectBlow(),
            VerticalSwing(),
            HorizontalSwing(),
            # The sensors. They have no rules.
            RoomTemperature(),
            OutdoorTemperature(),
            Humidity(),
            Fault(),
            CompressorFrequency(),
            CompressorTemperature(),
            IndoorCoilTemperature(),
            OutdoorCoilTemperature(),
            EnergyTotal(),
        )
    ]
