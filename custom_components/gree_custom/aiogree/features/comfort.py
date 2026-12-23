"""Sleep, smart heat, energy saving and auxiliary heat.

Sleep, smart heat and energy saving turn each other off, as on the remote and
in the app. Each is only allowed in some modes.
"""

import logging
from typing import Any, override

from ..api import AuxiliaryHeatMode, FanSpeed, GreeProp, OperationMode, SleepMode
from ..errors import (
    GreeEnergySavingUnavailable,
    GreeSleepUnavailable,
    GreeSmartHeatUnavailable,
)
from .base import Feature, OnOffFeature, WritableColumnFeature, WritableFeature
from .fan import Fan
from .mode import Mode, in_its_modes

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
        if not self.supported():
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
            and self.state.supports(self.on_column)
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
            turn_off = self.supported() and source.value not in (
                None,
                SleepMode.disabled,
            )
        elif isinstance(source, FanAndTargetOverride):
            turn_off = self.supported() and source.value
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
    modes = (OperationMode.cool,)

    @override
    def check(self, value: bool) -> None:
        """Refuse energy saving outside Cool. Turning it off is always allowed."""
        if value and not in_its_modes(self):
            raise GreeEnergySavingUnavailable(
                "Energy saving is only available under Cool mode."
            )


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
