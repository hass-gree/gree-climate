"""The base of a feature component, and the set of features of one device.

A feature is one thing a unit can do or report: power, the mode, the fan
speed, turbo, a sensor. It owns its columns, how it reads and writes them, and
its rules. A kind of unit (a standalone AC, a VRF indoor unit, the ducted unit
of a zone controller, a zone) is a list of features with its own settings, see
kinds.py. See docs/architecture.md, section Feature components.
"""

from collections.abc import Callable, Iterator, Mapping, Sequence
import logging
from typing import TYPE_CHECKING, Any, ClassVar, Self, override

from ..api import GreeProp, OperationMode
from ..errors import GreeFeatureUnavailable

if TYPE_CHECKING:
    from ..device import GreeDevice
    from ..device_state import DeviceState

_LOGGER = logging.getLogger(__name__)


class Feature[T]:
    """One thing a unit can do or report, with a value of type T.

    The columns are settings of the constructor, so a kind of unit can use
    other columns for the same feature. Every feature can be made without
    arguments. It then has its default columns: the poll list is made from
    those, before the bind tells the kind of unit.
    """

    # The operation modes in which the unit has this feature. None means every
    # mode. Ask in_its_modes() in mode.py.
    modes: ClassVar[tuple[OperationMode, ...] | None] = None
    # Features this one cannot work without. Their columns are polled with it,
    # and it is only offered when the unit has them too.
    needs: ClassVar[tuple[type[Feature[Any]], ...]] = ()

    def __init__(self, columns: Sequence[GreeProp] = ()) -> None:
        """Set up the feature with the columns it reads and writes."""
        self._columns: tuple[GreeProp, ...] = tuple(columns)
        self._device: GreeDevice | None = None

    @override
    def __repr__(self) -> str:
        """Name the feature and its columns, for the debug log."""
        return f"{type(self).__name__}({', '.join(self._columns)})"

    @property
    def columns(self) -> tuple[GreeProp, ...]:
        """The columns this feature reads and writes."""
        return self._columns

    @property
    def main_columns(self) -> tuple[GreeProp, ...]:
        """The columns that tell whether the unit has this feature.

        Every column by default. A feature with a helper column, such as the
        target of humidity control, leaves that one out.
        """
        return self._columns

    def attach(self, device: GreeDevice) -> None:
        """Connect the feature to the device whose state it reads and writes."""
        self._device = device

    @property
    def device(self) -> GreeDevice:
        """The device this feature belongs to."""
        if self._device is None:
            raise GreeFeatureUnavailable(f"{self!r} is not attached to a device")
        return self._device

    @property
    def state(self) -> DeviceState:
        """The state of the device this feature belongs to."""
        return self.device.state

    @property
    def value(self) -> T | None:
        """The value now, or None when the unit does not have this feature.

        None also covers a feature the user did not configure: its columns are
        not polled then.
        """
        raise NotImplementedError

    def _read(self, column: GreeProp) -> int | None:
        """Return the raw value of an own column, or None when it is not used."""
        return self.state.get(column) if self.state.uses(column) else None

    def adopt(self, previous: Self) -> None:
        """Take over what the same feature of the list before this one learned.

        The list is built again when a bind finds another kind of unit. A user
        option that was set before the bind must survive that. The default
        keeps nothing.
        """

    def prune(self) -> None:
        """Drop the columns the unit does not really use, after the bind status.

        Runs before the capabilities are applied, on the full poll list. The
        default drops nothing: the device already dropped every column the
        unit did not answer.
        """

    def answered(self) -> bool:
        """Return True if the unit answered a column of this feature at bind.

        The capabilities do not count, used() is the check for that. The
        filter after the bind keeps a feature only when this is True. A column
        that is only written, such as the beeper, always counts as answered.
        """
        return any(self.state.answers(column) for column in self._columns)

    def offered(self) -> bool:
        """Return True if the unit has all this feature needs to be turned on.

        The capabilities do not count here either, so a feature the user did
        not configure is still offered. It is stricter than answered(): the
        unit must answer every main column, and have the features this one
        needs.
        """
        return all(self.state.answers(column) for column in self.main_columns) and all(
            self.device.features.offers(needed) for needed in self.needs
        )

    def used(self) -> bool:
        """Return True if the unit has this feature and the user configured it.

        Only then are its columns polled and written (issue 633). A rule that
        writes the columns of its feature asks this.
        """
        return any(self.state.uses(column) for column in self.main_columns)

    @property
    def overrides_fan_and_target(self) -> bool:
        """Return True while this feature makes the unit ignore the fan and the target."""
        return False

    @property
    def refused_modes(self) -> tuple[OperationMode, ...]:
        """The operation modes the unit does not take while this feature is as it is now.

        Mode refuses to set them, see Mode.check. The default refuses none.
        """
        return ()

    def on_status(self, status: Mapping[str, Any]) -> None:
        """Look at a status that was polled or pushed. The default does nothing."""

    def on_user_write(self, source: Feature[Any]) -> None:
        """Apply the rules of this feature to a user write of another feature.

        A user write of a feature (its set()) calls this on every other feature
        of the device, in the order of the kind list. The source already has
        its new value. A rule writes only the own columns of this feature,
        through its write(), which tells nobody. So only a user write is
        passed on, never a write that a rule made. The default has no rules.
        """


class WritableFeature[T](Feature[T]):
    """A feature the user can set."""

    def check(self, value: T) -> None:
        """Raise when the unit cannot take this value now. The default never does."""

    def set(self, value: T) -> None:
        """Set the value, as a user write: check it, write it, apply the rules.

        The rules of the other features may turn those off. Their columns go
        out before the ones of this feature, because a unit may handle a
        command column by column: it ignores a fan speed that comes before
        the end of energy saving.
        """
        self.check(value)
        self.write(value)
        self.device.features.tell_others(self)
        self.state.send_last(self.columns)

    def write(self, value: T) -> None:
        """Put the columns for this value in the next command. No checks, no rules."""
        raise NotImplementedError

    def turn_off_for(self, source: Feature[Any], off: T) -> None:
        """Write the off value, because of a user write of another feature."""
        if self.value != off:
            _LOGGER.info(
                "[%s] %s turned off because %s was set to %s",
                self.device.unique_id,
                type(self).__name__,
                type(source).__name__,
                source.value,
            )
        self.write(off)


class ColumnFeature[T](Feature[T]):
    """A feature that is one column."""

    default_column: ClassVar[GreeProp]

    def __init__(self, column: GreeProp | None = None) -> None:
        """Use this column, or the default column of the feature."""
        self.column = self.default_column if column is None else column
        super().__init__([self.column])


class WritableColumnFeature[T: int](ColumnFeature[T], WritableFeature[T]):
    """A feature that is one column, written as the number of the value."""

    @override
    def write(self, value: T) -> None:
        """Write the column."""
        self.state.set(self.column, value)


class OnOffFeature(WritableColumnFeature[bool]):
    """A feature that is one on/off column: 0 is off, any other value is on."""

    @property
    @override
    def value(self) -> bool | None:
        """Return True if the feature is on."""
        raw = self._read(self.column)
        return None if raw is None else bool(raw)


class FeatureSet:
    """The features of one device, looked up by their class.

    `value(X)` and `set(X, value)` read and write a feature that may not be
    there. `get(X)` returns the feature, or None when the unit does not have
    it. `[X]` returns it or raises GreeFeatureUnavailable. `used(X)` also
    needs the user to have configured it. A lookup by a base class also finds
    a subclass.
    """

    def __init__(self, features: Sequence[Feature[Any]] = ()) -> None:
        """Keep the features in their order. The order is the order of the rules."""
        self._features: tuple[Feature[Any], ...] = tuple(features)
        # True while a user write is passed on. See tell_others.
        self._telling = False

    def __iter__(self) -> Iterator[Feature[Any]]:
        """Go over the features in their order."""
        return iter(self._features)

    def __contains__(self, kind: object) -> bool:
        """Return True if a feature of this class is in the set."""
        return isinstance(kind, type) and self._find(kind) is not None

    @override
    def __repr__(self) -> str:
        """List the features, for the debug log."""
        return f"[{', '.join(repr(f) for f in self._features)}]"

    def _find(self, kind: type) -> Feature[Any] | None:
        return next((f for f in self._features if isinstance(f, kind)), None)

    def get[F: Feature[Any]](self, kind: type[F]) -> F | None:
        """Return the feature of this class, or None when the unit has none."""
        found = self._find(kind)
        return found if isinstance(found, kind) else None

    def used[F: Feature[Any]](self, kind: type[F]) -> F | None:
        """Return the feature when the unit has it and the user configured it."""
        found = self.get(kind)
        return found if found is not None and found.used() else None

    def value[T](self, kind: type[Feature[T]]) -> T | None:
        """Return the value of this feature, or None when the unit has none."""
        found = self.get(kind)
        return None if found is None else found.value

    def set[T](self, kind: type[WritableFeature[T]], value: T) -> bool:
        """Set this feature as a user write, if it is used.

        Returns False, and does nothing, when the unit does not have the
        feature or the user did not configure it.
        """
        found = self.used(kind)
        if found is None:
            return False
        found.set(value)
        return True

    def offers(self, kind: type[Feature[Any]]) -> bool:
        """Return True if this feature can be turned on, see Feature.offered."""
        found = self.get(kind)
        return found is not None and found.offered()

    @property
    def fan_and_target_ignored(self) -> bool:
        """Return True while any feature has overrides_fan_and_target."""
        return any(feature.overrides_fan_and_target for feature in self._features)

    @property
    def refused_modes(self) -> frozenset[OperationMode]:
        """The operation modes that any feature refuses now, see Feature.refused_modes."""
        return frozenset(
            mode for feature in self._features for mode in feature.refused_modes
        )

    def __getitem__[F: Feature[Any]](self, kind: type[F]) -> F:
        """Return the feature of this class, or raise GreeFeatureUnavailable."""
        found = self._find(kind)
        if not isinstance(found, kind):
            raise GreeFeatureUnavailable(f"The device has no {kind.__name__}")
        return found

    def tell_others(self, source: Feature[Any]) -> None:
        """Call on_user_write on every feature but the source, in their order.

        The guard: while one user write is passed on, a second one is not.
        A rule should only use write(), which tells nobody, but if a rule
        calls set() of another feature by mistake, that write does not start
        a second round of rules.
        """
        if self._telling:
            return
        self._telling = True
        try:
            for feature in self._features:
                if feature is not source:
                    feature.on_user_write(source)
        finally:
            self._telling = False

    def keep(self, keep: Callable[[Feature[Any]], bool]) -> FeatureSet:
        """Return a new set with the features for which `keep` is True."""
        return FeatureSet([f for f in self._features if keep(f)])
