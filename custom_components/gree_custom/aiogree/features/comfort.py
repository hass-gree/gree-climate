"""Sleep, smart heat, energy saving and auxiliary heat.

Sleep, smart heat and energy saving turn each other off, as on the remote and
in the app. Each is only allowed in some modes.
"""

from collections.abc import Mapping
import logging
import math
from typing import Any, ClassVar, override

from ..api import (
    TARGET_TEMPERATURE_OFFSETS,
    ZONE_CONTROLLER_ENERGY_SAVING_LIMITS,
    AuxiliaryHeatMode,
    FanSpeed,
    GreeProp,
    OperationMode,
    SleepMode,
    TemperatureUnits,
)
from ..errors import (
    GreeEnergySavingUnavailable,
    GreeSleepUnavailable,
    GreeSmartHeatUnavailable,
)
from ..helpers import (
    gree_get_target_temp_props_from_c,
    gree_get_target_temp_props_from_f,
    gree_get_target_temperature_c,
    gree_get_target_temperature_f,
)
from .base import Feature, OnOffFeature, WritableColumnFeature, WritableFeature
from .fan import Fan
from .mode import Mode, in_its_modes
from .temperature import TemperatureUnit

_LOGGER = logging.getLogger(__name__)


class Sleep(WritableFeature[SleepMode]):
    """Sleep: the target temperature changes slowly over the night. Cool and Heat only."""

    modes = (OperationMode.cool, OperationMode.heat)

    def __init__(
        self,
        on_column: GreeProp = GreeProp.FEAT_SLEEP_MODE,
        type_column: GreeProp = GreeProp.FEAT_SLEEP_MODE_TYPE,
    ) -> None:
        """Use the on/off column and the column with the kind of sleep."""
        super().__init__([on_column, type_column])
        self.on_column = on_column
        self.type_column = type_column

    @property
    @override
    def value(self) -> SleepMode | None:
        """Return the sleep mode. The type decides when the two columns disagree."""
        if not self.used():
            return None
        sleep_enabled = bool(self._read(self.on_column))
        mode = SleepMode(self._read(self.type_column) or SleepMode.disabled)

        if sleep_enabled and mode is SleepMode.disabled:
            _LOGGER.warning(
                "[%s] Inconsistent Sleep mode properties. Mode enabled and type disabled",
                self.device.unique_id,
            )
            return SleepMode.normal

        if not sleep_enabled and mode is not SleepMode.disabled:
            _LOGGER.warning(
                "[%s] Inconsistent Sleep mode properties. Mode disabled and type enabled",
                self.device.unique_id,
            )
            return SleepMode.disabled

        return mode

    @override
    def check(self, value: SleepMode) -> None:
        """Refuse sleep outside Cool and Heat. Turning it off is always allowed."""
        if value is not SleepMode.disabled and not in_its_modes(self):
            raise GreeSleepUnavailable("Sleep is only available in Cool and Heat")

    @override
    def on_user_write(self, source: Feature[Any]) -> None:
        """Smart heat on and energy saving on turn sleep off.

        Only for a unit with sleep, so no column outside the configured
        features is sent (issue 633).
        """
        if (
            isinstance(source, FanAndTargetOverride)
            and source.value
            and self.state.uses(self.on_column)
        ):
            self.turn_off_for(source, SleepMode.disabled)

    @override
    def write(self, value: SleepMode) -> None:
        """Write both sleep columns."""
        self.state.update(
            {
                self.on_column: 0 if value is SleepMode.disabled else 1,
                self.type_column: value,
            }
        )


class FanAndTargetOverride(OnOffFeature):
    """A function that makes the unit ignore the fan and the target: see the subclasses.

    Another mode, a fan speed, sleep or the other one of these turns it off.
    """

    @property
    @override
    def overrides_fan_and_target(self) -> bool:
        """The unit ignores both while this is on."""
        return bool(self.value)

    @override
    def on_user_write(self, source: Feature[Any]) -> None:
        """Turn off for a mode without it, a fan speed, sleep or the other one."""
        if isinstance(source, Mode):
            turn_off = self.value and not in_its_modes(self)
        elif isinstance(source, Fan):
            turn_off = self.value and source.value not in (None, FanSpeed.auto)
        elif isinstance(source, Sleep):
            turn_off = self.used() and source.value not in (
                None,
                SleepMode.disabled,
            )
        elif isinstance(source, FanAndTargetOverride):
            turn_off = self.used() and source.value
        else:
            return
        if turn_off:
            self.turn_off_for(source, False)


class SmartHeat(FanAndTargetOverride):
    """Smart heat (8ºC, anti-freeze). Heat only."""

    default_column = GreeProp.FEAT_SMART_HEAT_8C
    modes = (OperationMode.heat,)

    @override
    def check(self, value: bool) -> None:
        """Refuse smart heat outside Heat. Turning it off is always allowed."""
        if value and not in_its_modes(self):
            raise GreeSmartHeatUnavailable(
                "Smart Heat mode is only available under Heat mode"
            )


class EnergySaving(FanAndTargetOverride):
    """Energy saving. Cool only."""

    default_column = GreeProp.FEAT_ENERGY_SAVING
    # Typed, because the one of a zone controller has more modes
    modes: ClassVar[tuple[OperationMode, ...] | None] = (OperationMode.cool,)

    @override
    def check(self, value: bool) -> None:
        """Refuse energy saving outside Cool. Turning it off is always allowed."""
        if value and not in_its_modes(self):
            raise GreeEnergySavingUnavailable(
                "Energy saving is only available under Cool mode."
            )


class ZoneEnergySaving(EnergySaving):
    """Energy saving of a zone controller, "Save" on the wall panel.

    It does not change the fan. It limits the target of every zone: none is
    below the cool limit in Cool or above the heat limit in Heat. So the unit
    has it in every mode but Auto, and another mode or a fan speed does not
    turn it off. While it is on, the controller does not take Auto.

    The two limits are helper columns, encoded like StTem and StFahFlg. The
    wall panel sets them in whole degrees.
    """

    default_column = GreeProp.FEAT_ENERGY_SAVING_2
    modes = (
        OperationMode.cool,
        OperationMode.dry,
        OperationMode.fan,
        OperationMode.heat,
    )

    def __init__(
        self,
        column: GreeProp | None = None,
        limit_columns: Mapping[OperationMode, tuple[GreeProp, GreeProp]] | None = None,
    ) -> None:
        """Set up energy saving.

        Args:
            column: The on/off column.
            limit_columns: The limit column and its bit column, for each mode
                with a limit. None means the ones of Cool and Heat.

        """
        super().__init__(column)
        self.limit_columns = (
            ZONE_CONTROLLER_ENERGY_SAVING_LIMITS
            if limit_columns is None
            else limit_columns
        )
        self._columns = (
            self.column,
            *(c for columns in self.limit_columns.values() for c in columns),
        )

    @property
    @override
    def main_columns(self) -> tuple[GreeProp, ...]:
        """The on/off column. The limits alone are no energy saving."""
        return (self.column,)

    @property
    @override
    def overrides_fan_and_target(self) -> bool:
        """The fan and the targets stay in use, the targets within the limits."""
        return False

    @property
    @override
    def refused_modes(self) -> tuple[OperationMode, ...]:
        """The controller does not take Auto while energy saving is on.

        A write of Auto still sets every zone target to the one of Auto, so
        it must not be sent.
        """
        return (OperationMode.auto,) if self.value else ()

    @override
    def check(self, value: bool) -> None:
        """Refuse energy saving in Auto. Turning it off is always allowed."""
        if value and not in_its_modes(self):
            raise GreeEnergySavingUnavailable(
                "Energy saving is not available under Auto mode"
            )

    @override
    def on_user_write(self, source: Feature[Any]) -> None:
        """Stay on for another mode or a fan speed. The other rules are kept.

        Auto never gets here: Mode refuses it while this is on.
        """
        if not isinstance(source, (Mode, Fan)):
            super().on_user_write(source)

    def has_limit(self, mode: OperationMode) -> bool:
        """Return True if the unit has a limit in this mode and it is in use."""
        return mode in self.limit_columns and self.state.uses(
            self.limit_columns[mode][0]
        )

    @property
    def _fahrenheit(self) -> bool:
        return self.device.features.value(TemperatureUnit) is TemperatureUnits.F

    def limit(self, mode: OperationMode) -> float | None:
        """Return the limit of this mode, in the unit of TemperatureUnit."""
        if not self.has_limit(mode):
            return None

        column, bit_column = self.limit_columns[mode]
        raw = self._read(column)
        if raw is None:
            return None

        raw_c = raw + TARGET_TEMPERATURE_OFFSETS[GreeProp.TARGET_TEMPERATURE_2]
        bit = self._read(bit_column) or 0
        if self._fahrenheit:
            return gree_get_target_temperature_f(raw_c, bit)
        return gree_get_target_temperature_c(raw_c, bit)

    def set_limit(self, mode: OperationMode, value: float) -> None:
        """Set the limit of this mode, in whole degrees of the unit of TemperatureUnit.

        The bit is sent too, as for the target of a zone, so an old bit does
        not stay.
        """
        column, bit_column = self.limit_columns[mode]
        if self._fahrenheit:
            raw_c, bit = gree_get_target_temp_props_from_f(round(value))
        else:
            # Round a half up, as the target temperature does
            raw_c, bit = gree_get_target_temp_props_from_c(math.floor(value + 0.5))

        offset = TARGET_TEMPERATURE_OFFSETS[GreeProp.TARGET_TEMPERATURE_2]
        values = {column: raw_c - offset}
        if self.state.uses(bit_column):
            values[bit_column] = bit
        self.state.update(values)


class AuxiliaryHeat(WritableColumnFeature[AuxiliaryHeatMode]):
    """Auxiliary electric heating, see AuxiliaryHeatMode for the values. Heat and Auto only."""

    default_column = GreeProp.FEAT_AUXILIARY_HEAT
    modes = (OperationMode.heat, OperationMode.auto)

    @property
    @override
    def value(self) -> AuxiliaryHeatMode | None:
        """Return the mode, or None for no value or a value that is not a known mode."""
        raw_value = self._read(self.column)
        if raw_value is None or raw_value not in AuxiliaryHeatMode:
            return None
        return AuxiliaryHeatMode(raw_value)
