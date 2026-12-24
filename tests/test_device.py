"""Tests for `GreeDevice`, the object Home Assistant talks to.

Two kinds of test live here. The first drives the real bind and poll cycle
against a fake device over UDP. The second checks the rules between features:
sleep, turbo, energy saving, smart heat and humidity control all switch each
other off, and several of them are only allowed in one operation mode. Those
rules are what a user runs into, and they are pure state logic once a device
is bound.
"""

# pylint: disable=redefined-outer-name
# A test takes a fixture as an argument with the same name. That is the
# pytest pattern, not shadowing.

import asyncio
import base64
from collections.abc import AsyncIterator
import json
from typing import Any, override

from aiogree import device_api_client, transport_mqtt
from aiogree.api import (
    POLLED_PROPS,
    AuxiliaryHeatMode,
    FanSpeed,
    GreeProp,
    HorizontalSwingMode,
    HumidityControlMode,
    InfoProp,
    OperationMode,
    OtherProps,
    SleepMode,
    TemperatureUnits,
    VerticalSwingMode,
)
from aiogree.cipher import GCM_ADD, CipherBase, CipherV2, EncryptionVersion
from aiogree.cloud_api import CLOUD_SERVERS, GreeRegion
from aiogree.device import GreeDevice
from aiogree.errors import (
    GreeBindingError,
    GreeConnectionError,
    GreeContinuousDryUnavailable,
    GreeEnergySavingUnavailable,
    GreeHumidityControlTargetUnavailable,
    GreeHumidityControlUnavailable,
    GreeProtocolError,
    GreeSleepUnavailable,
    GreeSmartDryUnavailable,
    GreeSmartHeatUnavailable,
    GreeTurboUnavailable,
)
from aiogree.features import Feature
from aiogree.features.comfort import AuxiliaryHeat, EnergySaving, Sleep, SmartHeat
from aiogree.features.fan import Fan, Quiet, Turbo
from aiogree.features.humidity import HumidityControl
from aiogree.features.mode import Mode
from aiogree.features.on_off import (
    AntiDirectBlow,
    FreshAir,
    Health,
    Light,
    LightSensor,
    UvLamp,
    XFan,
)
from aiogree.features.power import Beeper, Power
from aiogree.features.sensors import (
    CompressorFrequency,
    CompressorTemperature,
    EnergyTotal,
    Fault,
    Humidity,
    IndoorCoilTemperature,
    OutdoorCoilTemperature,
    OutdoorTemperature,
    RoomTemperature,
)
from aiogree.features.swing import HorizontalSwing, VerticalSwing
from aiogree.features.temperature import TargetTemperature, TemperatureUnit
from aiogree.transport_mqtt import GreeMqttTransport
from aiogree.transport_udp import GreeUdpTransport
import pytest

from .conftest import RecordingHandler
from .fakes.cloud import FakeGreeCloud
from .fakes.device import DEFAULT_MAC, DEFAULT_SESSION_KEY, FakeGreeDevice
from .fakes.mqtt import FakeMqttBroker, FakeMqttClient

# A unit that reports something for every property, so nothing is pruned by
# accident. The values are plausible ones from a real poll.
LIVE_VALUES: dict[str, Any] = {
    GreeProp.POWER.value: 1,
    GreeProp.OP_MODE.value: OperationMode.cool.value,
    GreeProp.FAN_SPEED.value: FanSpeed.auto.value,
    GreeProp.TARGET_TEMPERATURE_1.value: 21,
    GreeProp.TARGET_TEMPERATURE_BIT_1.value: 0,
    GreeProp.TARGET_TEMPERATURE_UNIT_1.value: TemperatureUnits.C.value,
    GreeProp.SENSOR_INDOOR_TEMPERATURE_1.value: 61,
    GreeProp.SENSOR_OUTSIDE_TEMPERATURE_1.value: 52,
    GreeProp.SENSOR_HUMIDITY_1.value: 55,
    GreeProp.FEATURE_HUMIDITY_CONTROL.value: HumidityControlMode.disabled.value,
    GreeProp.FEATURE_HUMIDITY_TARGET.value: 6,
    InfoProp.HID.value: "362001065279+U-CS532Z(LT)V3.75.bin",
    InfoProp.PROTOCOL_VERSION.value: "V1.2.1",
    InfoProp.DEVICE_NAME.value: "Study",
    InfoProp.MODEL_TYPE.value: 32768,
    InfoProp.VENDER.value: 1,
}


def read(device: GreeDevice, kind: type[Feature], name: str = "value") -> Any:
    """Read a feature as the old device property did: no feature reads as None.

    A feature is missing when the unit did not answer its columns at bind.
    """
    feature = device.features.get(kind)
    return None if feature is None else getattr(feature, name)


@pytest.fixture
async def unit() -> AsyncIterator[FakeGreeDevice]:
    """Start a fake unit that reports a full state."""
    fake = FakeGreeDevice()
    fake.values.update(LIVE_VALUES)
    await fake.start()
    try:
        yield fake
    finally:
        fake.close()


async def bind(unit: FakeGreeDevice) -> tuple[GreeDevice, GreeUdpTransport]:
    """Bind a device to a transport that points at the fake unit."""
    transport = GreeUdpTransport(unit.host, unit.port, max_retries=1, timeout=0.3)
    device = GreeDevice(name="Study", mac_addr=unit.mac)
    await device.bind_with_transport(
        local_controller_mac=unit.mac, local_transport=transport
    )
    return device, transport


@pytest.fixture
async def bound(unit: FakeGreeDevice) -> AsyncIterator[GreeDevice]:
    """Bind a device and run its info fetch and first poll."""
    device, transport = await bind(unit)
    try:
        yield device
    finally:
        await transport.disconnect()


@pytest.fixture
async def bound_sub_unit(unit: FakeGreeDevice) -> AsyncIterator[GreeDevice]:
    """Bind an indoor unit that sits behind the fake unit as its VRF gateway."""
    transport = GreeUdpTransport(unit.host, unit.port, max_retries=1, timeout=0.3)
    device = GreeDevice(name="Study VRF", mac_addr=f"{unit.mac}01")
    await device.bind_with_transport(
        local_controller_mac=unit.mac, local_transport=transport
    )
    try:
        yield device
    finally:
        await transport.disconnect()


#
# Bind and poll
#


async def test_bind_fetches_info_and_status(
    unit: FakeGreeDevice, bound: GreeDevice
) -> None:
    """A finished bind leaves the device available and knowing its firmware."""
    assert bound.is_bound
    assert bound.available
    assert bound.encryption_key == DEFAULT_SESSION_KEY
    assert bound.mac_address == unit.mac
    assert bound.unique_id == unit.mac
    assert bound.firmware_version == "3.75 (Protocol: 1.2.1)"
    assert bound.firmware_code == "362001065279 (UDP)"
    assert bound.features[Power].value is True


async def test_bind_without_a_transport_is_refused() -> None:
    """There is nothing to talk over."""
    device = GreeDevice(name="Study", mac_addr=DEFAULT_MAC)

    with pytest.raises(GreeBindingError, match="No transport provided"):
        await device.bind_with_transport()


async def test_bind_without_a_controller_mac_is_refused(
    unit: FakeGreeDevice, gree_logs: RecordingHandler
) -> None:
    """A transport with no controller MAC cannot be used, so no attempt is left."""
    transport = GreeUdpTransport(unit.host, unit.port, max_retries=1, timeout=0.3)
    device = GreeDevice(name="Study", mac_addr=unit.mac)

    try:
        with pytest.raises(GreeBindingError):
            await device.bind_with_transport(local_transport=transport)
    finally:
        await transport.disconnect()

    assert any(
        "No controller MAC provided for local transport" in line
        for line in gree_logs.messages()
    )


async def test_bind_fails_when_the_unit_never_answers(unit: FakeGreeDevice) -> None:
    """The error from the last attempt is what the caller gets."""
    unit.answer_bind = False
    transport = GreeUdpTransport(unit.host, unit.port, max_retries=1, timeout=0.3)
    device = GreeDevice(name="Study", mac_addr=unit.mac)

    try:
        with pytest.raises(GreeBindingError):
            await device.bind_with_transport(
                local_controller_mac=unit.mac, local_transport=transport
            )
    finally:
        await transport.disconnect()

    assert not device.is_bound


async def test_a_unit_that_drops_off_the_network_on_a_large_request_binds(
    unit: FakeGreeDevice, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 691: the column probe must not take the unit off the network.

    A request of 40 columns took a Wi-Fi module away for about 2 minutes, so
    the info fetch after the probe failed and the device was skipped at setup.
    """
    monkeypatch.setattr(device_api_client, "PROBE_TIMEOUT", 0.2)
    monkeypatch.setattr(device_api_client, "PROBE_TIMEOUT_LOCAL", 0.2)
    unit.max_columns = 25
    unit.crash_above = 35
    unit.crash_for = 5.0

    device, transport = await bind(unit)
    await transport.disconnect()

    assert device.is_bound
    assert device.available
    assert device.firmware_version == "3.75 (Protocol: 1.2.1)"


async def test_a_unit_that_answers_an_empty_status_is_not_pruned(
    unit: FakeGreeDevice, gree_logs: RecordingHandler
) -> None:
    """An empty status is a failed request, not proof that nothing is supported.

    Pruning on it would leave the device with nothing to poll for good, so the
    bind fails instead and Home Assistant retries later.
    """
    unit.max_columns = 0
    transport = GreeUdpTransport(unit.host, unit.port, max_retries=1, timeout=0.3)
    device = GreeDevice(name="Study", mac_addr=unit.mac)
    polled_before = set(device._state.polled_properties)  # noqa: SLF001

    try:
        with pytest.raises(GreeProtocolError, match="returned no status values"):
            await device.bind_with_transport(
                local_controller_mac=unit.mac, local_transport=transport
            )
    finally:
        await transport.disconnect()

    assert set(device._state.polled_properties) == polled_before  # noqa: SLF001
    assert not any(
        "is unsupported on this device" in line for line in gree_logs.messages()
    )


async def test_a_failed_first_status_takes_the_device_off_the_transport(
    unit: FakeGreeDevice,
) -> None:
    """The bind worked, but the first status read failed.

    Regression for issue 686: the device stayed on the transport, so the
    transport kept a connection that nothing used and never closed it.
    """
    unit.max_columns = 0
    transport = GreeUdpTransport(unit.host, unit.port, max_retries=1, timeout=0.3)
    device = GreeDevice(name="Study", mac_addr=unit.mac)

    try:
        with pytest.raises(GreeProtocolError, match="returned no status values"):
            await device.bind_with_transport(
                local_controller_mac=unit.mac, local_transport=transport
            )

        assert not device.is_bound
        assert not transport.connections
    finally:
        await transport.disconnect()


async def test_a_property_the_unit_does_not_answer_is_dropped(
    unit: FakeGreeDevice,
) -> None:
    """What the unit leaves out of its first status is never asked for again."""
    unit.unsupported_props = {GreeProp.FEAT_TURBO_MODE.value}
    device, transport = await bind(unit)

    try:
        assert not device.state.uses(GreeProp.FEAT_TURBO_MODE)
        assert device.state.uses(GreeProp.POWER)
    finally:
        await transport.disconnect()


async def test_a_poll_after_the_bind_asks_only_the_kept_props(
    unit: FakeGreeDevice,
) -> None:
    """A unit without a column limit gets every kept prop in one request.

    The props the bind dropped stay out of every later poll.
    """
    unit.unsupported_props = {GreeProp.FEAT_TURBO_MODE.value}
    device, transport = await bind(unit)

    try:
        unit.reset_record()
        await device.fetch_device_status()
    finally:
        await transport.disconnect()

    kept = {prop.value for prop in device._state.polled_properties}  # noqa: SLF001
    polls = [pack["cols"] for pack in unit.packs if pack.get("t") == "status"]
    assert len(polls) == 1
    assert set(polls[0]) == kept
    assert GreeProp.FEAT_TURBO_MODE.value not in polls[0]


async def test_an_info_reply_with_a_value_missing_still_binds(
    unit: FakeGreeDevice,
) -> None:
    """Some GCM units name more info columns than they send values for.

    The values cannot be matched to the names, so the device asks for the info
    again, one column at a time. The column without a value is left out, and
    the other columns keep their own values.
    """
    unit.unsupported_props = {
        InfoProp.BC.value,
        InfoProp.MODEL_NEW.value,
        InfoProp.MID_TYPE.value,
        InfoProp.BUS.value,
    }
    unit.valueless_props = {InfoProp.SERVER.value}
    device, transport = await bind(unit)

    try:
        assert device.is_bound
        assert device.firmware_version == "3.75 (Protocol: 1.2.1)"
        assert device.firmware_code == "362001065279 (UDP)"
        assert InfoProp.SERVER not in device._state.info  # noqa: SLF001

        info_requests = [
            pack["cols"]
            for pack in unit.packs
            if pack.get("t") == "status" and InfoProp.HID.value in pack["cols"]
        ]
        assert len(info_requests[0]) == len(InfoProp)
        assert info_requests[1:] == [[InfoProp.HID.value]]
    finally:
        await transport.disconnect()


BC_PLACEHOLDER = "<bc: sixteen 0xFF bytes>"


class NonUtf8InfoReplyDevice(FakeGreeDevice):
    """A V2 unit whose device-info reply holds 16 0xFF bytes in "bc" (issue 677).

    Seen on firmware 3.73, protocol 2.0.0, next to the same bytes in the scan
    reply. The component's cipher only encrypts text, so this fake encrypts
    the raw bytes itself.
    """

    @override
    def _wrap(self, pack: dict[str, Any], cipher: CipherBase) -> dict[str, Any]:
        """Encrypt a pack that holds the placeholder with 0xFF bytes in its place."""
        text = json.dumps(pack)
        if BC_PLACEHOLDER not in text or not isinstance(cipher, CipherV2):
            return super()._wrap(pack, cipher)

        raw = text.encode().replace(BC_PLACEHOLDER.encode(), b"\xff" * 16)
        encryptor = cipher._create_cipher().encryptor()  # noqa: SLF001
        encryptor.authenticate_additional_data(GCM_ADD)
        encrypted = encryptor.update(raw) + encryptor.finalize()
        envelope = super()._wrap(pack, cipher)
        envelope["pack"] = base64.b64encode(encrypted).decode()
        envelope["tag"] = base64.b64encode(encryptor.tag).decode()
        return envelope


async def test_an_info_reply_with_bytes_that_are_not_utf8_still_binds(
    gree_logs: RecordingHandler,
) -> None:
    """The device-info reply of a V2 unit can hold 0xFF bytes in "bc" (issue 677).

    The bad bytes become U+FFFD, the other info columns keep their values, and
    the device does not fall back to asking one column at a time.
    """
    unit = NonUtf8InfoReplyDevice(encryption_version=EncryptionVersion.V2)
    unit.values.update(LIVE_VALUES)
    unit.values[InfoProp.BC.value] = BC_PLACEHOLDER
    await unit.start()
    try:
        device, transport = await bind(unit)
        try:
            assert device.is_bound
            assert device._state.info[InfoProp.BC] == "\ufffd" * 16  # noqa: SLF001
            assert device.firmware_version == "3.75 (Protocol: 1.2.1)"

            info_requests = [
                pack["cols"]
                for pack in unit.packs
                if pack.get("t") == "status" and InfoProp.HID.value in pack["cols"]
            ]
            assert len(info_requests) == 1
            replaced = [
                record
                for record in gree_logs.records
                if "is not valid UTF-8" in record.getMessage()
            ]
            assert len(replaced) == 1
        finally:
            await transport.disconnect()
    finally:
        unit.close()


async def test_only_the_sensor_that_reports_is_kept(unit: FakeGreeDevice) -> None:
    """A unit exposes the same sensor under several names, most of them zero."""
    device, transport = await bind(unit)

    try:
        assert device.state.uses(GreeProp.SENSOR_INDOOR_TEMPERATURE_1)
        assert not device.state.uses(GreeProp.SENSOR_INDOOR_TEMPERATURE_2)
    finally:
        await transport.disconnect()


async def test_the_room_temperature_prefers_temsen(unit: FakeGreeDevice) -> None:
    """A unit that answers both room columns shows TemSen (issue 592).

    In Heat, EnvTem reads about 3 degrees above TemSen. The unit regulates on
    TemSen, and the Gree app shows it, so the room and the target agree.
    """
    unit.values.update({"TemSen": 61, "EnvTem": 64})
    device, transport = await bind(unit)

    try:
        assert device.features[RoomTemperature].value == 21
        assert device.state.uses(GreeProp("TemSen"))
        assert not device.state.uses(GreeProp("EnvTem"))
    finally:
        await transport.disconnect()


async def test_the_room_temperature_falls_back_to_envtem(
    unit: FakeGreeDevice,
) -> None:
    """A unit that answers TemSen with 0 shows EnvTem."""
    unit.values.update({"TemSen": 0, "EnvTem": 64})
    device, transport = await bind(unit)

    try:
        assert device.features[RoomTemperature].value == 24
        assert device.state.uses(GreeProp("EnvTem"))
        assert not device.state.uses(GreeProp("TemSen"))
    finally:
        await transport.disconnect()


async def test_a_temsen_that_cannot_be_the_room_gives_way_to_envtem(
    unit: FakeGreeDevice,
) -> None:
    """A unit that answers TemSen with a constant 8 shows EnvTem.

    Seen on a U-WB05RT13V1.45 module: TemSen is always 8, EnvTem is the room.
    """
    unit.values.update({"TemSen": 8, "EnvTem": 67})
    device, transport = await bind(unit)

    try:
        assert device.features[RoomTemperature].value == 27
        assert device.state.uses(GreeProp("EnvTem"))
        assert not device.state.uses(GreeProp("TemSen"))
    finally:
        await transport.disconnect()


async def test_a_low_temsen_without_the_offset_is_kept(
    unit: FakeGreeDevice,
) -> None:
    """Both columns without the offset can be low, so TemSen stays."""
    unit.values.update({"TemSen": 18, "EnvTem": 19})
    device, transport = await bind(unit)

    try:
        assert device.features[RoomTemperature].value == 18
        assert device.state.uses(GreeProp("TemSen"))
    finally:
        await transport.disconnect()


async def test_the_outdoor_temperature_prefers_temssenout(
    unit: FakeGreeDevice,
) -> None:
    """A unit that answers both outdoor columns shows TemsSenOut (issue 592)."""
    unit.values.update({"TemSen": 61, "TemsSenOut": 45, "OutEnvTem": 52})
    device, transport = await bind(unit)

    try:
        assert device.features[OutdoorTemperature].value == 5
        assert not device.state.uses(GreeProp("OutEnvTem"))
    finally:
        await transport.disconnect()


async def test_the_outdoor_temperature_falls_back_to_outenvtem(
    unit: FakeGreeDevice,
) -> None:
    """A unit that answers TemsSenOut with 0 shows OutEnvTem."""
    unit.values.update({"TemSen": 61, "TemsSenOut": 0, "OutEnvTem": 52})
    device, transport = await bind(unit)

    try:
        assert device.features[OutdoorTemperature].value == 12
        assert not device.state.uses(GreeProp("TemsSenOut"))
    finally:
        await transport.disconnect()


async def test_a_sensor_that_reports_celsius_plus_forty_is_corrected(
    bound: GreeDevice,
) -> None:
    """61 indoors is not real. The resolver takes the offset off."""
    assert bound.features[RoomTemperature].value == 21
    assert bound.features[OutdoorTemperature].value == 12
    assert bound.features[Humidity].value == 55


#
# Outdoor temperature offset
#
# The outdoor sensor has a wide window (-40 to 60 degrees), so most values fit
# both readings. While undecided, it follows the room sensor, and assumes the
# offset when the room sensor is undecided too. Each test reads the outdoor
# value first, because each sensor entity reads its own property and the order
# in a poll is not fixed.


async def outdoor_unit(
    unit: FakeGreeDevice, room_raw: int, outdoor_raw: int
) -> tuple[GreeDevice, GreeUdpTransport]:
    """Bind a unit with the given raw room and outdoor values."""
    unit.values.update(
        {
            GreeProp.SENSOR_INDOOR_TEMPERATURE_1.value: room_raw,
            GreeProp.SENSOR_OUTSIDE_TEMPERATURE_1.value: outdoor_raw,
        }
    )
    return await bind(unit)


async def test_outdoor_follows_a_room_sensor_with_the_offset(
    unit: FakeGreeDevice,
) -> None:
    """The report on PR 587: raw 39 outdoors is -1 degrees, not 39.

    39 fits the outdoor window with and without the offset. The room sensor at
    62 can only have the offset (62 degrees indoors is not real).
    """
    device, transport = await outdoor_unit(unit, room_raw=62, outdoor_raw=39)

    try:
        assert device.features[OutdoorTemperature].value == -1
        assert device.features[RoomTemperature].value == 22
    finally:
        await transport.disconnect()


async def test_outdoor_follows_a_room_sensor_without_the_offset(
    unit: FakeGreeDevice,
) -> None:
    """A unit like the one in issue 246 sends plain Celsius.

    A room sensor at 22 cannot have the offset (that would be -18 degrees
    indoors), so outdoor 30 is 30, also on a hot day with 55.
    """
    device, transport = await outdoor_unit(unit, room_raw=22, outdoor_raw=30)

    try:
        assert device.features[OutdoorTemperature].value == 30
        assert device.features[RoomTemperature].value == 22

        unit.values[GreeProp.SENSOR_OUTSIDE_TEMPERATURE_1.value] = 55
        await device.fetch_device_status()
        assert device.features[OutdoorTemperature].value == 55
    finally:
        await transport.disconnect()


async def test_outdoor_assumes_the_offset_while_the_room_is_undecided(
    unit: FakeGreeDevice,
) -> None:
    """Room 30 fits both readings, so the room keeps "no offset".

    The outdoor sensor assumes the offset instead, so outdoor 30 is -10.
    """
    device, transport = await outdoor_unit(unit, room_raw=30, outdoor_raw=30)

    try:
        assert device.features[OutdoorTemperature].value == -10
        assert device.features[RoomTemperature].value == 30
    finally:
        await transport.disconnect()


async def test_an_outdoor_zero_does_not_decide(unit: FakeGreeDevice) -> None:
    """Raw 0 is -40 degrees with the offset, so it fits the window both ways.

    The resolver keeps its lowest value until the next start. If raw 0 decided
    "no offset", raw 39 would show 39 again.
    """
    device, transport = await outdoor_unit(unit, room_raw=62, outdoor_raw=39)

    try:
        unit.values[GreeProp.SENSOR_OUTSIDE_TEMPERATURE_1.value] = 0
        await device.fetch_device_status()
        assert device.features[OutdoorTemperature].value == -40

        unit.values[GreeProp.SENSOR_OUTSIDE_TEMPERATURE_1.value] = 39
        await device.fetch_device_status()
        assert device.features[OutdoorTemperature].value == -1
    finally:
        await transport.disconnect()


#
# Compressor telemetry
#

# A unit that reports compressor telemetry while its compressor runs. The
# temperatures carry the offset of 40, as the room sensor of this unit does.
COMPRESSOR_VALUES: dict[str, Any] = {
    GreeProp.SENSOR_COMPRESSOR_FREQUENCY.value: 58,
    GreeProp.SENSOR_COMPRESSOR_TEMPERATURE.value: 115,
    GreeProp.SENSOR_INDOOR_COIL_TEMPERATURE.value: 48,
    GreeProp.SENSOR_OUTDOOR_COIL_TEMPERATURE.value: 85,
}
COMPRESSOR_PROPS = [
    GreeProp.SENSOR_COMPRESSOR_FREQUENCY,
    GreeProp.SENSOR_COMPRESSOR_TEMPERATURE,
    GreeProp.SENSOR_INDOOR_COIL_TEMPERATURE,
    GreeProp.SENSOR_OUTDOOR_COIL_TEMPERATURE,
]


async def test_a_unit_without_compressor_columns_has_no_compressor_data(
    unit: FakeGreeDevice,
) -> None:
    """The dev unit leaves the columns out. Nothing is kept or shown."""
    unit.unsupported_props = {prop.value for prop in COMPRESSOR_PROPS}
    device, transport = await bind(unit)

    try:
        for prop in COMPRESSOR_PROPS:
            assert not device.state.uses(prop)
            assert prop not in device._state.polled_properties  # noqa: SLF001
        assert device.features.used(CompressorFrequency) is None
        assert read(device, CompressorFrequency) is None
        assert read(device, CompressorFrequency, "running") is None
        assert read(device, CompressorTemperature) is None
        assert read(device, IndoorCoilTemperature) is None
        assert read(device, OutdoorCoilTemperature) is None
    finally:
        await transport.disconnect()


async def test_a_unit_without_compressor_columns_logs_nothing_about_them(
    unit: FakeGreeDevice, gree_logs: RecordingHandler
) -> None:
    """A poll does not look for a frequency that the unit does not send.

    Before, every poll logged that CompressorFqy was not found (5.0.3).
    """
    unit.unsupported_props = {prop.value for prop in COMPRESSOR_PROPS}
    device, transport = await bind(unit)

    try:
        gree_logs.records.clear()
        await device.fetch_device_status()
        await device.fetch_device_status()
        assert not [line for line in gree_logs.messages() if "CompressorFqy" in line]
    finally:
        await transport.disconnect()


async def test_compressor_temperatures_that_answer_zero_are_dropped(
    bound: GreeDevice,
) -> None:
    """A unit that answers 0 for every compressor column keeps only the frequency.

    A temperature of 0 is not a value. The frequency is 0 while the compressor
    rests, so the column is kept, and the user decides with the feature
    Compressor Running. A 0 means "stopped" (issue 687).
    """
    for prop in COMPRESSOR_PROPS:
        if prop is GreeProp.SENSOR_COMPRESSOR_FREQUENCY:
            assert bound.state.uses(prop)
        else:
            assert not bound.state.uses(prop)
    assert bound.features[CompressorFrequency].running is False


async def test_a_running_compressor_is_reported(unit: FakeGreeDevice) -> None:
    """Every column with a value is kept, and the offset of 40 comes off."""
    unit.values.update(COMPRESSOR_VALUES)
    device, transport = await bind(unit)

    try:
        for prop in COMPRESSOR_PROPS:
            assert device.state.uses(prop)
        assert device.features[CompressorFrequency].used()
        assert device.features[CompressorFrequency].value == 58
        assert device.features[CompressorFrequency].running is True
        assert device.features[CompressorTemperature].value == 75
        assert device.features[IndoorCoilTemperature].value == 8
        assert device.features[OutdoorCoilTemperature].value == 45
    finally:
        await transport.disconnect()


async def test_a_stopped_compressor_at_bind_keeps_its_frequency(
    unit: FakeGreeDevice,
) -> None:
    """The frequency is 0 while the compressor rests, which is not "missing".

    The unit reports a compressor temperature, so it has telemetry. Its
    frequency is kept. A 0 means stopped at once (issue 687), so the
    compressor is stopped at bind, running once it starts, and stopped when
    it rests again.
    """
    unit.values.update(
        {
            GreeProp.SENSOR_COMPRESSOR_FREQUENCY.value: 0,
            GreeProp.SENSOR_COMPRESSOR_TEMPERATURE.value: 62,
        }
    )
    device, transport = await bind(unit)

    try:
        assert device.features[CompressorFrequency].used()
        assert device.features[CompressorFrequency].value == 0
        assert not device.features[CompressorFrequency].seen
        assert device.features[CompressorFrequency].running is False
        assert device.state.uses(GreeProp.SENSOR_COMPRESSOR_TEMPERATURE)
        assert not device.state.uses(GreeProp.SENSOR_INDOOR_COIL_TEMPERATURE)

        unit.values[GreeProp.SENSOR_COMPRESSOR_FREQUENCY.value] = 40
        await device.fetch_device_status()
        assert device.features[CompressorFrequency].seen
        assert device.features[CompressorFrequency].running is True

        unit.values[GreeProp.SENSOR_COMPRESSOR_FREQUENCY.value] = 0
        await device.fetch_device_status()
        assert device.features[CompressorFrequency].running is False
    finally:
        await transport.disconnect()


async def test_a_frequency_that_stays_zero_reads_as_stopped(
    unit: FakeGreeDevice,
) -> None:
    """Issue 615: some units answer CompressorFqy with 0, also while they heat.

    The unit is on in Heat (Pow 1, Mod 4) and its compressor temperature rises,
    but the frequency stays 0. The device trusts the 0 (issue 687), because
    the user chose the feature Compressor Running. The flag
    CompressorFrequency.seen stays False, so the coordinator can still raise
    its repair issue.
    """
    unit.values.update(
        {
            GreeProp.POWER.value: 1,
            GreeProp.OP_MODE.value: 4,
            GreeProp.SENSOR_COMPRESSOR_FREQUENCY.value: 0,
            GreeProp.SENSOR_COMPRESSOR_TEMPERATURE.value: 47,
        }
    )
    device, transport = await bind(unit)

    try:
        assert device.features[CompressorFrequency].used()
        assert device.features[CompressorFrequency].value == 0
        assert device.features[CompressorFrequency].running is False

        for raw_c in (60, 74):
            unit.values[GreeProp.SENSOR_COMPRESSOR_TEMPERATURE.value] = raw_c
            await device.fetch_device_status()
            assert device.features[CompressorTemperature].value == raw_c - 40
            assert device.features[CompressorFrequency].value == 0
            assert not device.features[CompressorFrequency].seen
            assert device.features[CompressorFrequency].running is False
    finally:
        await transport.disconnect()


async def test_a_zero_frequency_without_a_temperature_is_kept(
    unit: FakeGreeDevice,
) -> None:
    """An answered frequency column is kept, with or without a temperature.

    Whether the unit really reports it is the choice of the user, with the
    feature Compressor Running. A 0 means the compressor is stopped.
    """
    unit.values[GreeProp.SENSOR_COMPRESSOR_FREQUENCY.value] = 0
    device, transport = await bind(unit)

    try:
        assert device.features[CompressorFrequency].used()
        assert not device.state.uses(GreeProp.SENSOR_COMPRESSOR_TEMPERATURE)
        assert device.features[CompressorFrequency].running is False
    finally:
        await transport.disconnect()


async def test_telemetry_temperatures_follow_the_room_sensor_offset(
    unit: FakeGreeDevice,
) -> None:
    """An undecided coil value takes the offset decision of the room sensor.

    48 fits the coil window with and without the offset. A room sensor at 20
    cannot have the offset (that would be -20 degrees), so 48 is 48.
    """
    unit.values.update(
        {
            GreeProp.SENSOR_INDOOR_TEMPERATURE_1.value: 20,
            GreeProp.SENSOR_INDOOR_COIL_TEMPERATURE.value: 48,
        }
    )
    device, transport = await bind(unit)

    try:
        assert device.features[RoomTemperature].value == 20
        assert device.features[IndoorCoilTemperature].value == 48
    finally:
        await transport.disconnect()


async def test_a_telemetry_zero_after_a_power_cut_is_not_a_reading(
    unit: FakeGreeDevice,
) -> None:
    """Issue 699: a unit that starts up answers 0 until it has a reading.

    With the offset, raw 0 is -40 degrees. The resolver keeps its lowest value
    until the next start, so a 0 there decided "no offset" for good, and the
    coil showed 81 degrees instead of 41.
    """
    unit.values.update(
        {
            GreeProp.SENSOR_INDOOR_TEMPERATURE_1.value: 62,
            GreeProp.SENSOR_COMPRESSOR_TEMPERATURE.value: 72,
            GreeProp.SENSOR_INDOOR_COIL_TEMPERATURE.value: 72,
            GreeProp.SENSOR_OUTDOOR_COIL_TEMPERATURE.value: 42,
        }
    )
    device, transport = await bind(unit)

    try:
        for compressor, indoor_coil, outdoor_coil, expected in (
            (0, 0, 0, (None, None, None)),
            (74, 62, 41, (34, 22, 1)),
            (83, 81, 38, (43, 41, -2)),
        ):
            unit.values.update(
                {
                    GreeProp.SENSOR_COMPRESSOR_TEMPERATURE.value: compressor,
                    GreeProp.SENSOR_INDOOR_COIL_TEMPERATURE.value: indoor_coil,
                    GreeProp.SENSOR_OUTDOOR_COIL_TEMPERATURE.value: outdoor_coil,
                }
            )
            await device.fetch_device_status()
            assert (
                device.features[CompressorTemperature].value,
                device.features[IndoorCoilTemperature].value,
                device.features[OutdoorCoilTemperature].value,
            ) == expected
    finally:
        await transport.disconnect()


async def test_a_telemetry_zero_without_the_offset_is_zero_degrees(
    unit: FakeGreeDevice,
) -> None:
    """A unit that sends plain Celsius can have a coil at 0 degrees."""
    unit.values.update(
        {
            GreeProp.SENSOR_INDOOR_TEMPERATURE_1.value: 20,
            GreeProp.SENSOR_OUTDOOR_COIL_TEMPERATURE.value: 5,
        }
    )
    device, transport = await bind(unit)

    try:
        unit.values[GreeProp.SENSOR_OUTDOOR_COIL_TEMPERATURE.value] = 0
        await device.fetch_device_status()
        assert device.features[OutdoorCoilTemperature].value == 0
    finally:
        await transport.disconnect()


async def test_the_indoor_coil_is_not_the_room_temperature(
    unit: FakeGreeDevice,
) -> None:
    """InEvaTem is the coil. The room temperature still comes from TemSen.

    The fake answers the frequency with 0, so the compressor is stopped
    (issue 687).
    """
    unit.values[GreeProp.SENSOR_INDOOR_COIL_TEMPERATURE.value] = 48
    device, transport = await bind(unit)

    try:
        assert device.features[RoomTemperature].value == 21
        assert device.features[IndoorCoilTemperature].value == 8
        assert device.features[CompressorFrequency].running is False
    finally:
        await transport.disconnect()


async def test_push_sends_only_what_changed(
    unit: FakeGreeDevice, bound: GreeDevice
) -> None:
    """A push carries the pending values plus the forced beeper columns."""
    bound.features[Power].set(False)
    unit.reset_record()

    await bound.push_device_status()

    commands = [pack for pack in unit.packs if pack.get("t") == "cmd"]
    assert len(commands) == 1
    assert set(commands[0]["opt"]) == {
        GreeProp.POWER.value,
        GreeProp.BEEPER.value,
        GreeProp.BEEPER_NEW.value,
    }
    assert unit.values[GreeProp.POWER.value] == 0


async def test_push_without_a_change_sends_nothing(
    unit: FakeGreeDevice, bound: GreeDevice, gree_logs: RecordingHandler
) -> None:
    """Sending the value the unit already has is pointless."""
    unit.reset_record()

    await bound.push_device_status()

    assert [pack for pack in unit.packs if pack.get("t") == "cmd"] == []
    assert any("No changes in properties" in line for line in gree_logs.messages())


async def test_the_beeper_setting_is_forced_on_every_push(
    unit: FakeGreeDevice, bound: GreeDevice
) -> None:
    """A remote turns the beeper back on, so the component sends it every time."""
    bound.features[Beeper].set(True)
    bound.features[Power].set(False)
    unit.reset_record()

    await bound.push_device_status()

    command = next(pack for pack in unit.packs if pack.get("t") == "cmd")
    values = dict(zip(command["opt"], command["p"], strict=True))
    assert values[GreeProp.BEEPER.value] == 0
    assert values[GreeProp.BEEPER_NEW.value] == 1
    assert bound.features[Beeper].value is True


async def test_a_standalone_unit_confirms_a_command_on_the_first_read(
    unit: FakeGreeDevice, bound: GreeDevice
) -> None:
    """The read right after the command already shows the new value."""
    bound.features[Power].set(False)

    await bound.push_device_status()

    assert not bound.has_held_values
    assert bound.features[Power].value is False
    assert bound.gather_diagnostics()["state_held"] == {}


async def test_a_stale_read_after_a_command_keeps_the_sent_value(
    unit: FakeGreeDevice, bound_sub_unit: GreeDevice
) -> None:
    """A VRF gateway answers from its cache for a while. The UI must not flip back."""
    bound = bound_sub_unit
    unit.stale_reads_after_cmd = 100
    bound.features[Power].set(False)

    await bound.push_device_status()

    assert unit.values[GreeProp.POWER.value] == 0
    assert bound.has_held_values
    assert bound.features[Power].value is False
    assert bound.gather_diagnostics()["state_held"] == {GreeProp.POWER.value: 0}

    await bound.fetch_device_status()

    assert bound.features[Power].value is False

    unit.catch_up()
    await bound.fetch_device_status()

    assert not bound.has_held_values
    assert bound.features[Power].value is False


async def test_a_command_the_unit_ignores_stays_held_until_the_ttl(
    unit: FakeGreeDevice, bound_sub_unit: GreeDevice
) -> None:
    """The unit acknowledges but keeps its old value. That is never a confirmation.

    What happens when the TTL runs out is tested in test_device_state.py with a
    fake clock.
    """
    bound = bound_sub_unit
    unit.apply_commands = False
    bound.features[Power].set(False)

    await bound.push_device_status()

    assert unit.values[GreeProp.POWER.value] == 1
    assert bound.has_held_values
    assert bound.features[Power].value is False


async def test_a_unit_that_is_not_behind_a_gateway_is_never_held(
    unit: FakeGreeDevice, bound: GreeDevice, gree_logs: RecordingHandler
) -> None:
    """Only sub-units are held. Other units behave as before the hold existed."""
    assert not bound.is_sub_unit
    unit.stale_reads_after_cmd = 100
    bound.features[Power].set(False)

    await bound.push_device_status()

    assert not bound.has_held_values
    assert bound.features[Power].value is True
    assert any(
        "The read right after the command reports Pow=1, but 0 was sent" in line
        and "sub-unit: False" in line
        for line in gree_logs.messages()
    )


async def test_a_value_the_unit_corrects_shows_at_once(
    unit: FakeGreeDevice, bound: GreeDevice
) -> None:
    """A unit that refuses a value reports its own one, and the UI follows it.

    For example a swing mode the unit does not support: it answers with a valid
    one, and there is no hold that keeps the refused value on screen.
    """
    unit.apply_commands = False
    bound.features[Power].set(False)

    await bound.push_device_status()

    assert not bound.has_held_values
    assert bound.features[Power].value is True


async def test_a_poll_that_gets_no_answer_raises(
    unit: FakeGreeDevice, bound: GreeDevice
) -> None:
    """The coordinator needs to hear about it, so the entity goes unavailable."""
    unit.answer_status = False

    with pytest.raises(GreeConnectionError):
        await bound.fetch_device_status()


def command_values(unit: FakeGreeDevice) -> list[dict[str, int]]:
    """Return the values of every command the unit got, in order."""
    return [
        dict(zip(pack["opt"], pack["p"], strict=True))
        for pack in unit.packs
        if pack.get("t") == "cmd"
    ]


async def test_a_failed_command_leaves_nothing_pending(
    unit: FakeGreeDevice, bound: GreeDevice
) -> None:
    """The entities show what the unit reports, not the value that failed."""
    unit.silent_cmd_values = {GreeProp.POWER.value: {0}}
    bound.features[Power].set(False)

    with pytest.raises(GreeConnectionError):
        await bound.push_device_status()

    assert bound.gather_diagnostics()["state_pending"] == {}
    assert bound.features[Power].value is True


async def test_a_failed_command_does_not_ride_along_in_the_next_one(
    unit: FakeGreeDevice, bound: GreeDevice
) -> None:
    """The next command only holds its own change, so it is not refused too.

    Seen in issue 633: once a command with Quiet failed, every later command
    still held Quiet and got no answer either.
    """
    unit.silent_cmd_values = {GreeProp.FEAT_QUIET_MODE.value: {1, 2}}
    bound.features[Quiet].set(True)
    with pytest.raises(GreeConnectionError):
        await bound.push_device_status()
    unit.reset_record()

    bound.features[Power].set(False)
    await bound.push_device_status()

    commands = command_values(unit)
    assert len(commands) == 1
    assert GreeProp.FEAT_QUIET_MODE.value not in commands[0]
    assert GreeProp.FEAT_TURBO_MODE.value not in commands[0]
    assert unit.values[GreeProp.POWER.value] == 0


async def test_a_value_set_while_a_command_fails_is_kept(
    unit: FakeGreeDevice, bound: GreeDevice
) -> None:
    """A newer value for the same prop is not the one that failed, so it stays."""
    unit.silent_cmd_values = {GreeProp.POWER.value: {0}}
    bound.features[Power].set(False)

    push = asyncio.create_task(bound.push_device_status())
    for _ in range(100):
        if command_values(unit):
            break
        await asyncio.sleep(0.01)
    assert command_values(unit), "the command never reached the unit"
    bound.features[Power].set(True)

    with pytest.raises(GreeConnectionError):
        await push

    assert bound.gather_diagnostics()["state_pending"] == {GreeProp.POWER.value: 1}


async def test_the_values_of_a_failed_command_can_be_sent_again(
    unit: FakeGreeDevice, bound: GreeDevice
) -> None:
    """The coordinator sends them again after it found a new IP address."""
    unit.silent_cmd_values = {GreeProp.POWER.value: {0}}
    bound.features[Power].set(False)
    with pytest.raises(GreeConnectionError):
        await bound.push_device_status()
    unit.silent_cmd_values = {}
    unit.reset_record()

    bound.requeue_failed_values()
    await bound.push_device_status()

    commands = command_values(unit)
    assert len(commands) == 1
    assert commands[0][GreeProp.POWER.value] == 0
    assert unit.values[GreeProp.POWER.value] == 0


async def test_unbind(unit: FakeGreeDevice, bound: GreeDevice) -> None:
    """After an unbind the device is no longer available."""
    await bound.unbind_device()

    assert not bound.is_bound
    assert not bound.available


async def test_diagnostics_redact_the_key(bound: GreeDevice) -> None:
    """Diagnostics are attached to issues, so no key may be in them."""
    data = bound.gather_diagnostics()

    assert data["info"]["key"] == "V1sT9[redacted]"
    assert DEFAULT_SESSION_KEY not in str(data)
    assert data["info"]["mac"] == DEFAULT_MAC
    assert data["state"]


#
# The status read at bind over the cloud
#
# The Gree cloud can send one reply two or three times, so a late copy of an
# earlier reply can answer the status read at bind (issue 649). Over MQTT the
# bind reads the status twice and keeps what either read answered.
#


@pytest.fixture
def broker(monkeypatch: pytest.MonkeyPatch) -> FakeMqttBroker:
    """Put a fake Gree broker in place of `aiomqtt.Client`."""
    fake = FakeMqttBroker()
    monkeypatch.setattr(transport_mqtt.aiomqtt, "Client", fake.client)
    return fake


async def bind_over_mqtt(
    broker: FakeMqttBroker, unit: FakeGreeDevice, device: GreeDevice | None = None
) -> tuple[GreeDevice, GreeMqttTransport]:
    """Bind a device to the fake unit over the cloud."""
    broker.add(unit)
    mqtt = GreeMqttTransport(user_id="1", token="t", region=GreeRegion.EU, timeout=0.5)
    if device is None:
        device = GreeDevice(name="Study", mac_addr=unit.mac)
    try:
        await device.bind_with_transport(
            mqtt_controller_mac=unit.mac, mqtt_transport=mqtt
        )
    except BaseException:
        await mqtt.disconnect()
        raise
    return device, mqtt


def is_full_status_read(pack: dict[str, Any]) -> bool:
    """Tell the full status read from the column probe and the info read.

    The probe asks Pow and throw-away names, and the info read asks the info
    columns. Only the full read asks Mod.
    """
    return pack.get("t") == "status" and GreeProp.OP_MODE.value in pack["cols"]


def full_status_reads(unit: FakeGreeDevice) -> int:
    """Count the full status reads the unit got."""
    return sum(1 for pack in unit.packs if is_full_status_read(pack))


async def test_a_bind_over_udp_reads_the_status_once(
    unit: FakeGreeDevice, bound: GreeDevice
) -> None:
    """A LAN reply cannot be a late copy, so one read is enough."""
    assert full_status_reads(unit) == 1


async def test_a_bind_over_mqtt_reads_the_status_twice(
    unit: FakeGreeDevice, broker: FakeMqttBroker
) -> None:
    """Over the cloud the second read covers a first read that got a copy."""
    device, mqtt = await bind_over_mqtt(broker, unit)

    try:
        assert full_status_reads(unit) == 2
        assert device.state.uses(GreeProp.OP_MODE)
    finally:
        await mqtt.disconnect()


async def test_a_late_copy_at_bind_does_not_drop_the_props(
    unit: FakeGreeDevice, broker: FakeMqttBroker
) -> None:
    """Issue 649: a copy of a probe reply answered the status read at bind.

    The copy names only Pow, which the read asked too, so the reply check
    takes it. The real reply comes after it and finds no request waiting.
    With one read, every prop but Pow was dropped at bind.
    """
    broker.send_before(
        is_full_status_read,
        {"t": "dat", "mac": unit.mac, "r": 200, "cols": ["Pow"], "dat": [0]},
    )
    device, mqtt = await bind_over_mqtt(broker, unit)

    try:
        assert not broker.extra_replies
        assert device.state.uses(GreeProp.OP_MODE)
        assert device.state.uses(GreeProp.TARGET_TEMPERATURE_1)
        assert device.state.uses(GreeProp.SENSOR_INDOOR_TEMPERATURE_1)
        assert device.features[Mode].value == OperationMode.cool
        assert device.features[Power].value is True
    finally:
        await mqtt.disconnect()


def is_bus_voltage_read(pack: dict[str, Any]) -> bool:
    """Tell the busVol request of the info sweep, the last request before the status."""
    return pack.get("t") == "status" and pack.get("cols") == [InfoProp.BUS.value]


async def test_a_copy_of_an_empty_reply_at_bind_does_not_fail_the_bind(
    unit: FakeGreeDevice, broker: FakeMqttBroker, gree_logs: RecordingHandler
) -> None:
    """Replay of a gree_custom 5.0.9 log: the bind failed on a copy of an empty reply.

    One info column has no value, so the info is asked one column at a time.
    busVol comes last, and this unit does not know it, so its reply is empty.
    The cloud sends that reply again 7 ms after the full status read at bind.
    An empty reply names no column, so the reply check takes it. The cloud
    sends a reply up to three times, so here a copy reaches both status
    reads. Without the settle window, both reads took the copy and the bind
    failed with "returned no status values".

    With it, the first read holds the copy and takes the real reply. The
    second read holds its copy too. Its real reply is the same as the reply
    to the first read, so it is a possible copy as well. It replaces the held
    copy, because it came later, and the read takes it after the settle delay.
    """
    unit.valueless_props = {InfoProp.SERVER.value}
    unit.unsupported_props = {InfoProp.BUS.value}
    broker.send_copy_before(is_full_status_read, is_bus_voltage_read)
    broker.send_copy_before(is_full_status_read, is_bus_voltage_read)
    device, mqtt = await bind_over_mqtt(broker, unit)

    try:
        assert not broker.extra_replies
        assert device.state.uses(GreeProp.POWER)
        assert device.state.uses(GreeProp.OP_MODE)
        assert device.state.uses(GreeProp.TARGET_TEMPERATURE_1)
        assert device.features[Mode].value == OperationMode.cool
        assert device.features[Power].value is True
        assert device.features[TargetTemperature].value == 21
    finally:
        await mqtt.disconnect()

    messages = gree_logs.messages()
    assert any("Holding MQTT response" in line for line in messages)
    assert any("instead of the held one" in line for line in messages)


async def test_a_late_bind_reply_copy_does_not_fail_the_first_probe(
    unit: FakeGreeDevice, broker: FakeMqttBroker
) -> None:
    """Issue 649: the bind reply came twice, and the copy failed the first probe.

    The copy is encrypted with the generic key, as every bind reply. A failed
    probe starts a search below it, so a probe of every step and nothing more
    means that no probe failed.
    """
    broker.send_before(
        lambda pack: pack.get("t") == "status" and "X00" in pack["cols"],
        {"t": "bindok", "mac": unit.mac, "key": unit.session_key},
        generic_key=True,
    )
    device, mqtt = await bind_over_mqtt(broker, unit)

    try:
        assert not broker.extra_replies
        probes = [
            pack
            for pack in unit.packs
            if pack.get("t") == "status" and "X00" in pack["cols"]
        ]
        assert [len(pack["cols"]) for pack in probes] == [
            10,
            20,
            30,
            40,
            len(POLLED_PROPS),
        ]
        assert device.state.uses(GreeProp.OP_MODE)
    finally:
        await mqtt.disconnect()


@pytest.mark.parametrize("error", [GreeConnectionError, GreeProtocolError])
async def test_a_failed_second_read_keeps_the_first_read(
    unit: FakeGreeDevice,
    broker: FakeMqttBroker,
    monkeypatch: pytest.MonkeyPatch,
    gree_logs: RecordingHandler,
    error: type[Exception],
) -> None:
    """The second read only adds, so its failure does not fail the bind."""
    device = GreeDevice(name="Study", mac_addr=unit.mac)
    api = device.api_client
    real_query_props = api.query_props
    full_reads = 0

    async def query_props(props: list[str], *args: Any, **kwargs: Any) -> Any:
        nonlocal full_reads
        if GreeProp.OP_MODE.value in props:
            full_reads += 1
            if full_reads == 2:
                raise error("no answer")
        return await real_query_props(props, *args, **kwargs)

    monkeypatch.setattr(api, "query_props", query_props)
    device, mqtt = await bind_over_mqtt(broker, unit, device)

    try:
        assert full_reads == 2
        assert device.is_bound
        assert device.state.uses(GreeProp.OP_MODE)
        assert device.state.uses(GreeProp.TARGET_TEMPERATURE_1)
    finally:
        await mqtt.disconnect()

    assert any("Second status read failed" in line for line in gree_logs.messages())
    # A tolerated failure is no error: no ERROR line from fetch_device_status.
    assert not any("Failed fetching" in line for line in gree_logs.messages())


#
# Feature rules
#


async def test_reading_the_simple_properties(bound: GreeDevice) -> None:
    """The plain values come straight from the state."""
    assert bound.features[Mode].value is OperationMode.cool
    assert bound.features[Fan].value is FanSpeed.auto
    assert bound.features[TargetTemperature].value == 21.0
    assert bound.features[TemperatureUnit].value is TemperatureUnits.C
    assert bound.features[Fault].value is False


async def test_setting_the_swing_modes(bound: GreeDevice) -> None:
    """Swing has no rules attached to it."""
    bound.features[VerticalSwing].set(VerticalSwingMode.full_swing)
    bound.features[HorizontalSwing].set(HorizontalSwingMode.left_center)

    assert bound.features[VerticalSwing].value is VerticalSwingMode.full_swing
    assert bound.features[HorizontalSwing].value is HorizontalSwingMode.left_center


async def test_the_target_temperature_in_celsius(bound: GreeDevice) -> None:
    """Half degrees are kept in a separate column, when the option is on."""
    bound.features[TargetTemperature].set_half_degrees(True)
    bound.features[TargetTemperature].set(22.5)

    assert bound.features[TargetTemperature].value == 22.5


async def test_the_target_temperature_in_fahrenheit(
    bound: GreeDevice, gree_logs: RecordingHandler
) -> None:
    """Fahrenheit is whole degrees only, so a half degree is rounded and logged."""
    bound.features[TemperatureUnit].set(TemperatureUnits.F)
    bound.features[TargetTemperature].set(70.7)

    assert bound.features[TargetTemperature].value == 71
    assert any(
        "does not support floating Fahrenheit" in line for line in gree_logs.warnings()
    )


async def test_sleep_needs_cool_or_heat(bound: GreeDevice) -> None:
    """The unit refuses sleep in any other mode, so the component does too."""
    bound.features[Mode].set(OperationMode.fan)

    with pytest.raises(GreeSleepUnavailable):
        bound.features[Sleep].set(SleepMode.normal)


async def test_sleep_is_allowed_in_cool(bound: GreeDevice) -> None:
    """In Cool it works, and both sleep columns are set together."""
    bound.features[Mode].set(OperationMode.cool)
    bound.features[Sleep].set(SleepMode.normal)

    assert bound.features[Sleep].value is SleepMode.normal


async def test_sleep_reports_disabled_when_the_two_columns_disagree(
    bound: GreeDevice, gree_logs: RecordingHandler
) -> None:
    """Sleep lives in two columns. A unit can report them out of step."""
    bound.features[Mode].set(OperationMode.cool)
    bound.features[Sleep].set(SleepMode.normal)
    bound.features[Sleep].set(SleepMode.disabled)

    assert bound.features[Sleep].value is SleepMode.disabled
    assert gree_logs.warnings() == []


async def test_turbo_needs_cool_or_heat(bound: GreeDevice) -> None:
    """Turbo is refused outside Cool and Heat."""
    bound.features[Mode].set(OperationMode.dry)

    with pytest.raises(GreeTurboUnavailable):
        bound.features[Turbo].set(True)


async def test_turbo_can_always_be_switched_off(bound: GreeDevice) -> None:
    """Switching a feature off is never refused."""
    bound.features[Mode].set(OperationMode.dry)
    bound.features[Turbo].set(False)

    assert bound.features[Turbo].value is False


async def test_energy_saving_needs_cool(bound: GreeDevice) -> None:
    """Energy saving only exists in Cool."""
    bound.features[Mode].set(OperationMode.heat)

    with pytest.raises(GreeEnergySavingUnavailable):
        bound.features[EnergySaving].set(True)


async def test_smart_heat_needs_heat(bound: GreeDevice) -> None:
    """Smart heat only exists in Heat."""
    bound.features[Mode].set(OperationMode.cool)

    with pytest.raises(GreeSmartHeatUnavailable):
        bound.features[SmartHeat].set(True)


async def test_energy_saving_switches_sleep_and_smart_heat_off(
    bound: GreeDevice,
) -> None:
    """The unit cannot run them together, so the component mirrors the remote."""
    bound.features[Mode].set(OperationMode.cool)
    bound.features[Sleep].set(SleepMode.normal)

    bound.features[EnergySaving].set(True)

    assert bound.features[EnergySaving].value is True
    assert bound.features[Sleep].value is SleepMode.disabled
    assert bound.features[SmartHeat].value is False


async def test_smart_heat_switches_sleep_and_energy_saving_off(
    bound: GreeDevice,
) -> None:
    """The same rule from the other side."""
    bound.features[Mode].set(OperationMode.heat)
    bound.features[Sleep].set(SleepMode.normal)

    bound.features[SmartHeat].set(True)

    assert bound.features[SmartHeat].value is True
    assert bound.features[Sleep].value is SleepMode.disabled
    assert bound.features[EnergySaving].value is False


async def test_leaving_cool_switches_energy_saving_off(bound: GreeDevice) -> None:
    """A mode change cleans up the features that no longer apply."""
    bound.features[Mode].set(OperationMode.cool)
    bound.features[EnergySaving].set(True)

    bound.features[Mode].set(OperationMode.fan)

    assert bound.features[EnergySaving].value is False


async def test_a_fan_speed_other_than_auto_switches_energy_saving_off(
    bound: GreeDevice, gree_logs: RecordingHandler
) -> None:
    """Energy saving picks the fan speed itself, so a manual speed ends it."""
    bound.features[Mode].set(OperationMode.cool)
    bound.features[EnergySaving].set(True)

    bound.features[Fan].set(FanSpeed.high)

    assert bound.features[EnergySaving].value is False
    assert any("EnergySaving turned off" in line for line in gree_logs.messages())


async def test_humidity_control_needs_cool_or_dry(bound: GreeDevice) -> None:
    """Drying only makes sense in Cool and Dry."""
    bound.features[Mode].set(OperationMode.heat)

    with pytest.raises(GreeHumidityControlUnavailable):
        bound.features[HumidityControl].set(HumidityControlMode.target_dry)


async def test_smart_dry_needs_cool(bound: GreeDevice) -> None:
    """Smart dry is a Cool mode feature."""
    bound.features[Mode].set(OperationMode.dry)

    with pytest.raises(GreeSmartDryUnavailable):
        bound.features[HumidityControl].set(HumidityControlMode.smart_dry)


async def test_continuous_dry_needs_dry(bound: GreeDevice) -> None:
    """Continuous dry is a Dry mode feature."""
    bound.features[Mode].set(OperationMode.cool)

    with pytest.raises(GreeContinuousDryUnavailable):
        bound.features[HumidityControl].set(HumidityControlMode.continuous_dry)


async def test_target_dry_starts_at_the_lowest_value_for_the_mode(
    bound: GreeDevice,
) -> None:
    """In Cool the range starts at 40 percent, in Dry at 30."""
    bound.features[Mode].set(OperationMode.cool)
    bound.features[HumidityControl].set(HumidityControlMode.target_dry)

    assert bound.features[HumidityControl].value is HumidityControlMode.target_dry
    assert bound.features[HumidityControl].target == 40


@pytest.mark.parametrize(
    ("mode", "humidity", "dwet"),
    [
        (OperationMode.cool, HumidityControlMode.smart_dry, 5),
        (OperationMode.dry, HumidityControlMode.continuous_dry, 3),
    ],
)
async def test_smart_and_continuous_send_the_lowest_target_of_the_mode(
    unit: FakeGreeDevice,
    bound: GreeDevice,
    mode: OperationMode,
    humidity: HumidityControlMode,
    dwet: int,
) -> None:
    """The Gree app sends 40 percent with smart and 30 with continuous."""
    bound.features[Mode].set(mode)
    bound.features[HumidityControl].set(humidity)
    await bound.push_device_status()

    assert unit.values[GreeProp.FEATURE_HUMIDITY_CONTROL.value] == humidity.value
    assert unit.values[GreeProp.FEATURE_HUMIDITY_TARGET.value] == dwet


async def test_a_humidity_target_needs_target_dry(bound: GreeDevice) -> None:
    """The other dry modes pick their own target."""
    bound.features[Mode].set(OperationMode.cool)
    bound.features[HumidityControl].set(HumidityControlMode.smart_dry)

    with pytest.raises(GreeHumidityControlTargetUnavailable):
        bound.features[HumidityControl].set_target(60)


async def test_setting_a_humidity_target(bound: GreeDevice) -> None:
    """In target dry the percentage can be picked."""
    bound.features[Mode].set(OperationMode.cool)
    bound.features[HumidityControl].set(HumidityControlMode.target_dry)

    bound.features[HumidityControl].set_target(60)

    assert bound.features[HumidityControl].target == 60


async def test_a_mode_change_switches_humidity_control_off(
    bound: GreeDevice, gree_logs: RecordingHandler
) -> None:
    """Drying does not survive a move to a mode that cannot dry."""
    bound.features[Mode].set(OperationMode.cool)
    bound.features[HumidityControl].set(HumidityControlMode.target_dry)

    bound.features[Mode].set(OperationMode.heat)

    assert bound.features[HumidityControl].value is HumidityControlMode.disabled
    assert any("HumidityControl turned off" in line for line in gree_logs.messages())


async def test_the_plain_feature_switches(bound: GreeDevice) -> None:
    """These have no rules, they just go through to the state."""
    bound.features[Light].set(True)
    bound.features[LightSensor].set(True)
    bound.features[FreshAir].set(True)
    bound.features[XFan].set(True)
    bound.features[Health].set(True)
    bound.features[Quiet].set(True)
    bound.features[AntiDirectBlow].set(True)

    assert bound.features[Light].value is True
    assert bound.features[LightSensor].value is True
    assert bound.features[FreshAir].value is True
    assert bound.features[XFan].value is True
    assert bound.features[Health].value is True
    assert bound.features[Quiet].value is True
    assert bound.features[AntiDirectBlow].value is True


@pytest.mark.parametrize(("on", "sent"), [(True, 2), (False, 0)])
async def test_quiet_is_sent_as_the_app_sends_it(
    unit: FakeGreeDevice, bound: GreeDevice, on: bool, sent: int
) -> None:
    """The Gree app sends Quiet 2. On some units Quiet 1 does not make the unit quiet (issue #491)."""
    if not on:
        # Start from Quiet on, so turning it off is a real change.
        unit.values[GreeProp.FEAT_QUIET_MODE.value] = 2
        await bound.fetch_device_status()
    unit.reset_record()

    bound.features[Quiet].set(on)
    await bound.push_device_status()

    command = next(pack for pack in unit.packs if pack.get("t") == "cmd")
    values = dict(zip(command["opt"], command["p"], strict=True))
    assert values[GreeProp.FEAT_QUIET_MODE.value] == sent
    assert GreeProp.FAN_SPEED.value not in values


@pytest.mark.parametrize(
    ("turn_on", "sent"),
    [("quiet", {"Quiet": 2, "Tur": 0}), ("turbo", {"Tur": 1, "Quiet": 0})],
)
async def test_quiet_and_turbo_exclude_each_other(
    unit: FakeGreeDevice, bound: GreeDevice, turn_on: str, sent: dict[str, int]
) -> None:
    """As in the Gree app, Quiet on turns Turbo off, and Turbo on turns Quiet off."""
    # Start with the other mode on.
    unit.values[GreeProp.FEAT_QUIET_MODE.value] = 2 if turn_on == "turbo" else 0
    unit.values[GreeProp.FEAT_TURBO_MODE.value] = 1 if turn_on == "quiet" else 0
    await bound.fetch_device_status()
    unit.reset_record()

    if turn_on == "quiet":
        bound.features[Quiet].set(True)
    else:
        bound.features[Turbo].set(True)
    await bound.push_device_status()

    command = next(pack for pack in unit.packs if pack.get("t") == "cmd")
    values = dict(zip(command["opt"], command["p"], strict=True))
    assert {key: values[key] for key in sent} == sent
    assert bound.features[Quiet].value is (turn_on == "quiet")
    assert bound.features[Turbo].value is (turn_on == "turbo")


async def test_quiet_off_leaves_turbo_alone(
    unit: FakeGreeDevice, bound: GreeDevice
) -> None:
    """Only switching a mode on clears the other one."""
    unit.values[GreeProp.FEAT_QUIET_MODE.value] = 0
    unit.values[GreeProp.FEAT_TURBO_MODE.value] = 1
    await bound.fetch_device_status()

    bound.features[Quiet].set(False)

    assert bound.features[Turbo].value is True


async def test_a_unit_that_answers_quiet_2_gets_one_command(
    unit: FakeGreeDevice, bound: GreeDevice
) -> None:
    """No fallback when the unit answers: Quiet 2 in a single command."""
    unit.reset_record()

    bound.features[Quiet].set(True)
    await bound.push_device_status()

    commands = command_values(unit)
    assert len(commands) == 1
    assert commands[0][GreeProp.FEAT_QUIET_MODE.value] == 2


async def test_a_unit_that_only_answers_quiet_1_gets_quiet_1(
    unit: FakeGreeDevice, bound: GreeDevice, gree_logs: RecordingHandler
) -> None:
    """The unit of issue 633 never answers Quiet 2, but answers and takes 1."""
    unit.silent_cmd_values = {GreeProp.FEAT_QUIET_MODE.value: {2}}
    unit.reset_record()

    bound.features[Quiet].set(True)
    await bound.push_device_status()

    first, second = command_values(unit)
    assert first[GreeProp.FEAT_QUIET_MODE.value] == 2
    assert second[GreeProp.FEAT_QUIET_MODE.value] == 1
    # Only Quiet changes: Tur and the beeper columns go along as they were.
    quiet = GreeProp.FEAT_QUIET_MODE.value
    assert {k: v for k, v in first.items() if k != quiet} == {
        k: v for k, v in second.items() if k != quiet
    }
    assert unit.values[quiet] == 1
    assert bound.features[Quiet].value is True
    assert bound.gather_diagnostics()["state_pending"] == {}
    assert any("takes Quiet 1" in line for line in gree_logs.warnings())

    # The value is learned: the next time Quiet goes on, 1 goes in one command.
    bound.features[Quiet].set(False)
    await bound.push_device_status()
    unit.reset_record()

    bound.features[Quiet].set(True)
    await bound.push_device_status()

    commands = command_values(unit)
    assert len(commands) == 1
    assert commands[0][quiet] == 1


async def test_a_command_sent_during_the_quiet_fallback_waits_for_it(
    unit: FakeGreeDevice, bound: GreeDevice
) -> None:
    """A second push waits until the first one ends, so Quiet 2 is not copied.

    Seen on the unit of issue 633 (PR 664): a temperature set 5 s after the
    first quiet took Quiet 2 from pending, got no fallback and was lost.
    """
    quiet = GreeProp.FEAT_QUIET_MODE.value
    unit.silent_cmd_values = {quiet: {2}}
    unit.reset_record()

    bound.features[Quiet].set(True)
    first = asyncio.create_task(bound.push_device_status())
    for _ in range(100):
        if command_values(unit):
            break
        await asyncio.sleep(0.01)
    assert command_values(unit), "the first command never reached the unit"

    bound.features[TargetTemperature].set(17)
    second = asyncio.create_task(bound.push_device_status())
    await asyncio.gather(first, second)

    commands = command_values(unit)
    assert [command.get(quiet) for command in commands[:2]] == [2, 1]
    assert len(commands) == 3
    assert commands[2][GreeProp.TARGET_TEMPERATURE_1.value] == 17
    assert commands[2].get(quiet) != 2
    assert unit.values[GreeProp.TARGET_TEMPERATURE_1.value] == 17
    assert unit.values[quiet] == 1
    assert bound.gather_diagnostics()["state_pending"] == {}


async def test_quiet_1_without_an_answer_learns_nothing(
    unit: FakeGreeDevice, bound: GreeDevice
) -> None:
    """Both values go unanswered: the push fails and Quiet 2 stays."""
    quiet = GreeProp.FEAT_QUIET_MODE.value
    unit.silent_cmd_values = {quiet: {1, 2}}
    unit.reset_record()

    bound.features[Quiet].set(True)
    with pytest.raises(GreeConnectionError):
        await bound.push_device_status()

    assert [command[quiet] for command in command_values(unit)] == [2, 1]
    assert bound.gather_diagnostics()["state_pending"] == {}
    assert bound.features[Quiet].value is False

    # The fallback was tried once since the start, so it is not tried again.
    unit.reset_record()
    bound.features[Quiet].set(True)
    with pytest.raises(GreeConnectionError):
        await bound.push_device_status()

    assert [command[quiet] for command in command_values(unit)] == [2]


async def test_quiet_1_that_the_unit_does_not_take_learns_nothing(
    unit: FakeGreeDevice, bound: GreeDevice, gree_logs: RecordingHandler
) -> None:
    """Quiet 1 is answered, but the read shows Quiet off: keep Quiet 2.

    The command was answered, so the push itself does not fail.
    """
    quiet = GreeProp.FEAT_QUIET_MODE.value
    unit.silent_cmd_values = {quiet: {2}}
    unit.read_only_props = {quiet}
    unit.reset_record()

    bound.features[Quiet].set(True)
    await bound.push_device_status()

    assert [command[quiet] for command in command_values(unit)] == [2, 1]
    assert bound.features[Quiet].value is False
    assert not any("takes Quiet 1" in line for line in gree_logs.warnings())

    unit.reset_record()
    bound.features[Quiet].set(True)
    with pytest.raises(GreeConnectionError):
        await bound.push_device_status()

    assert [command[quiet] for command in command_values(unit)] == [2]


async def test_a_sub_unit_gets_no_quiet_fallback(
    unit: FakeGreeDevice, bound_sub_unit: GreeDevice
) -> None:
    """The gateway answers the read from its cache, so it cannot confirm Quiet 1."""
    quiet = GreeProp.FEAT_QUIET_MODE.value
    unit.silent_cmd_values = {quiet: {2}}
    unit.reset_record()

    bound_sub_unit.features[Quiet].set(True)
    with pytest.raises(GreeConnectionError):
        await bound_sub_unit.push_device_status()

    assert [command[quiet] for command in command_values(unit)] == [2]


async def test_no_quiet_fallback_while_energy_saving_is_on(
    unit: FakeGreeDevice, bound: GreeDevice
) -> None:
    """The unit ignores Quiet in Energy Saving, so the read cannot confirm 1.

    The try runs once per start, so it must not be spent here: a later Quiet
    outside Energy Saving still gets the fallback.
    """
    quiet = GreeProp.FEAT_QUIET_MODE.value
    unit.silent_cmd_values = {quiet: {2}}
    unit.values[GreeProp.FEAT_ENERGY_SAVING.value] = 1
    await bound.fetch_device_status()
    unit.reset_record()

    bound.features[Quiet].set(True)
    with pytest.raises(GreeConnectionError):
        await bound.push_device_status()

    assert [command[quiet] for command in command_values(unit)] == [2]

    unit.values[GreeProp.FEAT_ENERGY_SAVING.value] = 0
    await bound.fetch_device_status()
    unit.reset_record()

    bound.features[Quiet].set(True)
    await bound.push_device_status()

    assert [command[quiet] for command in command_values(unit)] == [2, 1]
    assert unit.values[quiet] == 1


@pytest.mark.parametrize(("reported", "quiet"), [(0, False), (1, True), (2, True)])
async def test_quiet_reads_as_on_for_any_value_but_0(
    reported: int, quiet: bool
) -> None:
    """Units report Quiet as 1 or 2, and both mean on.

    The value comes from a poll only. Right after a push the sent value is
    held, so a read then would not test the reported value.
    """
    unit = FakeGreeDevice()
    unit.values.update(LIVE_VALUES)
    unit.values[GreeProp.FEAT_QUIET_MODE.value] = reported
    await unit.start()
    device, transport = await bind(unit)

    try:
        assert device.features[Quiet].value is quiet
    finally:
        await transport.disconnect()
        unit.close()


async def test_target_dry_reads_back_as_target_dry(bound: GreeDevice) -> None:
    """Target dry is stored as 0 and disabled as 15, so a 0 must not read as off.

    Falling back on a falsy value here would report every drying device as
    disabled, and the humidity target could then never be set.
    """
    bound.features[Mode].set(OperationMode.cool)
    bound.features[HumidityControl].set(HumidityControlMode.target_dry)

    assert bound.features[HumidityControl].value is HumidityControlMode.target_dry


async def test_the_same_humidity_mode_again_keeps_the_target(
    unit: FakeGreeDevice, bound: GreeDevice
) -> None:
    """Restore Entities sends the mode at each start. That must not reset Dwet."""
    bound.features[Mode].set(OperationMode.cool)
    bound.features[HumidityControl].set(HumidityControlMode.target_dry)
    bound.features[HumidityControl].set_target(60)
    await bound.push_device_status()
    unit.reset_record()

    bound.features[HumidityControl].set(HumidityControlMode.target_dry)
    await bound.push_device_status()

    assert [pack for pack in unit.packs if pack.get("t") == "cmd"] == []
    assert bound.features[HumidityControl].target == 60
    assert unit.values[GreeProp.FEATURE_HUMIDITY_TARGET.value] == 9


def report_humidity_control(
    unit: FakeGreeDevice, mode: OperationMode, humidity: HumidityControlMode, dwet: int
) -> None:
    """Make the fake unit report a mode, a humidity mode and a raw Dwet."""
    unit.values[GreeProp.OP_MODE.value] = mode.value
    unit.values[GreeProp.FEATURE_HUMIDITY_CONTROL.value] = humidity.value
    unit.values[GreeProp.FEATURE_HUMIDITY_TARGET.value] = dwet


def target_dry_again(device: GreeDevice, mode: OperationMode) -> int:
    """Leave the mode and come back, then turn target dry on. Return the target.

    A mode change turns Humidity Control off, as the unit forgets the target.
    """
    other = OperationMode.dry if mode is OperationMode.cool else OperationMode.cool
    device.features[Mode].set(other)
    device.features[Mode].set(mode)
    device.features[HumidityControl].set(HumidityControlMode.target_dry)
    return device.features[HumidityControl].target


async def test_a_humidity_target_is_learned_from_a_read(
    unit: FakeGreeDevice, bound: GreeDevice
) -> None:
    """A target set with the remote comes back after a mode change."""
    report_humidity_control(unit, OperationMode.cool, HumidityControlMode.target_dry, 9)
    await bound.fetch_device_status()

    assert target_dry_again(bound, OperationMode.cool) == 60


async def test_a_humidity_target_that_was_set_is_recalled(bound: GreeDevice) -> None:
    """Target dry starts at the last target of the mode, not at the lowest."""
    bound.features[Mode].set(OperationMode.cool)
    bound.features[HumidityControl].set(HumidityControlMode.target_dry)
    bound.features[HumidityControl].set_target(60)

    bound.features[Mode].set(OperationMode.heat)

    assert target_dry_again(bound, OperationMode.cool) == 60


async def test_each_mode_keeps_its_own_humidity_target(bound: GreeDevice) -> None:
    """Cool and Dry have different ranges, so each keeps its own target."""
    bound.features[Mode].set(OperationMode.cool)
    bound.features[HumidityControl].set(HumidityControlMode.target_dry)
    bound.features[HumidityControl].set_target(60)

    assert target_dry_again(bound, OperationMode.dry) == 30
    bound.features[HumidityControl].set_target(50)

    assert target_dry_again(bound, OperationMode.cool) == 60
    assert target_dry_again(bound, OperationMode.dry) == 50


async def test_a_remembered_humidity_target_is_kept_in_range(
    unit: FakeGreeDevice, bound: GreeDevice
) -> None:
    """Dry allows 30 to 70 percent, so a reported 80 comes back as 70."""
    report_humidity_control(unit, OperationMode.dry, HumidityControlMode.target_dry, 13)
    await bound.fetch_device_status()

    assert target_dry_again(bound, OperationMode.dry) == 70


async def test_no_humidity_target_is_learned_while_values_are_held(
    unit: FakeGreeDevice, bound_sub_unit: GreeDevice
) -> None:
    """A read that may mix old and new values is not trusted."""
    bound = bound_sub_unit
    unit.apply_commands = False
    bound.features[Power].set(False)
    await bound.push_device_status()
    report_humidity_control(unit, OperationMode.cool, HumidityControlMode.target_dry, 9)

    await bound.fetch_device_status()

    assert bound.has_held_values
    assert target_dry_again(bound, OperationMode.cool) == 40


async def test_no_humidity_target_is_learned_in_smart_dry(
    unit: FakeGreeDevice, bound: GreeDevice
) -> None:
    """Smart dry reports a Dwet of its own, which is not a target of the user."""
    report_humidity_control(unit, OperationMode.cool, HumidityControlMode.smart_dry, 9)
    await bound.fetch_device_status()

    bound.features[HumidityControl].set(HumidityControlMode.target_dry)

    assert bound.features[HumidityControl].target == 40


#
# Firmware and the paths that need another transport
#


async def test_sleep_reports_normal_when_the_unit_says_on_without_a_type(
    gree_logs: RecordingHandler,
) -> None:
    """Sleep lives in two columns and a unit can report them out of step."""
    unit = FakeGreeDevice()
    unit.values.update(LIVE_VALUES)
    unit.values[GreeProp.FEAT_SLEEP_MODE.value] = 1
    unit.values[GreeProp.FEAT_SLEEP_MODE_TYPE.value] = SleepMode.disabled.value
    await unit.start()
    device, transport = await bind(unit)

    try:
        assert device.features[Sleep].value is SleepMode.normal
    finally:
        await transport.disconnect()
        unit.close()

    assert any(
        "Inconsistent Sleep mode properties" in line for line in gree_logs.warnings()
    )


async def test_sleep_reports_disabled_when_the_unit_says_off_with_a_type(
    gree_logs: RecordingHandler,
) -> None:
    """The other way round, the switch wins over the type."""
    unit = FakeGreeDevice()
    unit.values.update(LIVE_VALUES)
    unit.values[GreeProp.FEAT_SLEEP_MODE.value] = 0
    unit.values[GreeProp.FEAT_SLEEP_MODE_TYPE.value] = SleepMode.normal.value
    await unit.start()
    device, transport = await bind(unit)

    try:
        assert device.features[Sleep].value is SleepMode.disabled
    finally:
        await transport.disconnect()
        unit.close()

    assert any(
        "Inconsistent Sleep mode properties" in line for line in gree_logs.warnings()
    )


async def test_a_unit_that_binds_but_never_answers_a_status(
    unit: FakeGreeDevice, gree_logs: RecordingHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bind itself works, the first poll does not, so setup fails."""
    # Every column probe waits the full PROBE_TIMEOUT on a silent unit, which
    # is 5 seconds each in real life. The probe budget is not what this test is
    # about, so shorten it.
    monkeypatch.setattr(device_api_client, "PROBE_TIMEOUT", 0.2)
    monkeypatch.setattr(device_api_client, "PROBE_TIMEOUT_LOCAL", 0.2)
    unit.answer_status = False
    transport = GreeUdpTransport(unit.host, unit.port, max_retries=1, timeout=0.2)
    device = GreeDevice(name="Study", mac_addr=unit.mac)

    try:
        with pytest.raises(GreeConnectionError):
            await device.bind_with_transport(
                local_controller_mac=unit.mac, local_transport=transport
            )
    finally:
        await transport.disconnect()

    assert any("Failed fetching device" in line for line in gree_logs.messages())


async def test_an_mqtt_transport_without_a_controller_mac_is_skipped(
    gree_logs: RecordingHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a MAC there is nothing to address, so the attempt is dropped."""
    monkeypatch.setattr(transport_mqtt.aiomqtt, "Client", FakeMqttClient)
    mqtt = GreeMqttTransport(user_id="1", token="t", region=GreeRegion.EU)
    device = GreeDevice(name="Study", mac_addr=DEFAULT_MAC)

    with pytest.raises(GreeBindingError):
        await device.bind_with_transport(mqtt_transport=mqtt)

    assert any(
        "No controller MAC provided for MQTT transport" in line
        for line in gree_logs.messages()
    )


async def test_a_firmware_check_without_a_code_gives_nothing(
    gree_logs: RecordingHandler,
) -> None:
    """A device that never reported its hid cannot be checked."""
    device = GreeDevice(name="Study", mac_addr=DEFAULT_MAC)

    assert await device.check_fw_updates() == (False, None)
    assert any("firmware code is unknown" in line for line in gree_logs.messages())


async def test_a_firmware_check_finds_a_newer_version(
    bound: GreeDevice, monkeypatch: pytest.MonkeyPatch
) -> None:
    """3.80 is newer than the 3.75 this unit runs."""
    server = FakeGreeCloud(firmware_response={"r": 200, "ver": "3.80"})
    await server.start()
    monkeypatch.setitem(CLOUD_SERVERS, GreeRegion.EU, server.url)

    try:
        has_update, info = await bound.check_fw_updates()
    finally:
        await server.close()

    assert has_update is True
    assert info is not None
    assert info.version == "3.80"


async def test_a_firmware_check_on_the_latest_version(
    bound: GreeDevice, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same version is not an update."""
    server = FakeGreeCloud(firmware_response={"r": 200, "ver": "3.75"})
    await server.start()
    monkeypatch.setitem(CLOUD_SERVERS, GreeRegion.EU, server.url)

    try:
        has_update, info = await bound.check_fw_updates()
    finally:
        await server.close()

    assert has_update is False
    assert info is not None


async def test_a_firmware_check_that_the_server_cannot_answer(
    bound: GreeDevice, monkeypatch: pytest.MonkeyPatch, gree_logs: RecordingHandler
) -> None:
    """An unknown firmware code is not an update either."""
    server = FakeGreeCloud(firmware_response={"r": 404})
    await server.start()
    monkeypatch.setitem(CLOUD_SERVERS, GreeRegion.EU, server.url)

    try:
        assert await bound.check_fw_updates() == (False, None)
    finally:
        await server.close()

    assert any("bad server request" in line for line in gree_logs.messages())


async def test_the_device_model_comes_from_the_info_columns(bound: GreeDevice) -> None:
    """The model is what the entity shows in the device registry."""
    assert bound.device_model_id == "32768 (1)"


#
# Auxiliary heat
#


async def test_auxiliary_heat_reads_the_reported_mode(
    unit: FakeGreeDevice,
) -> None:
    """A unit that answers AssHt keeps it, and 0 reads as off, not as missing."""
    unit.values[GreeProp.FEAT_AUXILIARY_HEAT.value] = 0
    device, transport = await bind(unit)

    try:
        assert device.state.uses(GreeProp.FEAT_AUXILIARY_HEAT)
        assert device.features[AuxiliaryHeat].value is AuxiliaryHeatMode.off
    finally:
        await transport.disconnect()


@pytest.mark.parametrize(
    ("mode", "wire_value"),
    [
        (AuxiliaryHeatMode.off, 0),
        (AuxiliaryHeatMode.always_on, 1),
        (AuxiliaryHeatMode.auto, 2),
    ],
)
async def test_each_auxiliary_heat_mode_sends_its_value(
    unit: FakeGreeDevice,
    mode: AuxiliaryHeatMode,
    wire_value: int,
) -> None:
    """The values are the ones 4.x sends, so a migrated unit acts the same."""
    # Start from another mode, so every mode is a change that gets sent.
    unit.values[GreeProp.FEAT_AUXILIARY_HEAT.value] = (wire_value + 1) % 3
    device, transport = await bind(unit)

    try:
        unit.reset_record()
        device.features[AuxiliaryHeat].set(mode)
        await device.push_device_status()

        commands = [pack for pack in unit.packs if pack.get("t") == "cmd"]
        assert len(commands) == 1
        sent = dict(zip(commands[0]["opt"], commands[0]["p"], strict=True))
        assert sent[GreeProp.FEAT_AUXILIARY_HEAT.value] == wire_value
        assert unit.values[GreeProp.FEAT_AUXILIARY_HEAT.value] == wire_value
        assert device.features[AuxiliaryHeat].value is mode
    finally:
        await transport.disconnect()


async def test_a_unit_without_auxiliary_heat_drops_it(unit: FakeGreeDevice) -> None:
    """The first poll drops AssHt, so it is never polled or sent again."""
    unit.unsupported_props = {GreeProp.FEAT_AUXILIARY_HEAT.value}
    device, transport = await bind(unit)

    try:
        assert not device.state.uses(GreeProp.FEAT_AUXILIARY_HEAT)
        assert read(device, AuxiliaryHeat) is None

        unit.reset_record()
        await device.fetch_device_status()

        polled = [
            col
            for pack in unit.packs
            if pack.get("t") == "status"
            for col in pack["cols"]
        ]
        assert GreeProp.POWER.value in polled
        assert GreeProp.FEAT_AUXILIARY_HEAT.value not in polled
    finally:
        await transport.disconnect()


async def test_an_empty_auxiliary_heat_answer_drops_it(unit: FakeGreeDevice) -> None:
    """Some VRF gateways answer an empty string for a column they lack."""
    unit.values[GreeProp.FEAT_AUXILIARY_HEAT.value] = ""
    device, transport = await bind(unit)

    try:
        assert not device.state.uses(GreeProp.FEAT_AUXILIARY_HEAT)
        assert read(device, AuxiliaryHeat) is None
    finally:
        await transport.disconnect()


@pytest.mark.parametrize(("on", "wire_value"), [(True, 1), (False, 0)])
async def test_the_uv_lamp_sends_uvccontrol(
    unit: FakeGreeDevice, on: bool, wire_value: int
) -> None:
    """A unit that answers UvcControl keeps it, and the switch writes 0 or 1."""
    # Start from the other state, so the write is a change that gets sent.
    unit.values[GreeProp.FEAT_UV_LAMP.value] = 1 - wire_value
    device, transport = await bind(unit)

    try:
        assert device.state.uses(GreeProp.FEAT_UV_LAMP)
        assert device.features[UvLamp].value is (not on)

        unit.reset_record()
        device.features[UvLamp].set(on)
        await device.push_device_status()

        commands = [pack for pack in unit.packs if pack.get("t") == "cmd"]
        assert len(commands) == 1
        sent = dict(zip(commands[0]["opt"], commands[0]["p"], strict=True))
        assert sent[GreeProp.FEAT_UV_LAMP.value] == wire_value
        assert unit.values[GreeProp.FEAT_UV_LAMP.value] == wire_value
        assert device.features[UvLamp].value is on
    finally:
        await transport.disconnect()


async def test_a_unit_without_a_uv_lamp_drops_it(unit: FakeGreeDevice) -> None:
    """The first poll drops UvcControl, so it is never polled again (issue 585)."""
    unit.unsupported_props = {GreeProp.FEAT_UV_LAMP.value}
    device, transport = await bind(unit)

    try:
        assert not device.state.uses(GreeProp.FEAT_UV_LAMP)

        unit.reset_record()
        await device.fetch_device_status()

        polled = [
            col
            for pack in unit.packs
            if pack.get("t") == "status"
            for col in pack["cols"]
        ]
        assert GreeProp.POWER.value in polled
        assert GreeProp.FEAT_UV_LAMP.value not in polled
    finally:
        await transport.disconnect()


async def test_an_unknown_auxiliary_heat_value_reads_as_no_mode(
    unit: FakeGreeDevice,
) -> None:
    """A model with other values shows no mode instead of failing the poll."""
    unit.values[GreeProp.FEAT_AUXILIARY_HEAT.value] = 7
    device, transport = await bind(unit)

    try:
        assert device.state.uses(GreeProp.FEAT_AUXILIARY_HEAT)
        assert device.features[AuxiliaryHeat].value is None
    finally:
        await transport.disconnect()


def test_auxiliary_heat_is_asked_only_once_in_a_full_sweep() -> None:
    """AssHt moved from the unknown props to the polled props, not into both."""
    assert GreeProp.FEAT_AUXILIARY_HEAT.value == "AssHt"
    assert "AssHt" not in {prop.value for prop in OtherProps}


#
# Capabilities: what the configured features need
#

# The features Energy Saving, Smart Heat and Beeper turned off
WITHOUT_ENERGY_SAVING_SMART_HEAT_BEEPER: list[GreeProp] = [
    prop
    for prop in GreeProp
    if prop
    not in (
        GreeProp.FEAT_ENERGY_SAVING,
        GreeProp.FEAT_SMART_HEAT_8C,
        GreeProp.BEEPER,
        GreeProp.BEEPER_NEW,
    )
]

# The features Sleep and Energy Saving turned off
WITHOUT_SLEEP_ENERGY_SAVING: list[GreeProp] = [
    prop
    for prop in GreeProp
    if prop
    not in (
        GreeProp.FEAT_SLEEP_MODE,
        GreeProp.FEAT_SLEEP_MODE_TYPE,
        GreeProp.FEAT_ENERGY_SAVING,
    )
]

# The features Sleep and Smart Heat turned off
WITHOUT_SLEEP_SMART_HEAT: list[GreeProp] = [
    prop
    for prop in GreeProp
    if prop
    not in (
        GreeProp.FEAT_SLEEP_MODE,
        GreeProp.FEAT_SLEEP_MODE_TYPE,
        GreeProp.FEAT_SMART_HEAT_8C,
    )
]


async def bind_with(
    unit: FakeGreeDevice, capabilities: list[GreeProp]
) -> tuple[GreeDevice, GreeUdpTransport]:
    """Bind a device with the capabilities of its configured features."""
    transport = GreeUdpTransport(unit.host, unit.port, max_retries=1, timeout=0.3)
    device = GreeDevice(name="Study", mac_addr=unit.mac, capabilities=capabilities)
    await device.bind_with_transport(
        local_controller_mac=unit.mac, local_transport=transport
    )
    return device, transport


def status_columns(unit: FakeGreeDevice) -> set[str]:
    """Return every column the unit was asked for in a status request."""
    return {
        col for pack in unit.packs if pack.get("t") == "status" for col in pack["cols"]
    }


def command_columns(unit: FakeGreeDevice) -> set[str]:
    """Return every column the unit got in a command."""
    return {col for pack in unit.packs if pack.get("t") == "cmd" for col in pack["opt"]}


async def test_the_bind_asks_for_props_outside_the_capabilities(
    unit: FakeGreeDevice,
) -> None:
    """Detection runs on the full list, so a feature can be turned on later."""
    device, transport = await bind_with(unit, WITHOUT_ENERGY_SAVING_SMART_HEAT_BEEPER)

    try:
        asked = status_columns(unit)
        assert GreeProp.FEAT_ENERGY_SAVING.value in asked
        assert GreeProp.FEAT_SMART_HEAT_8C.value in asked

        assert device.state.answers(GreeProp.FEAT_ENERGY_SAVING)
        assert not device.state.uses(GreeProp.FEAT_ENERGY_SAVING)
        assert device.state.answers(GreeProp.BEEPER)
        assert not device.state.uses(GreeProp.BEEPER)
        assert device.state.uses(GreeProp.POWER)
    finally:
        await transport.disconnect()


async def test_a_poll_leaves_out_props_outside_the_capabilities(
    unit: FakeGreeDevice,
) -> None:
    """After the bind, only what the configured features need is polled."""
    device, transport = await bind_with(unit, WITHOUT_ENERGY_SAVING_SMART_HEAT_BEEPER)

    try:
        unit.reset_record()
        await device.fetch_device_status()

        polled = status_columns(unit)
        assert GreeProp.POWER.value in polled
        assert GreeProp.FEAT_SLEEP_MODE.value in polled
        assert GreeProp.FEAT_ENERGY_SAVING.value not in polled
        assert GreeProp.FEAT_SMART_HEAT_8C.value not in polled
    finally:
        await transport.disconnect()


async def test_the_capabilities_do_not_change_detection(
    unit: FakeGreeDevice,
) -> None:
    """A device with all props and one with few detect the same columns."""
    unit.unsupported_props = {GreeProp.FEAT_HEALTH.value}
    full, full_transport = await bind(unit)
    gated, gated_transport = await bind_with(
        unit, WITHOUT_ENERGY_SAVING_SMART_HEAT_BEEPER
    )

    try:
        assert not gated.state.answers(GreeProp.FEAT_HEALTH)
        for prop in GreeProp:
            assert gated.state.answers(prop) == full.state.answers(prop), prop
    finally:
        await full_transport.disconnect()
        await gated_transport.disconnect()


async def test_a_second_bind_keeps_the_gating_and_the_detection(
    unit: FakeGreeDevice,
) -> None:
    """A bind again on the same object still polls few props and detects all."""
    device, transport = await bind_with(unit, WITHOUT_ENERGY_SAVING_SMART_HEAT_BEEPER)

    try:
        await device.bind_with_transport(
            local_controller_mac=unit.mac, local_transport=transport
        )

        assert device.state.answers(GreeProp.FEAT_ENERGY_SAVING)
        assert device.state.answers(GreeProp.FEAT_SMART_HEAT_8C)
        assert not device.state.uses(GreeProp.FEAT_ENERGY_SAVING)

        unit.reset_record()
        await device.fetch_device_status()

        polled = status_columns(unit)
        assert GreeProp.POWER.value in polled
        assert GreeProp.FEAT_ENERGY_SAVING.value not in polled
    finally:
        await transport.disconnect()


async def test_push_leaves_out_the_beeper_when_its_feature_is_off(
    unit: FakeGreeDevice, gree_logs: RecordingHandler
) -> None:
    """Some units do not answer a command with the beeper columns (issue 633)."""
    device, transport = await bind_with(unit, WITHOUT_ENERGY_SAVING_SMART_HEAT_BEEPER)

    try:
        device.features[Power].set(False)
        unit.reset_record()

        await device.push_device_status()

        assert command_columns(unit) == {GreeProp.POWER.value}
        assert unit.values[GreeProp.POWER.value] == 0
        assert not any(
            "is unsupported on this device" in line for line in gree_logs.messages()
        )
    finally:
        await transport.disconnect()


async def test_push_sends_the_beeper_when_its_feature_is_on(
    unit: FakeGreeDevice,
) -> None:
    """With the beeper feature, the beeper columns go out with every command."""
    device, transport = await bind_with(unit, WITHOUT_SLEEP_ENERGY_SAVING)

    try:
        device.features[Power].set(False)
        unit.reset_record()

        await device.push_device_status()

        assert command_columns(unit) == {
            GreeProp.POWER.value,
            GreeProp.BEEPER.value,
            GreeProp.BEEPER_NEW.value,
        }
    finally:
        await transport.disconnect()


async def test_sleep_leaves_unsupported_features_alone(
    unit: FakeGreeDevice, gree_logs: RecordingHandler
) -> None:
    """Sleep on does not clear Energy Saving or Smart Heat when they are off."""
    device, transport = await bind_with(unit, WITHOUT_ENERGY_SAVING_SMART_HEAT_BEEPER)

    try:
        device.features[Mode].set(OperationMode.cool)
        device.features[Sleep].set(SleepMode.normal)
        unit.reset_record()

        await device.push_device_status()

        sent = command_columns(unit)
        assert GreeProp.FEAT_SLEEP_MODE.value in sent
        assert GreeProp.FEAT_ENERGY_SAVING.value not in sent
        assert GreeProp.FEAT_SMART_HEAT_8C.value not in sent
        assert not any(
            "is unsupported on this device" in line for line in gree_logs.messages()
        )
    finally:
        await transport.disconnect()


async def test_smart_heat_leaves_unsupported_features_alone(
    unit: FakeGreeDevice, gree_logs: RecordingHandler
) -> None:
    """Smart Heat on does not clear Sleep or Energy Saving when they are off."""
    device, transport = await bind_with(unit, WITHOUT_SLEEP_ENERGY_SAVING)

    try:
        device.features[Mode].set(OperationMode.heat)
        device.features[SmartHeat].set(True)

        assert device.features[SmartHeat].value is True
        assert not any(
            "is unsupported on this device" in line for line in gree_logs.messages()
        )
    finally:
        await transport.disconnect()


async def test_energy_saving_leaves_unsupported_features_alone(
    unit: FakeGreeDevice, gree_logs: RecordingHandler
) -> None:
    """Energy Saving on does not clear Sleep or Smart Heat when they are off."""
    device, transport = await bind_with(unit, WITHOUT_SLEEP_SMART_HEAT)

    try:
        device.features[Mode].set(OperationMode.cool)
        device.features[EnergySaving].set(True)

        assert device.features[EnergySaving].value is True
        assert not any(
            "is unsupported on this device" in line for line in gree_logs.messages()
        )
    finally:
        await transport.disconnect()


@pytest.mark.parametrize(
    ("raw_value", "expected_kwh"),
    [
        (2908, 290.8),
        (0, 0.0),
        (1, 0.1),
        (-5, None),
    ],
)
async def test_energy_total_reads_elcall_in_tenths_of_kwh(
    unit: FakeGreeDevice, raw_value: int, expected_kwh: float | None
) -> None:
    """ElcAll reports cumulative energy in tenths of a kWh, including 0."""
    unit.values[GreeProp.SENSOR_ENERGY_ENABLED.value] = 1
    unit.values[GreeProp.SENSOR_ENERGY_TOTAL.value] = raw_value
    device, transport = await bind(unit)

    try:
        assert device.state.uses(GreeProp.SENSOR_ENERGY_TOTAL)
        assert device.features[EnergyTotal].value == expected_kwh
    finally:
        await transport.disconnect()


async def test_a_zero_elcall_without_elcen_is_dropped(unit: FakeGreeDevice) -> None:
    """A unit without a meter can answer 0 for ElcAll: only ElcEn=1 makes 0 count."""
    unit.values[GreeProp.SENSOR_ENERGY_ENABLED.value] = 0
    unit.values[GreeProp.SENSOR_ENERGY_TOTAL.value] = 0
    device, transport = await bind(unit)

    try:
        assert not device.state.uses(GreeProp.SENSOR_ENERGY_ENABLED)
        assert not device.state.uses(GreeProp.SENSOR_ENERGY_TOTAL)
        assert read(device, EnergyTotal) is None

        unit.reset_record()
        await device.fetch_device_status()

        polled = status_columns(unit)
        assert GreeProp.SENSOR_ENERGY_TOTAL.value not in polled
        assert GreeProp.SENSOR_ENERGY_ENABLED.value not in polled

        # ElcAll is not accepted from a push either.
        device._process_new_state({GreeProp.SENSOR_ENERGY_TOTAL.value: "0"})  # noqa: SLF001
        assert read(device, EnergyTotal) is None
    finally:
        await transport.disconnect()


async def test_a_counting_elcall_without_elcen_is_kept(unit: FakeGreeDevice) -> None:
    """An ElcAll above 0 is a real counter, whatever ElcEn says."""
    unit.values[GreeProp.SENSOR_ENERGY_ENABLED.value] = 0
    unit.values[GreeProp.SENSOR_ENERGY_TOTAL.value] = 2908
    device, transport = await bind(unit)

    try:
        assert not device.state.uses(GreeProp.SENSOR_ENERGY_ENABLED)
        assert device.state.uses(GreeProp.SENSOR_ENERGY_TOTAL)
        assert device.features[EnergyTotal].value == 290.8
    finally:
        await transport.disconnect()


async def test_energy_total_updates_on_poll(unit: FakeGreeDevice) -> None:
    """A new ElcAll reading updates EnergyTotal on the next poll."""
    unit.values[GreeProp.SENSOR_ENERGY_TOTAL.value] = 2908
    device, transport = await bind(unit)

    try:
        assert device.features[EnergyTotal].value == 290.8

        unit.values[GreeProp.SENSOR_ENERGY_TOTAL.value] = 2915
        await device.fetch_device_status()
        assert device.features[EnergyTotal].value == 291.5
    finally:
        await transport.disconnect()


async def test_a_unit_without_energy_meter_drops_elcall(
    unit: FakeGreeDevice,
) -> None:
    """The first poll drops ElcAll when the unit does not answer it."""
    unit.unsupported_props = {GreeProp.SENSOR_ENERGY_TOTAL.value}
    device, transport = await bind(unit)

    try:
        assert not device.state.uses(GreeProp.SENSOR_ENERGY_TOTAL)
        assert read(device, EnergyTotal) is None

        unit.reset_record()
        await device.fetch_device_status()

        polled = status_columns(unit)
        assert GreeProp.POWER.value in polled
        assert GreeProp.SENSOR_ENERGY_TOTAL.value not in polled
    finally:
        await transport.disconnect()


async def test_an_empty_energy_answer_drops_elcall(unit: FakeGreeDevice) -> None:
    """An empty string for ElcAll is treated as unsupported."""
    unit.values[GreeProp.SENSOR_ENERGY_TOTAL.value] = ""
    device, transport = await bind(unit)

    try:
        assert not device.state.uses(GreeProp.SENSOR_ENERGY_TOTAL)
        assert read(device, EnergyTotal) is None
    finally:
        await transport.disconnect()


async def test_elcen_over_udp_without_elcall_drops_both(
    unit: FakeGreeDevice,
) -> None:
    """Over UDP no push arrives, so ElcEn=1 without ElcAll gives no energy sensor."""
    unit.values[GreeProp.SENSOR_ENERGY_ENABLED.value] = 1
    unit.unsupported_props = {GreeProp.SENSOR_ENERGY_TOTAL.value}
    device, transport = await bind(unit)

    try:
        assert not device.state.uses(GreeProp.SENSOR_ENERGY_ENABLED)
        assert not device.state.uses(GreeProp.SENSOR_ENERGY_TOTAL)
        assert read(device, EnergyTotal) is None

        unit.reset_record()
        await device.fetch_device_status()
        polled = status_columns(unit)
        assert GreeProp.SENSOR_ENERGY_ENABLED.value not in polled
        assert GreeProp.SENSOR_ENERGY_TOTAL.value not in polled

        # ElcAll is not accepted from anywhere else either.
        device._process_new_state({GreeProp.SENSOR_ENERGY_TOTAL.value: "2908"})  # noqa: SLF001
        assert read(device, EnergyTotal) is None
    finally:
        await transport.disconnect()


async def test_elcen_keeps_accepting_pushed_elcall_when_poll_omits_it(
    unit: FakeGreeDevice, broker: FakeMqttBroker
) -> None:
    """Firmware 2.07 answers ElcEn=1 in polls and sends ElcAll only via pushes."""
    unit.values[GreeProp.SENSOR_ENERGY_ENABLED.value] = 1
    unit.unsupported_props = {GreeProp.SENSOR_ENERGY_TOTAL.value}
    device, transport = await bind_over_mqtt(broker, unit)

    try:
        assert device.state.uses(GreeProp.SENSOR_ENERGY_ENABLED)
        assert not device.state.uses(GreeProp.SENSOR_ENERGY_TOTAL)
        assert read(device, EnergyTotal) is None

        # ElcAll is no longer polled, so subsequent polls do not ask for it.
        unit.reset_record()
        await device.fetch_device_status()
        polled = [
            col
            for pack in unit.packs
            if pack.get("t") == "status"
            for col in pack["cols"]
        ]
        assert GreeProp.SENSOR_ENERGY_TOTAL.value not in polled

        # An unsolicited status push carrying ElcAll is still accepted.
        device._process_new_state({GreeProp.SENSOR_ENERGY_TOTAL.value: "2908"})  # noqa: SLF001
        assert device.state.uses(GreeProp.SENSOR_ENERGY_TOTAL)
        assert device.features[EnergyTotal].value == 290.8
    finally:
        await transport.disconnect()


def test_elcen_is_asked_only_once_in_a_full_sweep() -> None:
    """ElcEn moved from OtherProps to GreeProp, not into both."""
    assert GreeProp.SENSOR_ENERGY_ENABLED.value == "ElcEn"
    assert "ElcEn" not in {prop.value for prop in OtherProps}
