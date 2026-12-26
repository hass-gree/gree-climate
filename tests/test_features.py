"""Tests for the feature components: the lookup, the filter after bind, the kinds."""

# pylint: disable=redefined-outer-name
# A test takes a fixture as an argument with the same name. That is the
# pytest pattern, not shadowing.

from collections.abc import AsyncIterator
from typing import Any, Self, override

from aiogree import device as device_module
from aiogree.api import (
    DeviceType,
    FanSpeed,
    GreeProp,
    HumidityControlMode,
    OperationMode,
    SleepMode,
)
from aiogree.device import GreeDevice
from aiogree.errors import GreeError, GreeFeatureUnavailable
from aiogree.features import KINDS, Feature, FeatureSet, WritableFeature, features_for
from aiogree.features.comfort import AuxiliaryHeat, EnergySaving, Sleep, SmartHeat
from aiogree.features.fan import Fan, Quiet, Turbo
from aiogree.features.humidity import HumidityControl
from aiogree.features.mode import Mode, in_its_modes
from aiogree.features.on_off import Health, Light, LightSensor, XFan
from aiogree.features.power import Beeper, Power
from aiogree.features.swing import HorizontalSwing, VerticalSwing
from aiogree.features.temperature import TargetTemperature, TemperatureUnit
from aiogree.transport_udp import GreeUdpTransport
import pytest

from .conftest import RecordingHandler
from .fakes.device import FakeGreeDevice


class Answered(Feature):
    """A feature on a column the fake answers."""

    def __init__(self) -> None:
        """Use Tur."""
        super().__init__([GreeProp.FEAT_TURBO_MODE])
        self.told = 0

    @override
    def adopt(self, previous: Self) -> None:
        """Keep what the user told the old one."""
        self.told = previous.told


class NotAnswered(Feature):
    """A feature on a column the fake leaves out."""

    def __init__(self) -> None:
        """Use Air."""
        super().__init__([GreeProp.FEAT_FRESH_AIR])


class WriteOnly(Feature):
    """A feature that is only written, like the beeper."""

    def __init__(self) -> None:
        """Use the beeper column."""
        super().__init__([GreeProp.BEEPER])


class SubAnswered(Answered):
    """A subclass, found by a lookup of its base class."""


def test_get_returns_the_feature_or_none() -> None:
    """get() is for filters and rules: None means the device has no such feature."""
    answered = Answered()
    features = FeatureSet([answered])

    assert features.get(Answered) is answered
    assert features.get(NotAnswered) is None
    assert Answered in features
    assert NotAnswered not in features


def test_indexing_a_missing_feature_raises_a_gree_error() -> None:
    """[X] is for code that needs the feature, and fails in a way it can catch."""
    with pytest.raises(GreeFeatureUnavailable) as raised:
        _ = FeatureSet([Answered()])[NotAnswered]

    assert isinstance(raised.value, GreeError)


def test_a_lookup_by_the_base_class_finds_a_subclass() -> None:
    """A kind can use a subclass with other settings, and get(Base) still finds it."""
    sub = SubAnswered()
    features = FeatureSet([NotAnswered(), sub])

    assert features.get(Answered) is sub
    assert features[Answered] is sub


def test_a_feature_without_a_device_says_so() -> None:
    """A feature only works once a device attached it."""
    with pytest.raises(GreeFeatureUnavailable):
        _ = Answered().state


@pytest.fixture
def test_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give every kind of unit the three test features, after its own ones."""

    real_features_for = device_module.features_for

    def features_for(kind: DeviceType) -> list[Feature]:
        return [*real_features_for(kind), Answered(), NotAnswered(), WriteOnly()]

    monkeypatch.setattr(device_module, "features_for", features_for)


@pytest.fixture
async def unit() -> AsyncIterator[FakeGreeDevice]:
    """Start a fake unit that leaves out Air."""
    fake = FakeGreeDevice(unsupported_props={GreeProp.FEAT_FRESH_AIR.value})
    await fake.start()
    try:
        yield fake
    finally:
        fake.close()


async def bind(device: GreeDevice, unit: FakeGreeDevice) -> GreeUdpTransport:
    """Bind the device to the fake unit."""
    transport = GreeUdpTransport(unit.host, unit.port, max_retries=1, timeout=0.3)
    await device.bind_with_transport(
        local_controller_mac=unit.mac, local_transport=transport
    )
    return transport


@pytest.mark.usefixtures("test_kind")
async def test_the_filter_keeps_what_the_unit_answered(unit: FakeGreeDevice) -> None:
    """After the bind, a feature stays when its column was answered, or it is only written."""
    device = GreeDevice(name="Study", mac_addr=unit.mac)
    assert {Answered, NotAnswered, WriteOnly} <= {type(f) for f in device.features}

    transport = await bind(device, unit)
    try:
        kept = {type(f) for f in device.features}
        assert {Answered, WriteOnly} <= kept
        assert NotAnswered not in kept
        assert all(f.device is device for f in device.features)
    finally:
        await transport.disconnect()


@pytest.mark.usefixtures("test_kind")
async def test_the_filter_uses_detection_not_the_capabilities(
    unit: FakeGreeDevice,
) -> None:
    """A feature the user did not configure is still answered, so it stays."""
    capabilities = [p for p in GreeProp if p is not GreeProp.FEAT_TURBO_MODE]
    device = GreeDevice(name="Study", mac_addr=unit.mac, capabilities=capabilities)

    transport = await bind(device, unit)
    try:
        assert Answered in device.features
        assert not device.state.uses(GreeProp.FEAT_TURBO_MODE)
    finally:
        await transport.disconnect()


@pytest.mark.usefixtures("test_kind")
async def test_a_new_bind_of_the_same_kind_keeps_the_features(
    unit: FakeGreeDevice,
) -> None:
    """Everything a feature learned or was told stays with it."""
    device = GreeDevice(name="Study", mac_addr=unit.mac)
    device.features[Answered].told = 7

    transport = await bind(device, unit)
    try:
        first = device.features[Answered]
        assert first.told == 7

        await device.bind_with_transport(
            local_controller_mac=unit.mac, local_transport=transport
        )

        assert device.features[Answered] is first
        assert device.features[Answered].told == 7
    finally:
        await transport.disconnect()


async def bound(unit: FakeGreeDevice, **kwargs: Any) -> GreeDevice:
    """Bind a new device to the fake unit, and close the connection again."""
    device = GreeDevice(name="Study", mac_addr=unit.mac, **kwargs)
    await (await bind(device, unit)).disconnect()
    return device


async def test_used_needs_the_answer_and_the_configuration(
    unit: FakeGreeDevice,
) -> None:
    """get() asks what the unit has, used() also what the user configured."""
    capabilities = [p for p in GreeProp if p is not GreeProp.FEAT_HEALTH]
    features = (await bound(unit, capabilities=capabilities)).features

    assert features.get(Health) is not None
    assert features.offers(Health)
    assert features.used(Health) is None
    assert features.used(XFan) is features[XFan]


async def test_diagnostics_show_the_kind_and_the_features(
    unit: FakeGreeDevice,
) -> None:
    """They tell what the unit has, and what the user did not configure."""
    capabilities = [p for p in GreeProp if p is not GreeProp.FEAT_HEALTH]
    data = (await bound(unit, capabilities=capabilities)).gather_diagnostics()

    assert data["kind"] == {"has_climate": True, "drives_zones": False}
    assert data["features"]["Power"] == {"columns": ["Pow"], "used": True}
    assert data["features"]["Health"]["used"] is False
    assert "FreshAir" not in data["features"]


async def test_the_log_tells_the_answered_and_the_used_features(
    unit: FakeGreeDevice, gree_logs: RecordingHandler
) -> None:
    """A feature the user did not configure is only in the first line.

    The second line also leaves out a column that is not in use.
    """
    left_out = (GreeProp.FEAT_HEALTH, GreeProp.BEEPER_NEW)
    await bound(unit, capabilities=[p for p in GreeProp if p not in left_out])

    lines = [record.getMessage() for record in gree_logs.records]
    (answered,) = [line for line in lines if "Features the unit answered" in line]
    (used,) = [line for line in lines if "Features in use" in line]
    assert "Health(Health)" in answered
    assert "'Health'" not in used
    assert "Beeper(Buzzer_ON_OFF, BuzzerCtrl)" in answered
    assert "'Beeper': ['Buzzer_ON_OFF']" in used


async def test_the_light_sensor_is_only_offered_with_a_display() -> None:
    """The sensor only works while the display is on."""
    fake = FakeGreeDevice(unsupported_props={GreeProp.FEAT_LIGHT.value})
    await fake.start()
    try:
        features = (await bound(fake)).features
    finally:
        fake.close()

    assert LightSensor in features
    assert Light not in features
    assert not features.offers(LightSensor)


async def test_a_missing_feature_has_no_value_and_cannot_be_set() -> None:
    """The caller decides what a missing feature means, and needs no check first."""
    fake = FakeGreeDevice(
        unsupported_props={"Pow", "Mod", "TemUn", "TemUnit", "SetTem", "StTem"}
    )
    await fake.start()
    try:
        device = await bound(fake)
    finally:
        fake.close()

    features = device.features
    assert features.value(Power) is None
    assert features.value(Mode) is None
    assert features.value(TemperatureUnit) is None
    assert features.value(TargetTemperature) is None

    assert features.set(Power, True) is False
    assert not device.state.has_pending_updates


@pytest.mark.parametrize(
    "feature",
    [
        Power,
        Mode,
        Fan,
        Turbo,
        Quiet,
        Sleep,
        SmartHeat,
        EnergySaving,
        AuxiliaryHeat,
        HumidityControl,
        VerticalSwing,
        HorizontalSwing,
        TargetTemperature,
        TemperatureUnit,
        Health,
    ],
)
async def test_a_feature_that_is_not_configured_has_no_value(
    unit: FakeGreeDevice, feature: type[WritableFeature[Any]]
) -> None:
    """The unit answered it, but it is not polled, so its value is not known."""
    unit.values.update({"Dmod": 0, "Dwet": 5})
    unused = feature().columns
    capabilities = [p for p in GreeProp if p not in unused]
    device = await bound(unit, capabilities=capabilities)

    assert feature in device.features
    assert device.features.value(feature) is None
    assert device.features.set(feature, True) is False
    assert not device.state.has_pending_updates


async def test_a_feature_goes_out_after_the_ones_it_turned_off(
    unit: FakeGreeDevice, gree_logs: Any
) -> None:
    """A unit that takes a command column by column must leave energy saving first."""
    unit.values.update({"Mod": 1, "SvSt": 1, "WdSpd": 0})
    device = await bound(unit)

    device.features.set(Fan, FanSpeed.high)

    assert list(device.state.pending.items()) == [
        (GreeProp.FEAT_ENERGY_SAVING, 0),
        (GreeProp.FAN_SPEED, FanSpeed.high),
    ]
    assert any(
        "EnergySaving turned off because Fan was set to" in line
        for line in gree_logs.messages()
    )


@pytest.mark.parametrize(
    ("mode", "column", "source", "value"),
    [
        (OperationMode.cool, "SvSt", Mode, OperationMode.heat),
        (OperationMode.heat, "StHt", Mode, OperationMode.cool),
        (OperationMode.heat, "StHt", Sleep, SleepMode.normal),
        (OperationMode.cool, "Tur", Quiet, True),
        (OperationMode.cool, "Quiet", Turbo, True),
    ],
)
async def test_the_log_says_which_change_turned_a_feature_off(
    unit: FakeGreeDevice,
    gree_logs: Any,
    mode: OperationMode,
    column: str,
    source: type[WritableFeature[Any]],
    value: Any,
) -> None:
    """A user who misses a setting can find in the log what turned it off."""
    unit.values.update({"Mod": mode, column: 1})
    device = await bound(unit)

    device.features.set(source, value)

    assert device.state.pending[GreeProp(column)] == 0
    assert any(
        f"turned off because {source.__name__} was set to" in line
        for line in gree_logs.messages()
    )


@pytest.mark.parametrize(("on", "values"), [(True, [0, 1]), (False, [1, 0])])
def test_each_beeper_column_has_its_own_value_for_on(
    on: bool, values: list[int]
) -> None:
    """The two columns mean the opposite of each other."""
    device = GreeDevice(name="Study", mac_addr="aabbccddeeff")
    beeper = device.features[Beeper]

    beeper.set(on)
    assert not device.state.has_pending_updates

    beeper.add_to_command()
    assert list(device.state.pending.items()) == list(
        zip([GreeProp.BEEPER, GreeProp.BEEPER_NEW], values, strict=True)
    )


async def test_humidity_control_turns_off_in_an_unknown_mode(
    unit: FakeGreeDevice,
) -> None:
    """Turning it off is always allowed, so it does not read the mode."""
    unit.values.update({"Mod": 9, "Dmod": 0, "Dwet": 5})
    device = await bound(unit)

    device.features[HumidityControl].check(HumidityControlMode.disabled)


ALL_MODES = set(OperationMode)


@pytest.mark.parametrize(
    ("feature", "modes"),
    [
        (Sleep, {OperationMode.cool, OperationMode.heat}),
        (Turbo, {OperationMode.cool, OperationMode.heat}),
        (SmartHeat, {OperationMode.heat}),
        (EnergySaving, {OperationMode.cool}),
        (AuxiliaryHeat, {OperationMode.heat, OperationMode.auto}),
        (HumidityControl, {OperationMode.cool, OperationMode.dry}),
        (XFan, {OperationMode.cool, OperationMode.dry}),
        (Health, ALL_MODES),
    ],
)
async def test_a_feature_knows_its_modes(
    unit: FakeGreeDevice, feature: type[Feature], modes: set[OperationMode]
) -> None:
    """The checks and the entities ask the feature in which modes it works."""
    unit.values.update({"Dmod": 0, "Dwet": 5})
    device = await bound(unit)

    found = set()
    for mode in OperationMode:
        device.state.set(GreeProp.OP_MODE, mode)
        if in_its_modes(device.features[feature]):
            found.add(mode)

    assert found == modes


@pytest.mark.parametrize("kind", list(DeviceType))
def test_a_kind_keeps_the_default_columns_of_a_configurable_feature(
    kind: DeviceType,
) -> None:
    """A kind only has other columns where it names them.

    Turbo is left out: its column follows the fan modes, and WdSpd stays then.
    The ducted unit of a zone controller has Quiet, X-Fan and energy saving in
    its own columns. The capabilities take the columns of every kind, see
    test_device_capabilities.py.
    """
    own: tuple[type[Feature[Any]], ...] = (Turbo,)
    if kind is DeviceType.ZONE_CONTROLLER:
        own = (Turbo, Quiet, XFan, EnergySaving)
    for feature in features_for(kind):
        if not isinstance(feature, own):
            assert feature.columns == type(feature)().columns


@pytest.mark.parametrize("feature", [EnergySaving, SmartHeat])
async def test_energy_saving_and_smart_heat_override_the_fan_and_the_target(
    unit: FakeGreeDevice, feature: type[EnergySaving | SmartHeat]
) -> None:
    """The unit ignores the fan, turbo, quiet and the target while one is on."""
    device = await bound(unit)
    assert not device.features.fan_and_target_ignored

    device.state.set_bool(device.features[feature].column, True)

    assert device.features.fan_and_target_ignored


class Recorder(Feature):
    """Records the user writes it is told about, and can start one itself."""

    def __init__(self, features: FeatureSet | None = None) -> None:
        """Record into a list. With features, pass every write on again."""
        super().__init__()
        self.heard: list[type[Feature]] = []
        self.features = features

    @override
    def on_user_write(self, source: Feature) -> None:
        """Record the write, and (wrongly) start a second round."""
        self.heard.append(type(source))
        if self.features is not None:
            self.features.tell_others(self)


def test_a_user_write_is_told_to_every_other_feature_in_order() -> None:
    """The source is left out, and the others hear it in the order of the list."""
    first, second = Recorder(), Recorder()
    source = Answered()
    features = FeatureSet([first, source, second])

    features.tell_others(source)

    assert first.heard == [Answered]
    assert second.heard == [Answered]


def test_a_rule_does_not_start_a_second_round() -> None:
    """The guard: while one user write is passed on, a second one is not."""
    loud, quiet, source = Recorder(), Recorder(), Answered()
    features = FeatureSet([loud, quiet, source])
    loud.features = features

    features.tell_others(source)

    assert loud.heard == [Answered]
    assert quiet.heard == [Answered]


@pytest.mark.parametrize("kind", list(DeviceType))
def test_every_kind_has_the_same_features_in_the_same_order(kind: DeviceType) -> None:
    """The order decides the order of the rules, so a kind cannot change it.

    A kind may set up a subclass of a feature, in the same place.
    """
    features = features_for(kind)
    standalone = features_for(DeviceType.AC_UNIT)
    assert len(features) == len(standalone)
    for feature, default in zip(features, standalone, strict=True):
        assert isinstance(feature, type(default))


def test_the_facts_of_each_kind() -> None:
    """Only a zone has no climate entity, and only the ducted unit drives zones."""
    assert set(KINDS) == set(DeviceType)
    assert [k for k, facts in KINDS.items() if not facts.has_climate] == [
        DeviceType.ZONE
    ]
    assert [k for k, facts in KINDS.items() if facts.drives_zones] == [
        DeviceType.ZONE_CONTROLLER
    ]
