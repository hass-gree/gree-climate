"""Tests for the option "Room temperature from" (issue 592) in Home Assistant."""

from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any

try:
    import probatio
except ImportError:
    import voluptuous as probatio  # type: ignore[no-redef]
import pytest

from custom_components.gree_custom.aiogree.features import KINDS
from custom_components.gree_custom.aiogree.features.sensors import RoomTemperature
from custom_components.gree_custom.config_flow import _copied_options
from custom_components.gree_custom.config_schema import setup_device_options_schema
from custom_components.gree_custom.const import (
    CONF_DEVICE_OPTIONS,
    CONF_DEVICES,
    CONF_ROOM_TEMPERATURE_COLUMN,
    ROOM_TEMPERATURE_COLUMNS,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from tests.config_flow.conftest import MAC_A, GreeEnv, form_input, submit
from tests.config_flow.test_half_degrees import device_options_form, yaml_options
from tests.config_flow.test_translations import LANGUAGES, translations


async def test_the_option_sets_the_room_column(
    hass: HomeAssistant, gree: GreeEnv
) -> None:
    """A unit with two room temperatures gets the choice, automatic by default."""
    gree.devices[MAC_A].values.update({"TemSen": 61, "EnvTem": 64})
    result = await device_options_form(hass, gree)
    assert form_input(result)[CONF_ROOM_TEMPERATURE_COLUMN] == "auto"

    result = await submit(hass, result, **{CONF_ROOM_TEMPERATURE_COLUMN: "envtem"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    entry = result["result"]
    options: Mapping[str, Any] = entry.data[CONF_DEVICES][MAC_A][CONF_DEVICE_OPTIONS]
    assert options[CONF_ROOM_TEMPERATURE_COLUMN] == "envtem"
    device = entry.runtime_data[MAC_A].device
    assert device.features[RoomTemperature].value == 24

    # Edit device reads the running device, which no longer polls TemSen
    schema = setup_device_options_schema(hass, device, options)
    defaults = {str(key.schema): key for key in schema.schema}
    assert defaults[CONF_ROOM_TEMPERATURE_COLUMN].default() == "envtem"
    gree.assert_only_entry_connections()


@pytest.mark.parametrize("values", [{"EnvTem": 0}, {"TemSen": 0, "EnvTem": 64}])
async def test_a_unit_with_one_room_temperature_gets_no_option(
    hass: HomeAssistant, gree: GreeEnv, values: dict[str, int]
) -> None:
    """There is nothing to choose, so the form does not ask."""
    gree.devices[MAC_A].values.update({"TemSen": 61, **values})

    result = await device_options_form(hass, gree)

    assert CONF_ROOM_TEMPERATURE_COLUMN not in form_input(result)


@pytest.mark.parametrize("choice", list(ROOM_TEMPERATURE_COLUMNS))
def test_yaml_takes_every_choice(choice: str) -> None:
    """The YAML block has the same choices as the form."""
    options = yaml_options(**{CONF_ROOM_TEMPERATURE_COLUMN: choice})
    assert options[CONF_ROOM_TEMPERATURE_COLUMN] == choice


def test_yaml_refuses_another_value() -> None:
    """A typing error must not fall back to automatic without a word."""
    with pytest.raises(probatio.Invalid):
        yaml_options(**{CONF_ROOM_TEMPERATURE_COLUMN: "TemSens"})


def test_the_choice_is_not_copied_to_the_next_device() -> None:
    """Units of one series differ, so every unit starts with automatic."""
    unit: Any = SimpleNamespace(kind=next(iter(KINDS.values())))
    assert _copied_options(unit, {CONF_ROOM_TEMPERATURE_COLUMN: "envtem"}) == {}


@pytest.mark.parametrize("language", LANGUAGES)
def test_every_choice_has_a_text(language: str) -> None:
    """A choice without a text shows its raw key in the form."""
    choices = translations(language)["selector"][CONF_ROOM_TEMPERATURE_COLUMN]
    assert set(choices["options"]) == set(ROOM_TEMPERATURE_COLUMNS)
