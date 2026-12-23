"""Tests for a sensor with several columns whose column the user picks (issue 592)."""

from aiogree.api import POLLED_PROPS, DeviceType, GreeProp
from aiogree.device import GreeDevice
from aiogree.features.sensors import (
    Humidity,
    OutdoorTemperature,
    RoomTemperature,
    _GroupSensor,
)
import pytest

from .conftest import RecordingHandler

TEMSEN = GreeProp.SENSOR_INDOOR_TEMPERATURE_1
ENVTEM = GreeProp.SENSOR_INDOOR_TEMPERATURE_2


def make_device(
    column: GreeProp | None, sensor: type[_GroupSensor] = RoomTemperature
) -> GreeDevice:
    """Return a device that is not bound, with this column picked for a sensor."""
    device = GreeDevice(name="Unit", mac_addr="c03937a10001")
    device.features[sensor].force_column(column)
    return device


def bind_status(device: GreeDevice, values: dict[GreeProp, int]) -> None:
    """Take a bind status in which the unit answers only the polled values."""
    polled = device.state.polled_properties
    device._process_new_state(  # noqa: SLF001
        {prop.value: str(value) for prop, value in values.items() if prop in polled}
    )
    device._remove_unsupported_props()  # noqa: SLF001


@pytest.mark.parametrize(
    ("picked", "temsen", "envtem", "kept", "room"),
    [
        (None, 61, 64, TEMSEN, 21),
        (TEMSEN, 61, 64, TEMSEN, 21),
        (ENVTEM, 61, 64, ENVTEM, 24),
        # A TemSen that cannot be the room is only kept when the user picks it
        (None, 8, 67, ENVTEM, 27),
        (TEMSEN, 8, 67, TEMSEN, 8),
    ],
)
def test_the_picked_column_is_the_one_that_is_polled(
    picked: GreeProp | None, temsen: int, envtem: int, kept: GreeProp, room: int
) -> None:
    """Only one column stays, and the value comes from it."""
    device = make_device(picked)

    bind_status(device, {TEMSEN: temsen, ENVTEM: envtem})

    polled = set(device.state.polled_properties)
    assert polled & {TEMSEN, ENVTEM} == {kept}
    assert device.features[RoomTemperature].value == room


@pytest.mark.parametrize("answer", [{TEMSEN: 61}, {TEMSEN: 61, ENVTEM: 0}])
def test_a_picked_column_without_a_value_falls_back(
    answer: dict[GreeProp, int], gree_logs: RecordingHandler
) -> None:
    """The unit keeps a room temperature, and the log says why it is another one."""
    device = make_device(ENVTEM)

    bind_status(device, answer)

    assert device.features[RoomTemperature].value == 21
    assert any("gives no value for EnvTem" in line for line in gree_logs.warnings())


def test_a_column_of_another_sensor_is_refused() -> None:
    """A wrong column would leave the sensor without a value for good."""
    with pytest.raises(ValueError, match="is not a column of"):
        make_device(GreeProp.SENSOR_HUMIDITY_1)


@pytest.mark.parametrize("sensor", [OutdoorTemperature, Humidity])
def test_every_sensor_with_several_columns_takes_a_pick(
    sensor: type[_GroupSensor],
) -> None:
    """The second column is kept when it is picked, also for the other sensors."""
    first, second = sensor().columns
    device = make_device(second, sensor)

    bind_status(device, {first: 50, second: 60})

    assert device.features[sensor].column is second


def test_the_pick_survives_another_kind_of_unit() -> None:
    """The bind of a VRF unit builds the features again, after the pick was set."""
    device = make_device(ENVTEM)
    device._device_type = DeviceType.VRF_UNIT  # noqa: SLF001
    device._set_up_features()  # noqa: SLF001

    bind_status(device, {TEMSEN: 61, ENVTEM: 64})

    assert device.features[RoomTemperature].column is ENVTEM


@pytest.mark.parametrize("picked", [None, ENVTEM])
def test_a_second_bind_remembers_both_columns(picked: GreeProp | None) -> None:
    """A later bind polls only the kept column, but the choice is still there."""
    device = make_device(picked)
    answer = {TEMSEN: 61, ENVTEM: 64}
    bind_status(device, answer)
    kept = device.features[RoomTemperature].column

    bind_status(device, answer)

    room = device.features[RoomTemperature]
    assert room.usable_columns == (TEMSEN, ENVTEM)
    assert room.column is kept


def test_both_columns_are_in_the_first_poll() -> None:
    """The bind asks for both, or there would be nothing to pick from."""
    assert {TEMSEN, ENVTEM} <= set(POLLED_PROPS)
