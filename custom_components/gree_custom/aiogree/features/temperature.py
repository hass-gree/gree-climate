"""The target temperature and the unit of temperature.

The target temperature column is always Celsius. A bit column tells the
Fahrenheit degrees apart and holds the half degree in Celsius. Some units use
other half degree columns. See docs/protocol.md, section Temperature.
"""

import logging
import math
from typing import Self, override

from ..api import TARGET_TEMPERATURE_OFFSETS, GreeProp, TemperatureUnits
from ..helpers import (
    gree_get_target_temp_props_from_c,
    gree_get_target_temp_props_from_f,
    gree_get_target_temperature_c,
    gree_get_target_temperature_f,
)
from .base import WritableFeature

_LOGGER = logging.getLogger(__name__)

# Other columns some units use for the half degree in Celsius, with the value
# that means a half degree: Add0.5 counts halves, Add0.1 counts tenths.
HALF_DEGREE_VALUES: dict[GreeProp, int] = {
    GreeProp.TARGET_TEMPERATURE_HALF_C: 1,
    GreeProp.TARGET_TEMPERATURE_TENTHS_C: 5,
}


class TemperatureUnit(WritableFeature[TemperatureUnits]):
    """The unit of temperature of the unit: Celsius or Fahrenheit."""

    def __init__(
        self,
        columns: tuple[GreeProp, ...] = (
            GreeProp.TARGET_TEMPERATURE_UNIT_1,
            GreeProp.TARGET_TEMPERATURE_UNIT_2,
        ),
        *,
        changeable_without_bit: bool = False,
    ) -> None:
        """Set up the unit of temperature.

        Args:
            columns: The unit columns, in the order of preference.
            changeable_without_bit: True for the ducted unit of a zone
                controller. It has no target temperature and no bit of its
                own, but its unit column sets the unit of the whole system,
                and the zones do have the bit.

        """
        super().__init__(columns)
        self.changeable_without_bit = changeable_without_bit
        # The column the unit answers, None until the first bind or when it
        # answers none of them.
        self.column: GreeProp | None = None

    @override
    def prune(self) -> None:
        """Keep the first unit column the unit answers. Unit 0 is Celsius."""
        self.column = self.state.invalidate_missing_property_group(
            list(self.columns), missing_value=-1
        )

    @property
    def changeable(self) -> bool:
        """Return True if the unit can be switched between Celsius and Fahrenheit.

        The target temperature column is always Celsius. Only the bit column
        tells the Fahrenheit degrees apart, so a unit without a bit is Celsius
        only, unless changeable_without_bit is set.
        """
        if self.column is None:
            return False
        target = self.device.features.get(TargetTemperature)
        has_bit = target is not None and target.bit_column is not None
        return has_bit or self.changeable_without_bit

    @property
    @override
    def value(self) -> TemperatureUnits | None:
        """Return the unit. Celsius when the unit cannot change units."""
        raw = None if self.column is None else self._read(self.column)
        if raw is None:
            return None
        return TemperatureUnits(raw) if self.changeable else TemperatureUnits.C

    @override
    def write(self, value: TemperatureUnits) -> None:
        """Write the unit of temperature."""
        if self.column is None or not self.changeable:
            _LOGGER.warning(
                "[%s] The device cannot change its temperature unit",
                self.device.unique_id,
            )
            return
        self.state.set(self.column, value)


class TargetTemperature(WritableFeature[float]):
    """The target temperature, in the unit of TemperatureUnit."""

    def __init__(
        self,
        columns: tuple[GreeProp, ...] = (
            GreeProp.TARGET_TEMPERATURE_1,
            GreeProp.TARGET_TEMPERATURE_2,
        ),
        bit_columns: tuple[GreeProp, ...] = (
            GreeProp.TARGET_TEMPERATURE_BIT_1,
            GreeProp.TARGET_TEMPERATURE_BIT_2,
        ),
        *,
        ignored_columns: tuple[GreeProp, ...] = (),
        default_half_degrees: bool = False,
    ) -> None:
        """Set up the target temperature.

        Args:
            columns: The target columns, in the order of preference.
            bit_columns: The bit columns, in the order of preference.
            ignored_columns: Columns the unit answers but that are no target.
                The ducted unit of a zone controller answers StTem and
                StFahFlg, always with 0, the same as a zone set to 16 degrees
                Celsius. It has no target temperature of its own.
            default_half_degrees: The option "Use half-degrees °C" when the
                user made no choice. On for a zone of a zone controller: its
                only half degree column is StFahFlg, which the zones take, and
                before the option existed zones always used half degrees. Off
                for every other unit, because some answer a half degree column
                and still take only whole degrees.

        """
        super().__init__((*columns, *bit_columns, *HALF_DEGREE_VALUES))
        self.target_columns = columns
        self.bit_columns = bit_columns
        self.ignored_columns = ignored_columns
        self.default_half_degrees = default_half_degrees
        # The columns the unit answers, None until the first bind or when it
        # answers none of them.
        self.column: GreeProp | None = None
        self.bit_column: GreeProp | None = None
        # The user option "Use half-degrees °C". None when the user made no
        # choice: see default_half_degrees.
        self._half_degrees: bool | None = None

    @property
    @override
    def main_columns(self) -> tuple[GreeProp, ...]:
        """The target columns. A bit alone is no target temperature."""
        return self.target_columns

    @override
    def offered(self) -> bool:
        """One target column is enough: a unit answers SetTem or StTem."""
        return any(self.state.detects(column) for column in self.target_columns)

    @override
    def adopt(self, previous: Self) -> None:
        """Keep the user option, which is set before the first bind."""
        self._half_degrees = previous._half_degrees

    @override
    def prune(self) -> None:
        """Drop the ignored columns, then keep one target and one bit column.

        0 is a valid value here: StTem 0 is 16 degrees Celsius and the bits
        are 0 or 1. So only a column that the device does not answer is
        missing.
        """
        for column in self.ignored_columns:
            if column in self.state.polled_properties:
                self.state.remove(column)

        self.column = self.state.invalidate_missing_property_group(
            list(self.target_columns), missing_value=-1
        )
        self.bit_column = self.state.invalidate_missing_property_group(
            list(self.bit_columns), missing_value=-1
        )

    @property
    def has_bit(self) -> bool:
        """Return True if the device answers a bit for the target temperature.

        Only then can it hold every whole degree in Fahrenheit.
        """
        return self.bit_column is not None

    def _half_degree_props(self) -> list[GreeProp]:
        """Return the half degree columns the device answers.

        These are the bit column (TemRec or StFahFlg), Add0.5 and Add0.1.
        Answering a column is no proof that the unit uses it: some units
        answer all three with 0. So all of them are written together, and
        the unit takes the one it knows.
        """
        props = [prop for prop in HALF_DEGREE_VALUES if self.state.supports(prop)]
        if self.bit_column is not None:
            props.insert(0, self.bit_column)
        return props

    @property
    def supports_half_degrees(self) -> bool:
        """Return True if the unit answers a column for half degrees Celsius."""
        return self.column is not None and bool(self._half_degree_props())

    @property
    def detects_half_degrees(self) -> bool:
        """Return True if the unit answered a column for half degrees at bind.

        Unlike supports_half_degrees, this ignores the capabilities. With the
        option off, Add0.5 and Add0.1 are not polled, and the user must still
        be able to turn the option on.
        """
        return self.column is not None and (
            self.bit_column is not None
            or any(self.state.detects(prop) for prop in HALF_DEGREE_VALUES)
        )

    @property
    def half_degrees(self) -> bool:
        """Return True if half degrees Celsius are used.

        This needs the user option and a unit that answers a half degree
        column. Fahrenheit is always in whole degrees.
        """
        choice = self._half_degrees
        if choice is None:
            choice = self.default_half_degrees
        return choice and self.supports_half_degrees

    def set_half_degrees(self, value: bool | None) -> None:
        """Set the user option "Use half-degrees °C". None means no choice."""
        self._half_degrees = value

    @property
    def step(self) -> float:
        """Return the step of the target temperature, in its unit."""
        return 0.5 if self.half_degrees and not self._fahrenheit else 1.0

    @property
    def _fahrenheit(self) -> bool:
        """Return True in Fahrenheit. A unit without a unit column is Celsius."""
        return self.device.features.value(TemperatureUnit) is TemperatureUnits.F

    @property
    @override
    def value(self) -> float | None:
        """Return the target temperature in the unit of TemperatureUnit.

        In Celsius the value is a half degree when any answered half degree
        column is set. A column the unit ignores reads 0, so it does no harm.
        In Fahrenheit the bit picks the value from the table, and the other
        columns are not used. None until the device is read, or when it has
        no target temperature.
        """
        if self.column is None:
            return None

        raw = self._read(self.column)
        if raw is None:
            return None

        raw_c = raw + TARGET_TEMPERATURE_OFFSETS.get(self.column, 0)

        if self._fahrenheit:
            bit = 0
            if self.bit_column is not None:
                bit = self.state.get(self.bit_column) or 0
            return gree_get_target_temperature_f(raw_c, bit)

        half = any(self.state.get(prop) for prop in self._half_degree_props())
        return gree_get_target_temperature_c(raw_c, 1 if half else 0)

    @override
    def write(self, value: float) -> None:
        """Write the target temperature in the unit of TemperatureUnit.

        Celsius goes to the nearest half degree when half_degrees is on, and
        to the nearest whole degree when it is off. Fahrenheit goes to whole
        degrees. Every answered half degree column is sent along, also as 0
        for a whole degree, so a half degree set with a remote is cleared:
        the bit as 1, Add0.5 as 1 and Add0.1 as 5 for a half degree in
        Celsius. In Fahrenheit the bit comes from the table and the Celsius
        only columns are 0. A zone needs the bit, because it keeps the old
        bit when only StTem is sent.
        """
        if self.column is None:
            _LOGGER.warning(
                "[%s] The device has no target temperature", self.device.unique_id
            )
            return

        fahrenheit = self._fahrenheit
        if fahrenheit:
            if not value.is_integer():
                _LOGGER.warning(
                    "The Gree API does not support floating Fahrenheit values, the applied value will be: %.2f -> %d",
                    value,
                    round(value),
                )
            raw_c, bit = gree_get_target_temp_props_from_f(round(value))
        elif self.half_degrees:
            raw_c, bit = gree_get_target_temp_props_from_c(value)
        else:
            # Round a half up, so 22.5 goes to 23, not to 22 as round() does
            raw_c, bit = gree_get_target_temp_props_from_c(math.floor(value + 0.5))

        offset = TARGET_TEMPERATURE_OFFSETS.get(self.column, 0)
        props = {self.column: raw_c - offset}
        for prop in self._half_degree_props():
            if prop is self.bit_column:
                props[prop] = bit
            else:
                props[prop] = 0 if fahrenheit else HALF_DEGREE_VALUES[prop] * bit
        self.state.update(props)

    @override
    def set(self, value: float) -> None:
        """Set the target temperature, as a user write."""
        super().set(value)
        if self.device.features.fan_and_target_ignored:
            _LOGGER.info(
                "[%s] Temperature set, but being ignored while smart heat or energy saving modes are enabled",
                self.device.unique_id,
            )
