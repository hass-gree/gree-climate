"""Every entity on a unit that leaves one column out, through a real Home Assistant.

A unit only answers the columns it has. An entity asks the feature behind it,
so an entity must not exist, or must show no value, when its column is missing.
A unit with the display column but without the light sensor column made the
Light Sensor switch fail.
"""

import logging
from typing import Any

import pytest

from custom_components.gree_custom.aiogree.api import POLLED_PROPS, GreeProp
from custom_components.gree_custom.aiogree.features.fan import Fan, Turbo
from custom_components.gree_custom.aiogree.features.swing import VerticalSwing
from custom_components.gree_custom.const import (
    ATTR_AUTO_LIGHT,
    ATTR_AUTO_XFAN,
    CONF_FEATURES,
    DOMAIN,
    FEATURE_CLASSES,
    GATTR_FEAT_LIGHT,
    GATTR_FEAT_SENSOR_LIGHT,
    GATTR_ZONE,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_ENTITY_ID, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from tests.config_flow.conftest import MAC_A, GreeEnv, add_entry
from tests.fakes.device import FakeGreeDevice
from tests.fakes.zone import FakeZoneController

ALL_FEATURES = [f for f in FEATURE_CLASSES if f != GATTR_ZONE]
PLATFORMS = (
    Platform.BINARY_SENSOR,
    Platform.CLIMATE,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
)
# The fake answers 0 for a column without a value. These would then count as a
# column the unit does not have. The display is on, because an entity that is
# unavailable is not read.
VALUES = {
    "Lig": 1,
    "Dmod": 0,
    "Dwet": 5,
    "ElcEn": 1,
    "ElcAll": 2908,
    "CompressorFqy": 30,
    "CompressorTem": 90,
    "InEvaTem": 50,
    "OutEvaTem": 45,
    "TemsSenOut": 55,
    "OutEnvTem": 55,
    "EnvTem": 61,
    "DwatSen": 45,
    "HumSen": 45,
}


@pytest.fixture(autouse=True)
def every_entity_enabled(entity_registry_enabled_by_default: None) -> None:
    """Also add the entities that are off by default."""


async def add_unit(
    hass: HomeAssistant, gree: GreeEnv, *missing: GreeProp, **values: Any
) -> tuple[FakeGreeDevice, ConfigEntry]:
    """Add a unit with every feature ticked, that leaves these columns out."""
    fake = gree.devices[MAC_A]
    fake.unsupported_props = {prop.value for prop in missing}
    fake.values.update(VALUES | values)
    host = await gree.start_udp(fake)
    entry = await add_entry(hass, ["local"], [MAC_A], [host])
    # An entry can hold a feature that the unit does not have, as YAML does.
    # The form does not allow that, so tick them after it.
    data = {**entry.data}
    _tick_every_feature(data)
    hass.config_entries.async_update_entry(entry, data=data)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    return fake, entry


def _tick_every_feature(data: Any) -> None:
    """Set every features list in the nested entry data to all features."""
    for key, value in data.items():
        if key == CONF_FEATURES:
            data[key] = ALL_FEATURES
        elif isinstance(value, dict):
            data[key] = dict(value)
            _tick_every_feature(data[key])


def entity_id(hass: HomeAssistant, entry: ConfigEntry, key: str) -> str | None:
    """Return the entity id of the entity with this key, or None."""
    return next(
        (
            e.entity_id
            for e in er.async_entries_for_config_entry(
                er.async_get(hass), entry.entry_id
            )
            if e.unique_id.endswith(f"_{key}") and hass.states.get(e.entity_id)
        ),
        None,
    )


@pytest.mark.parametrize("missing", POLLED_PROPS, ids=lambda prop: prop.name)
async def test_every_entity_works_without_one_column(
    hass: HomeAssistant,
    gree: GreeEnv,
    caplog: pytest.LogCaptureFixture,
    missing: GreeProp,
) -> None:
    """Every platform is set up, and reading its entities logs no error."""
    _, entry = await add_unit(hass, gree, missing)

    for coordinator in entry.runtime_data.values():
        await coordinator.async_refresh()
    await hass.async_block_till_done()

    expected = set(PLATFORMS)
    if missing in (GreeProp.FEATURE_HUMIDITY_CONTROL, GreeProp.FEATURE_HUMIDITY_TARGET):
        # The only number of a standalone unit is the target humidity, and
        # humidity control needs both columns when its mode reads 0.
        expected.remove(Platform.NUMBER)
    assert {state.domain for state in hass.states.async_all()} >= expected
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert not errors


async def test_a_unit_without_the_light_sensor_gets_no_switch_for_it(
    hass: HomeAssistant, gree: GreeEnv
) -> None:
    """The display switch stays. The sensor switch could never be on."""
    _, entry = await add_unit(hass, gree, GreeProp.FEAT_SENSOR_LIGHT)

    assert entity_id(hass, entry, GATTR_FEAT_LIGHT)
    assert entity_id(hass, entry, GATTR_FEAT_SENSOR_LIGHT) is None


@pytest.mark.parametrize(
    ("missing", "key"),
    [(GreeProp.FEAT_LIGHT, ATTR_AUTO_LIGHT), (GreeProp.FEAT_XFAN, ATTR_AUTO_XFAN)],
)
async def test_an_auto_switch_needs_the_feature_it_controls(
    hass: HomeAssistant, gree: GreeEnv, missing: GreeProp, key: str
) -> None:
    """A unit without the display or X-Fan has nothing to switch on its own."""
    _, entry = await add_unit(hass, gree, missing)

    assert entity_id(hass, entry, key) is None


async def test_the_climate_entity_sets_the_fan_and_the_swing(
    hass: HomeAssistant, gree: GreeEnv
) -> None:
    """The services reach the features, and turbo leaves the fan speed."""
    fake, entry = await add_unit(hass, gree, Pow=1, Mod=1)
    climate = next(s.entity_id for s in hass.states.async_all(Platform.CLIMATE))
    device = next(iter(entry.runtime_data.values())).device

    async def call(service: str, **data: str) -> None:
        await hass.services.async_call(
            Platform.CLIMATE, service, {ATTR_ENTITY_ID: climate, **data}, blocking=True
        )

    await call("set_fan_mode", fan_mode="turbo")
    assert fake.values["Tur"] == 1
    assert device.features[Turbo].value is True

    await call("set_fan_mode", fan_mode="low")
    assert fake.values["Tur"] == 0
    assert device.features[Fan].value.name == "low"

    swing = next(m for m in hass.states.get(climate).attributes["swing_modes"][1:])
    await call("set_swing_mode", swing_mode=swing)
    assert hass.states.get(climate).attributes["swing_mode"] == swing
    assert fake.values["SwUpDn"] == device.features[VerticalSwing].value.value


async def test_a_zone_that_does_not_answer_pow_gets_no_climate_entity(
    hass: HomeAssistant, gree: GreeEnv
) -> None:
    """The kind of the unit decides, not the columns it answered."""
    controller = FakeZoneController()
    zone = controller.zone_macs[0]
    del controller.units[zone]["Pow"]
    gree.devices["zone_controller"] = controller
    host = await gree.start_udp(controller)

    entry = await add_entry(hass, ["local"], [zone], [host])

    device = next(iter(entry.runtime_data.values())).device
    assert not device.kind.has_climate
    assert not hass.states.async_all(Platform.CLIMATE)
    assert entry.domain == DOMAIN
