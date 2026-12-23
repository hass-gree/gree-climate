"""Humidity control (Dmod) with its target humidity (Dwet)."""

from collections.abc import Mapping
from typing import Any, override

from ..api import GreeProp, HumidityControlMode, OperationMode
from ..const import MAX_HUM_COOL_P, MAX_HUM_DRY_P, MIN_HUM_COOL_P, MIN_HUM_DRY_P
from ..errors import (
    GreeContinuousDryUnavailable,
    GreeHumidityControlTargetUnavailable,
    GreeHumidityControlUnavailable,
    GreeSmartDryUnavailable,
)
from ..helpers import gree_get_target_humidity_p, gree_get_target_humidity_prop_from_p
from .base import Feature, WritableFeature
from .mode import Mode, in_its_modes

# The humidity control modes that only one operation mode has.
_ONLY_IN: Mapping[HumidityControlMode, OperationMode] = {
    HumidityControlMode.smart_dry: OperationMode.cool,
    HumidityControlMode.continuous_dry: OperationMode.dry,
}


class HumidityControl(WritableFeature[HumidityControlMode]):
    """Humidity control in Cool and Dry, with a target in target dry.

    The target humidity is kept per mode. Turning humidity control off sends
    Dwet 0, and a mode change turns it off, so target dry would always start
    at the lowest value. So the last target of Cool and of Dry is kept in
    memory, as long as this object lives.
    """

    modes = (OperationMode.cool, OperationMode.dry)

    def __init__(
        self,
        mode_column: GreeProp = GreeProp.FEATURE_HUMIDITY_CONTROL,
        target_column: GreeProp = GreeProp.FEATURE_HUMIDITY_TARGET,
    ) -> None:
        """Use the mode column and the target column."""
        super().__init__([mode_column, target_column])
        self.mode_column = mode_column
        self.target_column = target_column
        # The last raw Dwet seen in target_dry, per operation mode.
        self._targets: dict[OperationMode, int] = {}

    @property
    @override
    def main_columns(self) -> tuple[GreeProp, ...]:
        """The mode column. A target alone is no humidity control."""
        return (self.mode_column,)

    @override
    def prune(self) -> None:
        """Drop both columns when both are 0. As far as it is known, that is not a valid combination."""
        state = self.state
        if (
            self.mode_column in state.polled_properties
            and state.get(self.mode_column, 0) == 0
            and state.get(self.target_column, 0) == 0
        ):
            state.remove(self.mode_column)
            state.remove(self.target_column)

    @property
    @override
    def value(self) -> HumidityControlMode | None:
        """Return the current humidity control mode."""
        # target_dry is 0 and disabled is 15, so test for None, not with "or".
        raw_value = self._read(self.mode_column)
        return None if raw_value is None else HumidityControlMode(raw_value)

    @property
    def _unit_mode(self) -> OperationMode | None:
        return self.device.features.value(Mode)

    @property
    def options(self) -> list[HumidityControlMode]:
        """The humidity control modes of the current operation mode.

        Outside Cool and Dry that is every one. The select is unavailable
        there, and its state must stay valid.
        """
        if not in_its_modes(self):
            return list(HumidityControlMode)
        unit_mode = self._unit_mode
        return [
            m for m in HumidityControlMode if _ONLY_IN.get(m, unit_mode) is unit_mode
        ]

    @override
    def check(self, value: HumidityControlMode) -> None:
        """Refuse a mode outside its operation modes. Disabled is always allowed.

        Smart dry is only available in Cool, continuous dry only in Dry.
        """
        if value is HumidityControlMode.disabled:
            return

        if not in_its_modes(self):
            raise GreeHumidityControlUnavailable(
                "Humidity Control is only available in Cool and Dry modes"
            )

        if value in self.options:
            return

        if value is HumidityControlMode.smart_dry:
            raise GreeSmartDryUnavailable(
                "Smart Dry is only available in Cool operation mode"
            )

        raise GreeContinuousDryUnavailable(
            "Continuous Dry is only available in Dry operation mode"
        )

    @override
    def on_user_write(self, source: Feature[Any]) -> None:
        """Turn humidity control off when the mode changes."""
        if isinstance(source, Mode) and self.value not in (
            None,
            HumidityControlMode.disabled,
        ):
            self.turn_off_for(source, HumidityControlMode.disabled)

    @override
    def write(self, value: HumidityControlMode) -> None:
        """Write the mode and the target that goes with it."""
        # Sending the same mode again would reset Dwet to the lowest value and
        # lose the target of the user. A caller that restores a state does this.
        if value is self.value:
            return

        match value:
            case HumidityControlMode.disabled:
                target = 0

            case HumidityControlMode.target_dry:
                target = self._recall_target()

            case HumidityControlMode.smart_dry | HumidityControlMode.continuous_dry:
                # The Gree app sends the lowest target of the mode: 40 % (Dwet
                # 5) for smart in Cool, 30 % (Dwet 3) for continuous in Dry.
                low, high = self.target_range
                target = gree_get_target_humidity_prop_from_p(low, low, high)

        self.state.update({self.mode_column: value, self.target_column: target})

    @property
    def target(self) -> int | None:
        """Return the current target humidity in percent."""
        raw_value = self._read(self.target_column)
        return None if raw_value is None else gree_get_target_humidity_p(raw_value)

    def set_target(self, humidity_target_percentage: int) -> None:
        """Set the target humidity percentage (in multiples of 5).

        Cool mode range: 40-80. Dry mode range: 30-70.
        """
        if self.value is not HumidityControlMode.target_dry:
            raise GreeHumidityControlTargetUnavailable(
                "Humidity Control with a target humidity is only available in Normal Dry mode"
            )

        target = gree_get_target_humidity_prop_from_p(
            humidity_target_percentage, *self.target_range
        )
        self.state.set(self.target_column, target)
        self._remember_target(self._unit_mode, target)

    @property
    def target_range(self) -> tuple[int, int]:
        """Return the lowest and highest target percentage of the current mode."""
        if self._unit_mode is OperationMode.cool:
            return MIN_HUM_COOL_P, MAX_HUM_COOL_P
        return MIN_HUM_DRY_P, MAX_HUM_DRY_P

    def _remember_target(self, mode: OperationMode | None, raw_value: int) -> None:
        """Keep the raw Dwet of target_dry for Cool or Dry."""
        if mode is not None and mode in self.modes:
            self._targets[mode] = raw_value

    @override
    def on_status(self, status: Mapping[str, Any]) -> None:
        """Remember a target the unit reports in target_dry.

        In smart and continuous Dwet is not a target of the user, so only
        target_dry counts. Values that wait to be sent or confirmed may mix
        two modes, so a status is skipped then.
        """
        state = self.state
        if (
            self.target_column not in status
            or state.pending
            or self.device.has_held_values
            or state.get(self.mode_column) != HumidityControlMode.target_dry.value
            or (raw_value := state.get(self.target_column)) is None
        ):
            return

        try:
            mode = self._unit_mode
        except ValueError:
            # An unknown mode must not make the poll fail.
            return

        self._remember_target(mode, raw_value)

    def _recall_target(self) -> int:
        """Return the raw Dwet to send when target_dry is turned on.

        That is the last target of the current mode, kept in the range of the
        mode, or the lowest value of the mode when there is none.
        """
        low, high = self.target_range
        mode = self._unit_mode
        raw_value = None if mode is None else self._targets.get(mode)
        percentage = low if raw_value is None else gree_get_target_humidity_p(raw_value)
        return gree_get_target_humidity_prop_from_p(percentage, low, high)
