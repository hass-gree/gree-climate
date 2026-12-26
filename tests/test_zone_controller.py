"""Tests for a zone controller: a ducted unit and its zones behind one WiFi module.

A zone controller is a gateway like a VRF gateway, but its sub-units are not
indoor units. Sub-unit `00` is the ducted unit, which numbers its modes in its
own way, has turbo as a fan speed, and has Quiet, X-Fan and Energy Saving in
other columns. The other sub-units are zones, with an on/off state and a
target temperature. See docs/protocol.md.
"""

# pylint: disable=redefined-outer-name
# A test takes a fixture as an argument with the same name. That is the
# pytest pattern, not shadowing.

from collections.abc import AsyncIterator
from typing import Any

from aiogree.api import (
    DeviceType,
    FanSpeed,
    GreeProp,
    OperationMode,
    SubListForm,
    TemperatureUnits,
)
from aiogree.device import GreeDevice
from aiogree.errors import (
    GreeEnergySavingUnavailable,
    GreeModeUnavailable,
    GreeTurboUnavailable,
)
from aiogree.features.comfort import EnergySaving, ZoneEnergySaving
from aiogree.features.fan import Fan, Quiet, Turbo
from aiogree.features.mode import Mode, in_its_modes
from aiogree.features.on_off import XFan
from aiogree.features.power import Beeper, Power
from aiogree.features.temperature import TargetTemperature, TemperatureUnit
from aiogree.transport_udp import GreeUdpTransport
import pytest

from .conftest import DISCOVERY_PORT, DiscoverOne, RecordingHandler
from .fakes.device import FakeGreeDevice
from .fakes.vrf import FakeVrfGateway
from .fakes.zone import PANEL_COLUMNS, ZONE_CONTROLLER_MAC, FakeZoneController


@pytest.fixture
async def controller() -> AsyncIterator[FakeZoneController]:
    """Start a fake zone controller with four zones."""
    fake = FakeZoneController()
    await fake.start()
    try:
        yield fake
    finally:
        fake.close()


async def bind_unit(
    gateway: FakeGreeDevice, suffix: str
) -> tuple[GreeDevice, GreeUdpTransport]:
    """Bind the sub-unit with this MAC suffix behind the gateway."""
    transport = GreeUdpTransport(gateway.host, gateway.port, max_retries=1, timeout=0.3)
    device = GreeDevice(name=f"Unit {suffix}", mac_addr=f"{gateway.mac}{suffix}")
    await device.bind_with_transport(
        local_controller_mac=gateway.mac, local_transport=transport
    )
    return device, transport


@pytest.fixture
async def ac_unit(controller: FakeZoneController) -> AsyncIterator[GreeDevice]:
    """Bind the ducted unit of the zone controller."""
    device, transport = await bind_unit(controller, "00")
    try:
        yield device
    finally:
        await transport.disconnect()


@pytest.fixture
async def zone(controller: FakeZoneController) -> AsyncIterator[GreeDevice]:
    """Bind zone 1 of the zone controller."""
    device, transport = await bind_unit(controller, "01")
    try:
        yield device
    finally:
        await transport.disconnect()


#
# Discovery
#


async def test_discovery_names_the_ducted_unit_and_the_zones(
    loopback_ip: str, discover_one: DiscoverOne, gree_logs: RecordingHandler
) -> None:
    """Every unit says "zone". Discovery names them from the model id and MAC."""
    controller = FakeZoneController()
    await controller.start(loopback_ip, DISCOVERY_PORT)
    try:
        found = await discover_one(controller.host, timeout=1)
    finally:
        controller.close()

    assert [(d.name, d.mac) for d in found] == [
        ("AC unit", f"{ZONE_CONTROLLER_MAC}00"),
        ("Zone 1", f"{ZONE_CONTROLLER_MAC}01"),
        ("Zone 2", f"{ZONE_CONTROLLER_MAC}02"),
        ("Zone 3", f"{ZONE_CONTROLLER_MAC}03"),
        ("Zone 4", f"{ZONE_CONTROLLER_MAC}04"),
    ]
    assert {d.mac_controller_local for d in found} == {ZONE_CONTROLLER_MAC}
    # The two subList forms get no answer, which the transport warns about.
    # Only the warnings about the sub-device list itself would be a problem.
    assert not any("sub-devices" in line for line in gree_logs.warnings())


async def test_discovery_names_come_from_the_controller_name_and_the_suffix(
    loopback_ip: str, discover_one: DiscoverOne
) -> None:
    """The model ids in the sub-device list are not used, only the name and the MAC."""

    class OtherIds(FakeZoneController):
        def sub_devices(self, form: SubListForm) -> list[dict[str, str]]:
            return [{**unit, "mid": "1234"} for unit in super().sub_devices(form)]

    controller = OtherIds()
    await controller.start(loopback_ip, DISCOVERY_PORT)
    try:
        found = await discover_one(controller.host, timeout=1)
    finally:
        controller.close()

    assert [d.name for d in found] == [
        "AC unit",
        "Zone 1",
        "Zone 2",
        "Zone 3",
        "Zone 4",
    ]


#
# The ducted unit
#


async def test_the_ducted_unit_is_recognised(ac_unit: GreeDevice) -> None:
    """The name in the info columns and the 00 suffix make it the ducted unit."""
    assert ac_unit.device_type is DeviceType.ZONE_CONTROLLER


async def test_the_ducted_unit_has_no_target_temperature(
    controller: FakeZoneController, ac_unit: GreeDevice
) -> None:
    """It answers StTem and StFahFlg, always with 0, the same as a zone at 16 degrees.

    Only the type tells them apart, so the ducted unit stops asking for both.
    """
    controller.reset_record()
    await ac_unit.fetch_device_status()

    asked = {col for pack in controller.packs for col in pack.get("cols", [])}
    assert not asked & {"StTem", "StFahFlg"}
    assert "TemUnit" in asked
    assert ac_unit.features.get(TargetTemperature) is None


async def test_the_device_type_is_in_the_diagnostics(
    ac_unit: GreeDevice, zone: GreeDevice
) -> None:
    """The type helps when a user sends diagnostics."""
    assert ac_unit.gather_diagnostics()["info"]["device_type"] == "zone_controller"
    assert zone.gather_diagnostics()["info"]["device_type"] == "zone"
    assert ac_unit.gather_diagnostics()["kind"]["drives_zones"] is True
    assert zone.gather_diagnostics()["kind"]["has_climate"] is False


@pytest.mark.parametrize(
    ("raw", "mode"),
    [
        (1, OperationMode.cool),
        (2, OperationMode.heat),
        (3, OperationMode.dry),
        (4, OperationMode.fan),
        (5, OperationMode.auto),
    ],
)
async def test_the_ducted_unit_reads_its_own_mode_numbers(
    controller: FakeZoneController, ac_unit: GreeDevice, raw: int, mode: OperationMode
) -> None:
    """Mode 4 is Fan, not Heat, and mode 5 (Auto) does not raise."""
    controller.units[controller.ac_unit]["Mod"] = raw

    await ac_unit.fetch_device_status()

    assert ac_unit.features[Mode].value is mode


async def test_the_ducted_unit_is_sent_its_own_mode_numbers(
    controller: FakeZoneController, ac_unit: GreeDevice
) -> None:
    """Heat goes out as 2, and the zones follow the ducted unit."""
    ac_unit.features[Mode].set(OperationMode.heat)

    await ac_unit.push_device_status()

    assert controller.units[controller.ac_unit]["Mod"] == 2
    assert controller.units[controller.zone_macs[0]]["Mod"] == 2
    assert ac_unit.features[Mode].value is OperationMode.heat


async def test_turbo_is_a_fan_speed(
    controller: FakeZoneController, ac_unit: GreeDevice
) -> None:
    """There is no turbo column. Turbo is fan speed 6."""
    controller.units[controller.ac_unit]["Mod"] = 1
    await ac_unit.fetch_device_status()
    assert ac_unit.features.used(Turbo) is not None

    ac_unit.features[Turbo].set(True)
    await ac_unit.push_device_status()

    assert controller.units[controller.ac_unit]["WdSpd"] == 6
    assert ac_unit.features[Turbo].value is True
    assert ac_unit.features[Fan].value is FanSpeed.high

    ac_unit.features[Turbo].set(False)
    await ac_unit.push_device_status()

    assert controller.units[controller.ac_unit]["WdSpd"] == FanSpeed.high.value
    assert ac_unit.features[Turbo].value is False


async def test_turbo_is_refused_outside_cool_and_heat(ac_unit: GreeDevice) -> None:
    """The fake starts in Fan mode, where the panel offers no turbo either."""
    assert ac_unit.features[Mode].value is OperationMode.fan

    with pytest.raises(GreeTurboUnavailable):
        ac_unit.features[Turbo].set(True)


async def test_leaving_cool_ends_turbo(
    controller: FakeZoneController, ac_unit: GreeDevice
) -> None:
    """A mode without turbo gets the highest normal fan speed instead."""
    controller.units[controller.ac_unit].update({"Mod": 1, "WdSpd": 6})
    await ac_unit.fetch_device_status()

    ac_unit.features[Mode].set(OperationMode.fan)
    await ac_unit.push_device_status()

    assert controller.units[controller.ac_unit]["Mod"] == 4
    assert controller.units[controller.ac_unit]["WdSpd"] == FanSpeed.high.value


#
# Zones
#


async def test_a_zone_is_recognised_and_polls_its_target_temperature(
    controller: FakeZoneController, zone: GreeDevice
) -> None:
    """A zone asks for StTem and reads it as degrees Celsius minus 16."""
    assert zone.device_type is DeviceType.ZONE
    assert zone.state.uses(GreeProp.TARGET_TEMPERATURE_2)
    assert zone.features[TargetTemperature].value == 18

    controller.units[controller.zone_macs[0]]["StTem"] = 5
    await zone.fetch_device_status()

    assert zone.features[TargetTemperature].value == 21


async def test_a_zone_at_16_degrees_keeps_its_target_temperature(
    controller: FakeZoneController,
) -> None:
    """StTem 0 is 16 degrees, a valid value. Only a column the zone does not answer is dropped."""
    controller.units[controller.zone_macs[0]]["StTem"] = 0
    zone, transport = await bind_unit(controller, "01")
    try:
        assert zone.state.uses(GreeProp.TARGET_TEMPERATURE_2)
        assert zone.state.uses(GreeProp.TARGET_TEMPERATURE_BIT_2)
        assert zone.features[TargetTemperature].value == 16
    finally:
        await transport.disconnect()


async def test_a_zone_target_temperature_is_sent_minus_16(
    controller: FakeZoneController, zone: GreeDevice
) -> None:
    """19 degrees goes out as 3, without SetTem, and values outside 16 to 30 are clamped."""
    controller.reset_record()
    zone.features[TargetTemperature].set(19)
    await zone.push_device_status()

    assert controller.units[controller.zone_macs[0]]["StTem"] == 3
    sent = {
        column
        for pack in controller.packs
        if pack.get("t") == "cmd"
        for column in pack["opt"]
    }
    assert "StTem" in sent
    assert not sent & {"SetTem", "TemRec"}

    zone.features[TargetTemperature].set(35)
    await zone.push_device_status()

    assert controller.units[controller.zone_macs[0]]["StTem"] == 14


async def test_a_zone_target_is_still_sent_in_auto(
    controller: FakeZoneController, zone: GreeDevice
) -> None:
    """The device does not refuse. After a switch from Auto the zones still report Auto, and the recall must go out."""
    for unit in controller.units.values():
        unit["Mod"] = 5
    await zone.fetch_device_status()

    zone.features[TargetTemperature].set(21)
    await zone.push_device_status()

    assert controller.units[controller.zone_macs[0]]["StTem"] == 5


async def test_a_zone_takes_half_degrees_in_celsius(
    controller: FakeZoneController, zone: GreeDevice
) -> None:
    """The bit is the half degree, like TemRec. Seen on the real controller: 2 and 1 stay 18.5."""
    values = controller.units[controller.zone_macs[0]]
    zone.features[TargetTemperature].set_half_degrees(True)

    zone.features[TargetTemperature].set(18.5)
    await zone.push_device_status()
    assert (values["StTem"], values["StFahFlg"]) == (2, 1)
    await zone.fetch_device_status()
    assert zone.features[TargetTemperature].value == 18.5

    zone.features[TargetTemperature].set(21.2)
    await zone.push_device_status()
    assert (values["StTem"], values["StFahFlg"]) == (5, 0)


async def test_a_zone_uses_half_degrees_until_the_user_says_no(
    controller: FakeZoneController, zone: GreeDevice
) -> None:
    """An entry without the option, as after the upgrade, keeps the 0.5 step."""
    values = controller.units[controller.zone_macs[0]]
    zone.features[TargetTemperature].set_half_degrees(None)

    assert zone.features[TargetTemperature].default_half_degrees
    assert zone.features[TargetTemperature].step == 0.5
    zone.features[TargetTemperature].set(19.5)
    await zone.push_device_status()
    assert (values["StTem"], values["StFahFlg"]) == (3, 1)

    zone.features[TargetTemperature].set_half_degrees(False)
    assert zone.features[TargetTemperature].step == 1


async def test_an_option_set_before_the_bind_survives_the_new_kind(
    controller: FakeZoneController,
) -> None:
    """A device is a standalone unit until the bind finds that it is a zone."""
    transport = GreeUdpTransport(
        controller.host, controller.port, max_retries=1, timeout=0.3
    )
    device = GreeDevice(name="Zone 1", mac_addr=controller.zone_macs[0])
    device.features[TargetTemperature].set_half_degrees(False)
    device.features[Beeper].set(True)
    try:
        await device.bind_with_transport(
            local_controller_mac=controller.mac, local_transport=transport
        )

        assert not device.kind.has_climate
        assert device.features[TargetTemperature].default_half_degrees
        assert device.features[TargetTemperature].step == 1
        assert device.features[Beeper].value is True
    finally:
        await transport.disconnect()


async def test_the_ac_unit_of_a_zone_controller_has_no_half_degree_default(
    ac_unit: GreeDevice,
) -> None:
    """Only zones default to half degrees, and the ducted unit offers none."""
    assert ac_unit.features.get(TargetTemperature) is None


#
# Fahrenheit. The values are the ones the wall panel showed.
#


def set_unit(controller: FakeZoneController, unit: TemperatureUnits) -> None:
    """Change the unit on the wall panel. Every unit of the controller follows."""
    for values in controller.units.values():
        values["TemUnit"] = unit.value


async def test_a_zone_in_fahrenheit_reads_its_bit_like_tem_rec(
    controller: FakeZoneController, zone: GreeDevice
) -> None:
    """StTem plus 16 and StFahFlg give the same Fahrenheit table as SetTem and TemRec."""
    set_unit(controller, TemperatureUnits.F)
    values = controller.units[controller.zone_macs[0]]
    seen = []
    for st_tem, bit in ((2, 0), (3, 0), (3, 1), (5, 1)):
        values.update({"StTem": st_tem, "StFahFlg": bit})
        await zone.fetch_device_status()
        seen.append(zone.features[TargetTemperature].value)

    assert zone.features[TemperatureUnit].value is TemperatureUnits.F
    assert seen == [64, 66, 67, 70]


async def test_a_zone_in_fahrenheit_is_sent_with_its_bit(
    controller: FakeZoneController, zone: GreeDevice
) -> None:
    """70 goes out as StTem 5 with StFahFlg 1, 66 as 3 with 0. Fahrenheit is whole degrees."""
    set_unit(controller, TemperatureUnits.F)
    await zone.fetch_device_status()
    values = controller.units[controller.zone_macs[0]]

    zone.features[TargetTemperature].set(70)
    await zone.push_device_status()
    assert (values["StTem"], values["StFahFlg"]) == (5, 1)

    zone.features[TargetTemperature].set(66)
    await zone.push_device_status()
    assert (values["StTem"], values["StFahFlg"]) == (3, 0)

    # Home Assistant converts 21 C to 69.8 F
    zone.features[TargetTemperature].set(69.8)
    await zone.push_device_status()
    assert (values["StTem"], values["StFahFlg"]) == (5, 1)


async def test_a_celsius_target_clears_the_bit(
    controller: FakeZoneController, zone: GreeDevice
) -> None:
    """The controller keeps an old bit when only StTem comes, so it is always sent."""
    values = controller.units[controller.zone_macs[0]]
    values["StFahFlg"] = 1
    await zone.fetch_device_status()

    zone.features[TargetTemperature].set(22)
    await zone.push_device_status()

    assert (values["StTem"], values["StFahFlg"]) == (6, 0)


async def test_the_unit_is_set_on_the_ducted_unit_and_the_zones_follow(
    controller: FakeZoneController, ac_unit: GreeDevice, zone: GreeDevice
) -> None:
    """TemUnit, not TemUn, written to the ducted unit. The zones read it at the next poll."""
    assert ac_unit.state.uses(GreeProp.TARGET_TEMPERATURE_UNIT_2)
    assert not ac_unit.state.uses(GreeProp.TARGET_TEMPERATURE_UNIT_1)

    ac_unit.features[TemperatureUnit].set(TemperatureUnits.F)
    await ac_unit.push_device_status()
    await zone.fetch_device_status()

    assert {values["TemUnit"] for values in controller.units.values()} == {1}
    assert zone.features[TemperatureUnit].value is TemperatureUnits.F
    assert zone.features[TargetTemperature].value == 64


async def test_a_zone_is_opened_and_closed_with_its_power(
    controller: FakeZoneController, zone: GreeDevice
) -> None:
    """A zone damper is the Pow column of the zone."""
    zone.features[Power].set(False)
    await zone.push_device_status()

    assert controller.units[controller.zone_macs[0]]["Pow"] == 0
    assert controller.units[controller.ac_unit]["Pow"] == 1


#
# The functions of the wall panel on the ducted unit: Quiet, X-Fan and Energy
# Saving with its two limits. Each was checked on the wall panel of a real
# controller.
#

BEEPER_COLUMNS = {GreeProp.BEEPER.value, GreeProp.BEEPER_NEW.value}


def commands(controller: FakeZoneController) -> list[dict[str, Any]]:
    """Return the values of every command since the last reset_record().

    Without the beeper columns, which every command carries.
    """
    return [
        {
            column: value
            for column, value in zip(pack["opt"], pack["p"], strict=True)
            if column not in BEEPER_COLUMNS
        }
        for pack in controller.packs
        if pack.get("t") == "cmd"
    ]


async def set_ac_unit(
    controller: FakeZoneController, ac_unit: GreeDevice, **values: int
) -> None:
    """Change the ducted unit on the wall panel, and read it."""
    controller.units[controller.ac_unit].update(values)
    await ac_unit.fetch_device_status()
    controller.reset_record()


async def test_only_the_ducted_unit_keeps_the_panel_columns(
    controller: FakeZoneController, ac_unit: GreeDevice, zone: GreeDevice
) -> None:
    """A zone answers them with 0, but the functions belong to the ducted unit."""
    controller.reset_record()
    await ac_unit.fetch_device_status()
    await zone.fetch_device_status()

    asked: dict[str, set[str]] = {}
    for pack in controller.packs:
        asked.setdefault(pack.get("mac", ""), set()).update(pack.get("cols", []))
    assert asked[controller.ac_unit] >= set(PANEL_COLUMNS)
    assert not asked[controller.zone_macs[0]] & set(PANEL_COLUMNS)

    for feature in (Quiet, XFan, EnergySaving):
        assert feature in ac_unit.features
        assert feature not in zone.features
    assert not any(zone.state.answers(GreeProp(column)) for column in PANEL_COLUMNS)


async def test_quiet_is_quier_on_the_ducted_unit(
    controller: FakeZoneController, ac_unit: GreeDevice
) -> None:
    """The firmware spells it Quier, and the wall panel writes 1, not 2."""
    await set_ac_unit(controller, ac_unit, Mod=1, WdSpd=2)
    assert ac_unit.features.used(Quiet) is not None

    ac_unit.features[Quiet].set(True)
    await ac_unit.push_device_status()
    assert ac_unit.features[Quiet].value is True

    ac_unit.features[Quiet].set(False)
    await ac_unit.push_device_status()

    assert commands(controller) == [{"Quier": 1}, {"Quier": 0}]
    assert ac_unit.features[Quiet].value is False


async def test_quiet_from_turbo_goes_to_high_in_the_same_command(
    controller: FakeZoneController, ac_unit: GreeDevice
) -> None:
    """The controller does not take Quiet in Turbo. The wall panel goes to High."""
    await set_ac_unit(controller, ac_unit, Mod=1, WdSpd=6)

    ac_unit.features[Quiet].set(True)
    await ac_unit.push_device_status()

    assert commands(controller) == [{"Quier": 1, "WdSpd": FanSpeed.high.value}]
    assert controller.units[controller.ac_unit]["Quier"] == 1
    assert ac_unit.features[Turbo].value is False


async def test_turbo_turns_quiet_off(
    controller: FakeZoneController, ac_unit: GreeDevice
) -> None:
    """As on the wall panel."""
    await set_ac_unit(controller, ac_unit, Mod=2, WdSpd=3, Quier=1)

    ac_unit.features[Turbo].set(True)
    await ac_unit.push_device_status()

    assert commands(controller) == [{"Quier": 0, "WdSpd": 6}]
    assert ac_unit.features[Quiet].value is False


async def test_x_fan_is_the_dry_column_on_the_ducted_unit(
    controller: FakeZoneController, ac_unit: GreeDevice
) -> None:
    """Dry is the name of the X-Fan column here, not a mode."""
    await set_ac_unit(controller, ac_unit, Mod=1)
    assert ac_unit.features.used(XFan) is not None

    ac_unit.features[XFan].set(True)
    await ac_unit.push_device_status()

    assert commands(controller) == [{"Dry": 1}]
    assert ac_unit.features[XFan].value is True
    assert ac_unit.features[Mode].value is OperationMode.cool


async def test_a_second_bind_still_offers_a_feature_that_is_off(
    controller: FakeZoneController,
) -> None:
    """The options form must still offer it. Its column is not polled then."""
    transport = GreeUdpTransport(
        controller.host, controller.port, max_retries=1, timeout=0.3
    )
    device = GreeDevice(
        name="AC unit",
        mac_addr=controller.ac_unit,
        capabilities=[
            prop
            for prop in GreeProp
            if prop not in (GreeProp.FEAT_XFAN, GreeProp.FEAT_XFAN_2)
        ],
    )
    try:
        for _ in range(2):
            await device.bind_with_transport(
                local_controller_mac=controller.mac, local_transport=transport
            )
            assert device.features.offers(XFan)
            assert device.features.used(XFan) is None
            assert GreeProp.FEAT_XFAN_2 not in device.state.polled_properties
    finally:
        await transport.disconnect()


@pytest.mark.parametrize("raw", [1, 2, 3, 4], ids=["cool", "heat", "dry", "fan"])
async def test_energy_saving_is_available_in_every_mode_but_auto(
    controller: FakeZoneController, ac_unit: GreeDevice, raw: int
) -> None:
    """Not only in Cool, as on other units."""
    await set_ac_unit(controller, ac_unit, Mod=raw)
    energy_saving = ac_unit.features[EnergySaving]
    assert energy_saving.used()
    assert in_its_modes(energy_saving)

    energy_saving.set(True)
    await ac_unit.push_device_status()

    assert commands(controller) == [{"EnSvSt": 1}]
    assert energy_saving.value is True


async def test_energy_saving_is_refused_in_auto(
    controller: FakeZoneController, ac_unit: GreeDevice
) -> None:
    """Energy Saving turned on in Auto makes the controller leave Auto for Heat."""
    await set_ac_unit(controller, ac_unit, Mod=5)
    assert not in_its_modes(ac_unit.features[EnergySaving])

    with pytest.raises(GreeEnergySavingUnavailable):
        ac_unit.features[EnergySaving].set(True)
    await ac_unit.push_device_status()

    assert commands(controller) == []


async def test_energy_saving_stays_on_through_a_mode_change(
    controller: FakeZoneController, ac_unit: GreeDevice
) -> None:
    """Other units turn it off when they leave Cool. The wall panel keeps it on."""
    await set_ac_unit(controller, ac_unit, Mod=1, EnSvSt=1)

    ac_unit.features[Mode].set(OperationMode.heat)
    await ac_unit.push_device_status()

    assert commands(controller) == [{"Mod": 2}]
    assert ac_unit.features[EnergySaving].value is True


async def test_auto_is_refused_while_energy_saving_is_on(
    controller: FakeZoneController, ac_unit: GreeDevice
) -> None:
    """The controller does not take Auto then, and would still move the zone targets."""
    await set_ac_unit(controller, ac_unit, Mod=1, EnSvSt=1)
    assert ac_unit.features.refused_modes == {OperationMode.auto}

    with pytest.raises(GreeModeUnavailable):
        ac_unit.features[Mode].set(OperationMode.auto)
    await ac_unit.push_device_status()

    assert commands(controller) == []
    assert ac_unit.features[EnergySaving].value is True


async def test_auto_is_taken_while_energy_saving_is_off(
    controller: FakeZoneController, ac_unit: GreeDevice
) -> None:
    """Only energy saving keeps the controller out of Auto."""
    await set_ac_unit(controller, ac_unit, Mod=1)
    assert not ac_unit.features.refused_modes

    ac_unit.features[Mode].set(OperationMode.auto)
    await ac_unit.push_device_status()

    assert commands(controller) == [{"Mod": 5}]


async def test_a_fan_speed_keeps_energy_saving_on(
    controller: FakeZoneController, ac_unit: GreeDevice
) -> None:
    """On other units a fan speed turns it off. Here it limits the zone targets."""
    await set_ac_unit(controller, ac_unit, Mod=1, WdSpd=0, EnSvSt=1)
    assert not ac_unit.features.fan_and_target_ignored

    ac_unit.features[Fan].set(FanSpeed.low)
    await ac_unit.push_device_status()

    assert commands(controller) == [{"WdSpd": FanSpeed.low.value}]
    assert ac_unit.features[EnergySaving].value is True


async def test_the_energy_saving_limits_are_read_like_a_zone_target(
    controller: FakeZoneController, ac_unit: GreeDevice
) -> None:
    """Degrees Celsius minus 16, as the wall panel showed them: 24 and 20."""
    await set_ac_unit(controller, ac_unit, CoolSvStTemMin=8, HeatSvStTemMax=4)
    energy_saving = ac_unit.features[ZoneEnergySaving]

    assert energy_saving.limit(OperationMode.cool) == 24
    assert energy_saving.limit(OperationMode.heat) == 20
    assert energy_saving.limit(OperationMode.dry) is None


async def test_an_energy_saving_limit_is_sent_with_its_bit(
    controller: FakeZoneController, ac_unit: GreeDevice
) -> None:
    """Whole degrees. In Fahrenheit the bit picks the degree, as for a zone."""
    await set_ac_unit(controller, ac_unit, CSvStTemMinFlg=1)
    energy_saving = ac_unit.features[ZoneEnergySaving]

    energy_saving.set_limit(OperationMode.cool, 17)
    await ac_unit.push_device_status()
    assert commands(controller) == [{"CoolSvStTemMin": 1, "CSvStTemMinFlg": 0}]

    set_unit(controller, TemperatureUnits.F)
    await set_ac_unit(controller, ac_unit)
    energy_saving.set_limit(OperationMode.heat, 72)
    await ac_unit.push_device_status()
    assert commands(controller) == [{"HeatSvStTemMax": 6, "HSvStTemMaxFlg": 1}]
    assert energy_saving.limit(OperationMode.heat) == 72


#
# Other devices are not affected
#


ZONE_COLUMNS = {"StTem", "StFahFlg", "TemUnit"}


async def test_a_normal_unit_asks_for_the_zone_columns_only_once() -> None:
    """The first poll drops what a unit does not answer. After it, the same columns as before."""
    unit = FakeGreeDevice(unsupported_props=ZONE_COLUMNS)
    await unit.start()
    transport = GreeUdpTransport(unit.host, unit.port, max_retries=1, timeout=0.3)
    try:
        device = GreeDevice(name="Study", mac_addr=unit.mac)
        await device.bind_with_transport(
            local_controller_mac=unit.mac, local_transport=transport
        )
        first = {col for pack in unit.packs for col in pack.get("cols", [])}
        unit.reset_record()
        await device.fetch_device_status()
    finally:
        await transport.disconnect()
        unit.close()

    later = {col for pack in unit.packs for col in pack.get("cols", [])}
    assert first >= ZONE_COLUMNS
    assert not later & ZONE_COLUMNS
    assert device.device_type is DeviceType.AC_UNIT


OLD_COLUMNS = [
    GreeProp.TARGET_TEMPERATURE_1,
    GreeProp.TARGET_TEMPERATURE_BIT_1,
    GreeProp.TARGET_TEMPERATURE_UNIT_1,
]
NEW_COLUMNS = [
    GreeProp.TARGET_TEMPERATURE_2,
    GreeProp.TARGET_TEMPERATURE_BIT_2,
    GreeProp.TARGET_TEMPERATURE_UNIT_2,
]


@pytest.mark.parametrize(
    ("unsupported", "kept", "dropped", "target"),
    [
        (set(), OLD_COLUMNS, NEW_COLUMNS, 21),
        ({"SetTem", "TemRec", "TemUn"}, NEW_COLUMNS, OLD_COLUMNS, 67),
    ],
    ids=["the old columns win", "only the new columns"],
)
async def test_each_temperature_group_keeps_the_column_the_device_answers(
    unsupported: set[str],
    kept: list[GreeProp],
    dropped: list[GreeProp],
    target: float,
) -> None:
    """SetTem, TemRec and TemUn when the device answers them, as every unit did before.

    The new columns only without them: StTem 3 with bit 1 in Fahrenheit is 67.
    """
    fake = FakeGreeDevice(unsupported_props=unsupported)
    fake.values.update(
        {"SetTem": 21, "TemRec": 0, "TemUn": 0, "StTem": 3, "StFahFlg": 1, "TemUnit": 1}
    )
    await fake.start()
    transport = GreeUdpTransport(fake.host, fake.port, max_retries=1, timeout=0.3)
    try:
        device = GreeDevice(name="Study", mac_addr=fake.mac)
        await device.bind_with_transport(
            local_controller_mac=fake.mac, local_transport=transport
        )
    finally:
        await transport.disconnect()
        fake.close()

    assert all(device.state.uses(prop) for prop in kept)
    assert not any(device.state.uses(prop) for prop in dropped)
    assert device.features[TargetTemperature].value == target


async def test_a_unit_without_the_bit_gets_the_target_alone() -> None:
    """The bit only goes out to a unit that answers it."""
    fake = FakeGreeDevice(unsupported_props={"TemRec", "StFahFlg"})
    await fake.start()
    transport = GreeUdpTransport(fake.host, fake.port, max_retries=1, timeout=0.3)
    try:
        device = GreeDevice(name="Study", mac_addr=fake.mac)
        await device.bind_with_transport(
            local_controller_mac=fake.mac, local_transport=transport
        )
        fake.reset_record()
        device.features[TargetTemperature].set(22)
        await device.push_device_status()
    finally:
        await transport.disconnect()
        fake.close()

    sent = {
        column
        for pack in fake.packs
        if pack.get("t") == "cmd"
        for column in pack["opt"]
    }
    assert "SetTem" in sent
    assert not sent & {"TemRec", "StFahFlg"}
    assert not device.features[TargetTemperature].has_bit


async def test_a_unit_that_answers_both_columns_keeps_its_own() -> None:
    """Quiet, Blo and SvSt stay. The columns of a zone controller are dropped.

    The fake answers every column it is asked for. No feature of a standalone
    unit reads the columns of the ducted unit, so they are asked for once.
    """
    unit = FakeGreeDevice()
    await unit.start()
    transport = GreeUdpTransport(unit.host, unit.port, max_retries=1, timeout=0.3)
    try:
        device = GreeDevice(name="Study", mac_addr=unit.mac)
        await device.bind_with_transport(
            local_controller_mac=unit.mac, local_transport=transport
        )
        unit.reset_record()
        await device.fetch_device_status()
        device.features[Quiet].set(True)
        await device.push_device_status()
    finally:
        await transport.disconnect()
        unit.close()

    asked = {col for pack in unit.packs for col in pack.get("cols", [])}
    assert {"Quiet", "Blo", "SvSt"} <= asked
    assert not asked & set(PANEL_COLUMNS)
    assert unit.values["Quiet"] == 2
    assert ZoneEnergySaving not in device.features
    assert not any(device.state.answers(GreeProp(column)) for column in PANEL_COLUMNS)


async def test_a_vrf_indoor_unit_keeps_the_normal_mode_numbers() -> None:
    """A VRF gateway has another name, so mode 4 still means Heat there."""
    gateway = FakeVrfGateway()
    gateway.values.update({"Mod": 4, "name": gateway.name})
    await gateway.start()
    try:
        device, transport = await bind_unit(gateway, "01")
        await transport.disconnect()
    finally:
        gateway.close()

    assert device.device_type is DeviceType.VRF_UNIT
    assert device.features[Mode].value is OperationMode.heat
