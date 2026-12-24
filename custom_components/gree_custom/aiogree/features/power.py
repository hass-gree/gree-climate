"""Power and the beeper."""

from collections.abc import Mapping
from types import MappingProxyType
from typing import Self, override

from ..api import GreeProp
from .base import OnOffFeature, WritableFeature


class Power(OnOffFeature):
    """Turns the unit on or off. On a zone it opens and closes the damper."""

    default_column = GreeProp.POWER


# The beeper columns, each with the value that makes the unit beep.
# Read-only, because it is a default argument.
BEEPER_ON_VALUES: Mapping[GreeProp, int] = MappingProxyType(
    {
        GreeProp.BEEPER: 0,
        GreeProp.BEEPER_NEW: 1,
    }
)


class Beeper(WritableFeature[bool]):
    """The beep on every command. Only written, never read.

    The device saves the beeper value when it is sent with other values, but
    a remote command turns the beeper on again. So the setting is sent with
    every command, see GreeDevice.push_device_status. Each column is only sent
    when the user configured the beeper feature: some units do not answer a
    command that holds these columns (issue 633).
    """

    def __init__(self, on_values: Mapping[GreeProp, int] = BEEPER_ON_VALUES) -> None:
        """Use these on/off columns, each with the value (0 or 1) that means beep."""
        super().__init__(tuple(on_values))
        self.on_values = on_values
        self._on = False

    @override
    def adopt(self, previous: Self) -> None:
        """Keep the setting, which the user sets before the first bind."""
        self._on = previous._on

    @property
    @override
    def value(self) -> bool:
        """Return True if the unit beeps on a command."""
        return self._on

    @override
    def write(self, value: bool) -> None:
        """Keep whether the unit beeps. This alone sends no command."""
        self._on = value

    def add_to_command(self) -> None:
        """Put the setting in the command that is about to be sent."""
        for column, on_value in self.on_values.items():
            if self.state.uses(column):
                self.state.set(column, on_value if self._on else 1 - on_value)
