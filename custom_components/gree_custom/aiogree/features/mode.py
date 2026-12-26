"""The operation mode: auto, cool, dry, fan, heat."""

from collections.abc import Mapping
from typing import Any, override

from ..api import GreeProp, OperationMode
from ..errors import GreeModeUnavailable
from .base import Feature, WritableColumnFeature


class Mode(WritableColumnFeature[OperationMode]):
    """The operation mode, with a read table and a write table per kind.

    Without tables the raw value is the OperationMode value. The units of a
    zone controller number their modes in their own way, so their kinds give
    both tables. A kind whose models read and write other values can give
    tables that differ.
    """

    def __init__(
        self,
        column: GreeProp = GreeProp.OP_MODE,
        *,
        read_table: Mapping[int, OperationMode] | None = None,
        write_table: Mapping[OperationMode, int] | None = None,
    ) -> None:
        """Set up the mode.

        Args:
            column: The mode column.
            read_table: Raw value to mode. A raw value that is not in it
                reads as Auto. None means the raw value is the mode.
            write_table: Mode to raw value. None means the mode is the raw
                value.

        """
        super().__init__(column)
        self.read_table = read_table
        self.write_table = write_table

    @property
    @override
    def value(self) -> OperationMode | None:
        """Return the current operation mode."""
        raw = self._read(self.column)
        if raw is None:
            return None
        if self.read_table is not None:
            return self.read_table.get(raw, OperationMode.auto)
        return OperationMode(raw)

    @override
    def check(self, value: OperationMode) -> None:
        """Refuse a mode that another feature keeps the unit out of now."""
        if value in self.device.features.refused_modes:
            raise GreeModeUnavailable(
                f"The unit does not take {value.name} mode in its current state"
            )

    @override
    def write(self, value: OperationMode) -> None:
        """Write the mode column."""
        self.state.set(
            self.column,
            value if self.write_table is None else self.write_table[value],
        )


def in_its_modes(feature: Feature[Any]) -> bool:
    """Return True if the unit has this feature in its current operation mode.

    A unit without a mode counts as Auto.
    """
    if feature.modes is None:
        return True
    return (feature.device.features.value(Mode) or OperationMode.auto) in feature.modes
