"""The swing of the vertical and the horizontal air blades."""

from typing import override

from ..api import GreeProp, HorizontalSwingMode, VerticalSwingMode
from .base import WritableColumnFeature


class VerticalSwing(WritableColumnFeature[VerticalSwingMode]):
    """The swing mode of the vertical air blades."""

    default_column = GreeProp.SWING_VERTICAL

    @property
    @override
    def value(self) -> VerticalSwingMode | None:
        """Return the current vertical swing setting."""
        raw = self._read(self.column)
        return None if raw is None else VerticalSwingMode(raw)


class HorizontalSwing(WritableColumnFeature[HorizontalSwingMode]):
    """The swing mode of the horizontal air blades, on a few units."""

    default_column = GreeProp.SWING_HORIZONTAL

    @property
    @override
    def value(self) -> HorizontalSwingMode | None:
        """Return the current horizontal swing setting."""
        raw = self._read(self.column)
        return None if raw is None else HorizontalSwingMode(raw)
