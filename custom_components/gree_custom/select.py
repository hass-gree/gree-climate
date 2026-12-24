"""Support for Gree select entities (e.g., external temperature sensor selection)."""

from collections.abc import Callable
import logging
from typing import override

from homeassistant.components.select import SelectEntity, SelectEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .aiogree.api import AuxiliaryHeatMode, HumidityControlMode, TemperatureUnits
from .aiogree.device import GreeDevice
from .aiogree.errors import (
    GreeContinuousDryUnavailable,
    GreeHumidityControlUnavailable,
    GreeSmartDryUnavailable,
)
from .aiogree.features.comfort import AuxiliaryHeat
from .aiogree.features.humidity import HumidityControl
from .aiogree.features.mode import in_its_modes
from .aiogree.features.temperature import TemperatureUnit
from .const import (
    DOMAIN,
    GATTR_FEAT_AUXILIARY_HEAT,
    GATTR_FEAT_HUMIDITY,
    GATTR_TEMP_UNITS,
)
from .coordinator import GreeConfigEntry, GreeCoordinator
from .entity import GreeEntity, GreeEntityDescription
from .helpers import temperature_unit
from .platform_helpers import supported_descriptions

_LOGGER = logging.getLogger(__name__)


class GreeSelectDescription(
    GreeEntityDescription, SelectEntityDescription, frozen_or_thawed=True
):
    """Description of a Gree switch."""

    options_func: Callable[[GreeDevice], list[str]] | None = None
    value_func: Callable[[GreeDevice], str | None]
    set_func: Callable[[GreeDevice, str], None]
    updates_device: bool = True


def _set_humidity_control_mode(device: GreeDevice, mode: str) -> None:
    try:
        device.features[HumidityControl].set(HumidityControlMode[mode])

    except GreeHumidityControlUnavailable as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="humidity_mode_unavailable"
        ) from err

    except GreeSmartDryUnavailable as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="smart_dry_unavailable"
        ) from err

    except GreeContinuousDryUnavailable as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="continuous_dry_unavailable"
        ) from err


SELECT_TYPES: list[GreeSelectDescription] = [
    GreeSelectDescription(
        auto_device_support=True,
        key=GATTR_TEMP_UNITS,
        feature=TemperatureUnit,
        translation_key=GATTR_TEMP_UNITS,
        # Every sub-unit of a zone controller answers TemUnit, but they share
        # one unit, set on the ducted unit. So the zones get no select.
        # A unit without a bit column is Celsius only.
        device_filter=lambda device: (
            device.kind.has_climate and device.features[TemperatureUnit].changeable
        ),
        entity_category=EntityCategory.CONFIG,
        options=[f"º{member.name}" for member in TemperatureUnits],
        value_func=lambda device: f"º{temperature_unit(device).name}",
        set_func=lambda device, value: device.features[TemperatureUnit].set(
            TemperatureUnits[value.replace("º", "")]
        ),
        updates_device=True,
    ),
    GreeSelectDescription(
        key=GATTR_FEAT_HUMIDITY,
        feature=HumidityControl,
        translation_key=GATTR_FEAT_HUMIDITY,
        options=[member.name for member in HumidityControlMode],
        options_func=lambda device: [
            mode.name for mode in device.features[HumidityControl].options
        ],
        value_func=lambda device: (
            mode.name
            if (mode := device.features[HumidityControl].value) is not None
            else None
        ),
        set_func=_set_humidity_control_mode,
        additional_available_func=lambda device: in_its_modes(
            device.features[HumidityControl]
        ),
        updates_device=True,
    ),
    GreeSelectDescription(
        key=GATTR_FEAT_AUXILIARY_HEAT,
        feature=AuxiliaryHeat,
        translation_key=GATTR_FEAT_AUXILIARY_HEAT,
        options=[member.name for member in AuxiliaryHeatMode],
        value_func=lambda device: (
            mode.name
            if (mode := device.features[AuxiliaryHeat].value) is not None
            else None
        ),
        set_func=lambda device, value: device.features[AuxiliaryHeat].set(
            AuxiliaryHeatMode[value]
        ),
        additional_available_func=lambda device: in_its_modes(
            device.features[AuxiliaryHeat]
        ),
        updates_device=True,
    ),
]


def restores_state(description: GreeSelectDescription, restore_states: bool) -> bool:
    """Return whether a select sends its last state to the device at start.

    Humidity Control and Auxiliary Heat are functions of the unit, so they
    follow the Restore Entities option like the switches. The temperature unit
    is a setting of the unit itself and is never restored.
    """
    return restore_states and description.key != GATTR_TEMP_UNITS


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GreeConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up switches from a config entry."""

    _LOGGER.debug("Setting up Select Entities")

    entities: list[GreeSelect] = []

    for coordinator in entry.runtime_data.values():
        descriptions = supported_descriptions(
            SELECT_TYPES,
            coordinator.device,
            coordinator.device_config,
        )

        _LOGGER.debug(
            "Adding Select Entities for device '%s': %s",
            coordinator.device.mac_address,
            [d.key for d in descriptions],
        )

        entities.extend(
            GreeSelect(
                description,
                coordinator,
                restores_state(description, coordinator.restore_states),
                coordinator.check_availability,
            )
            for description in descriptions
        )

    async_add_entities(entities)


class GreeSelect(GreeEntity, SelectEntity, RestoreEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """A Gree select entity."""

    entity_description: GreeSelectDescription

    def __init__(
        self,
        description: GreeSelectDescription,
        coordinator: GreeCoordinator,
        restore_state: bool = True,
        check_availability: bool = True,
    ) -> None:
        """Initialize select."""
        super().__init__(description, coordinator, restore_state, check_availability)

        self.entity_description = description  # pyright: ignore[reportIncompatibleVariableOverride]

        self._attr_current_option = self.entity_description.value_func(self.device)
        _LOGGER.debug(
            "Initialized select: %s (check_availability=%s) Options: %s",
            self.unique_id,
            self.check_availability,
            self.options,
        )

    @property
    @override
    def options(self) -> list[str]:
        """Return the options, worked out from the device at each read.

        A property and not _attr_options, because the options of Humidity
        Control follow the operation mode. This keeps them in step with
        current_option, also when the climate entity changes the mode.
        """
        if self.entity_description.options_func:
            return self.entity_description.options_func(self.device)

        return self.entity_description.options or ["None"]

    @property
    @override
    def current_option(self) -> str | None:
        """Return the selected entity option to represent the entity state."""
        return self.entity_description.value_func(self.device)

    @override
    async def async_select_option(self, option: str) -> None:
        """Change the selected option."""
        _LOGGER.debug(
            "async_select_option(%s, %s, %s -> %s)",
            self.device.unique_id,
            self.entity_description.key,
            self.current_option,
            option,
        )

        try:
            self.entity_description.set_func(self.device, option)

            if self.entity_description.updates_device:
                await self.coordinator.push_device_status()

            # notify coordinator listeners of state change so that dependent entities are updated immediately
            self.coordinator.async_update_listeners()

            await self.coordinator.async_request_refresh()
        except HomeAssistantError:
            # Already says what went wrong, such as a mode that is not allowed.
            raise
        except Exception as err:
            _LOGGER.debug(
                "Error in async_select_option(%s, %s, %s -> %s)",
                self.device.unique_id,
                self.entity_description.key,
                self.current_option,
                option,
            )
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="generic"
            ) from err

        self.async_write_ha_state()

    @override
    async def async_added_to_hass(self) -> None:
        """Handle entity which will be added."""
        await super().async_added_to_hass()

        # Restore last HA state to device if applicable
        if self.restore_state:
            last_state = await self.async_get_last_state()
            if last_state is not None:
                _LOGGER.debug(
                    "Restoring state for %s: %s", self.unique_id, last_state.state
                )
                if last_state.state not in ("unknown", "unavailable"):
                    try:
                        self.entity_description.set_func(self.device, last_state.state)

                        if self.entity_description.updates_device:
                            await self.coordinator.push_device_status()

                        self._attr_current_option = last_state.state
                    except Exception as err:  # noqa: BLE001
                        _LOGGER.error(
                            "Failed to restore state for %s: %s",
                            self.entity_id,
                            repr(err),
                        )
