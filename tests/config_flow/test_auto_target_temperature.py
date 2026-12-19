"""The target temperature in Auto, through the climate entity of a real Home Assistant.

In Auto a unit uses its own target temperature and reports that one, whatever
was sent. So a temperature set in Auto is refused. Given with another mode, it
goes out with that mode. The zones of a zone controller are covered in
test_zone_auto.py. See docs/protocol.md.
"""

import logging
from typing import Any

import pytest

from custom_components.gree_custom.const import DOMAIN
from homeassistant.components.climate import DOMAIN as CLIMATE_DOMAIN
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_ENTITY_ID, ATTR_TEMPERATURE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er, restore_state
from tests.config_flow.conftest import MAC_A, GreeEnv, add_entry
from tests.fakes.device import FakeGreeDevice
from tests.fakes.vrf import GATEWAY_MAC, FakeVrfGateway, sub_device_macs

AUTO, COOL = 0, 1
IN_AUTO = {"Pow": 1, "Mod": AUTO, "SetTem": 20, "TemRec": 0, "TemUn": 0}


async def add_unit(
    hass: HomeAssistant, gree: GreeEnv, kind: str, values: dict[str, Any]
) -> tuple[FakeGreeDevice, ConfigEntry]:
    """Add a standalone unit or the indoor unit of a VRF gateway."""
    if kind == "vrf":
        fake: FakeGreeDevice = FakeVrfGateway(sub_count=1)
        gree.devices["gateway"] = fake
        mac = sub_device_macs(GATEWAY_MAC, 1)[0]
    else:
        fake, mac = gree.devices[MAC_A], MAC_A
    fake.values.update(values)
    host = await gree.start_udp(fake)
    entry = await add_entry(hass, ["local"], [mac], [host])
    return fake, entry


def climate_of(hass: HomeAssistant, entry: ConfigEntry) -> str:
    """Return the entity id of the climate entity of the entry."""
    return next(
        e.entity_id
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if e.domain == CLIMATE_DOMAIN
    )


def commands(fake: FakeGreeDevice) -> list[dict[str, Any]]:
    """Return the commands the device got."""
    return [pack for pack in fake.packs if pack.get("t") == "cmd"]


async def set_temperature(hass: HomeAssistant, entry: ConfigEntry, **data: Any) -> None:
    """Call climate.set_temperature on the climate entity of the entry."""
    await hass.services.async_call(
        CLIMATE_DOMAIN,
        "set_temperature",
        {ATTR_ENTITY_ID: climate_of(hass, entry), **data},
        blocking=True,
    )


@pytest.mark.parametrize("kind", ["unit", "vrf"])
async def test_a_temperature_in_auto_is_refused(
    hass: HomeAssistant, gree: GreeEnv, kind: str
) -> None:
    """Refused before anything goes out, with a message for the user."""
    fake, entry = await add_unit(hass, gree, kind, IN_AUTO)
    assert hass.states.get(climate_of(hass, entry)).state == "auto"
    fake.reset_record()

    with pytest.raises(ServiceValidationError) as err:
        await set_temperature(hass, entry, **{ATTR_TEMPERATURE: 24})

    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == "auto_target_temperature"
    assert commands(fake) == []
    assert fake.values["SetTem"] == 20


@pytest.mark.parametrize("kind", ["unit", "vrf"])
async def test_a_temperature_with_another_mode_is_set_with_it(
    hass: HomeAssistant, gree: GreeEnv, kind: str
) -> None:
    """From Auto, a temperature given with Cool goes out with Cool."""
    fake, entry = await add_unit(hass, gree, kind, IN_AUTO)

    await set_temperature(hass, entry, **{ATTR_TEMPERATURE: 24, "hvac_mode": "cool"})

    assert (fake.values["Mod"], fake.values["SetTem"]) == (COOL, 24)


async def test_a_temperature_with_auto_is_ignored(
    hass: HomeAssistant, gree: GreeEnv, caplog: pytest.LogCaptureFixture
) -> None:
    """As before: the mode is set, the temperature is dropped with a warning."""
    fake, entry = await add_unit(hass, gree, "unit", {**IN_AUTO, "Mod": COOL})

    await set_temperature(hass, entry, **{ATTR_TEMPERATURE: 24, "hvac_mode": "auto"})

    assert (fake.values["Mod"], fake.values["SetTem"]) == (AUTO, 20)
    assert "Ignoring temperature when setting the device mode to AUTO" in caplog.text


async def test_an_off_unit_in_auto_takes_a_temperature(
    hass: HomeAssistant, gree: GreeEnv
) -> None:
    """An off unit shows Off, not Auto, so an automation can set a target first."""
    fake, entry = await add_unit(hass, gree, "unit", {**IN_AUTO, "Pow": 0})
    assert hass.states.get(climate_of(hass, entry)).state == "off"

    await set_temperature(hass, entry, **{ATTR_TEMPERATURE: 24})

    assert fake.values["SetTem"] == 24


async def test_the_target_is_not_restored_in_auto(
    hass: HomeAssistant, gree: GreeEnv, caplog: pytest.LogCaptureFixture
) -> None:
    """A restart in Auto sends no target and logs no error."""
    fake, entry = await add_unit(hass, gree, "unit", {**IN_AUTO, "SetTem": 24})
    restored = restore_state.async_get(hass)
    await restored.async_dump_states()
    assert await hass.config_entries.async_unload(entry.entry_id)

    # The unit set its own target meanwhile
    fake.values["SetTem"] = 20
    await restored.async_load()
    fake.reset_record()
    with caplog.at_level(logging.DEBUG):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert hass.states.get(climate_of(hass, entry)).attributes[ATTR_TEMPERATURE] == 20
    assert commands(fake) == []
    assert "Failed to restore the target_temperature" not in caplog.text
