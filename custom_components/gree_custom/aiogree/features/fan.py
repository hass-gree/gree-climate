"""The fan speed, turbo and quiet."""

import logging
from typing import Any, override

from ..api import QUIET_ON, QUIET_ON_FALLBACK, FanSpeed, GreeProp, OperationMode
from ..errors import GreeTurboUnavailable
from .base import Feature, OnOffFeature, WritableColumnFeature
from .mode import Mode, in_its_modes

_LOGGER = logging.getLogger(__name__)


class Fan(WritableColumnFeature[FanSpeed]):
    """The fan speed. A speed other than Auto ends energy saving and smart heat."""

    def __init__(
        self,
        column: GreeProp = GreeProp.FAN_SPEED,
        *,
        turbo_value: int | None = None,
    ) -> None:
        """Set up the fan speed.

        Args:
            column: The fan speed column.
            turbo_value: The raw value that means turbo, on a kind that has
                turbo as a fan speed. It reads as High here; Turbo reports it.

        """
        super().__init__(column)
        self.turbo_value = turbo_value

    @property
    @override
    def value(self) -> FanSpeed | None:
        """Return the current fan speed."""
        raw = self._read(self.column)
        if raw is None:
            return None
        return FanSpeed.high if raw == self.turbo_value else FanSpeed(raw)


class Turbo(OnOffFeature):
    """Turbo: the fan at its highest speed. Only in Cool and Heat.

    Most units have their own column for it. The units of a zone controller
    have turbo as one more fan speed instead: the column is then the fan
    speed column, and leaving turbo goes back to the highest normal speed.
    """

    modes = (OperationMode.cool, OperationMode.heat)

    def __init__(
        self,
        column: GreeProp = GreeProp.FEAT_TURBO_MODE,
        *,
        fan_speed_value: int | None = None,
        off_outside_modes: bool = False,
    ) -> None:
        """Set up turbo.

        Args:
            column: The turbo column, or the fan speed column when turbo is a
                fan speed.
            fan_speed_value: The fan speed that is turbo. None means the
                column is an on/off turbo column.
            off_outside_modes: True when a change to a mode without turbo
                turns turbo off. A standalone unit keeps Tur.

        """
        super().__init__(column)
        self.fan_speed_value = fan_speed_value
        self.off_outside_modes = off_outside_modes

    @property
    def is_fan_speed(self) -> bool:
        """Return True if turbo is a fan speed on this kind."""
        return self.fan_speed_value is not None

    @property
    @override
    def value(self) -> bool | None:
        """Return True if turbo is on."""
        if not self.is_fan_speed:
            return super().value
        raw = self._read(self.column)
        return None if raw is None else raw == self.fan_speed_value

    @override
    def check(self, value: bool) -> None:
        """Refuse to turn turbo on outside its modes. Turning it off is always allowed."""
        if value and not in_its_modes(self):
            raise GreeTurboUnavailable(
                "Turbo mode is only available under Cool or Heat modes"
            )

    @override
    def set(self, value: bool) -> None:
        """Set turbo, as a user write.

        Turbo on turns Quiet off, as in the Gree app. The unit ignores turbo
        while energy saving or smart heat is on.
        """
        super().set(value)
        if (
            not self.is_fan_speed
            and value
            and self.device.features.fan_and_target_ignored
        ):
            _LOGGER.info(
                "[%s] Turbo mode set, but being ignored while smart heat or energy saving modes are enabled",
                self.device.unique_id,
            )

    @override
    def on_user_write(self, source: Feature[Any]) -> None:
        """Quiet on turns turbo off. On some kinds a mode without turbo does too."""
        if isinstance(source, Quiet):
            # Only for a unit that has turbo, so no unknown column is sent.
            if source.value and self.used():
                self.turn_off_for(source, False)
        elif isinstance(source, Mode):
            if self.off_outside_modes and self.value and not in_its_modes(self):
                self.turn_off_for(source, False)

    @override
    def write(self, value: bool) -> None:
        """Write the turbo column, or the fan speed when turbo is a fan speed."""
        if self.fan_speed_value is None:
            super().write(value)
            return

        if value:
            self.state.set(self.column, self.fan_speed_value)
        elif self.value:
            self.state.set(self.column, FanSpeed.high)


class Quiet(OnOffFeature):
    """Quiet: the fan at its most quiet speed.

    The Gree app sends 2, not 1, to turn it on. On some units Quiet 1 does not
    make the unit quiet (issue 491), so do not change this to an on/off
    column. Some units never answer a command with Quiet 2, but take 1 (issue
    633). The push code of the device tries the fallback value once and tells
    this feature when the unit took it (use_fallback). That is kept in memory
    only, so each start tries again.

    The ducted unit of a zone controller has quiet in another column, and its
    wall panel turns it on with 1. So its kind gives the column and the value.
    """

    def __init__(
        self,
        column: GreeProp = GreeProp.FEAT_QUIET_MODE,
        *,
        on_value: int = QUIET_ON,
    ) -> None:
        """Set up quiet.

        Args:
            column: The quiet column.
            on_value: The value that turns quiet on. The fallback is only
                tried for QUIET_ON.

        """
        super().__init__(column)
        self.on_value = on_value
        self._uses_fallback = False

    @property
    def value_when_on(self) -> int:
        """Return the value that turns quiet on for this unit now."""
        return QUIET_ON_FALLBACK if self._uses_fallback else self.on_value

    def use_fallback(self) -> None:
        """Turn quiet on with the fallback value from now on."""
        self._uses_fallback = True

    @override
    def set(self, value: bool) -> None:
        """Set quiet, as a user write.

        Quiet on turns turbo off, as in the Gree app. Unlike the other
        features, quiet stays before turbo in the command. The unit ignores
        quiet while energy saving or smart heat is on.
        """
        self.check(value)
        self.write(value)
        self.device.features.tell_others(self)
        if value and self.device.features.fan_and_target_ignored:
            _LOGGER.info(
                "[%s] Quiet mode set, but being ignored while smart heat or energy saving modes are enabled",
                self.device.unique_id,
            )

    @override
    def on_user_write(self, source: Feature[Any]) -> None:
        """Turbo on turns quiet off, only on a unit that has quiet."""
        if isinstance(source, Turbo) and source.value and self.used():
            self.turn_off_for(source, False)

    @override
    def write(self, value: bool) -> None:
        """Write the quiet column."""
        self.state.set(self.column, self.value_when_on if value else 0)
