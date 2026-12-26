"""Support for Gree number entities (e.g., target humidity control)."""

from collections.abc import Callable
import logging
from typing import override

from homeassistant.components.number import (
    NumberDeviceClass,
    NumberEntity,
    NumberEntityDescription,
    NumberMode,
)
from homeassistant.const import PERCENTAGE, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .aiogree.api import HumidityControlMode, OperationMode, TemperatureUnits
from .aiogree.const import MAX_TEMP_C, MAX_TEMP_F, MIN_TEMP_C, MIN_TEMP_F
from .aiogree.device import GreeDevice
from .aiogree.features.comfort import ZoneEnergySaving
from .aiogree.features.humidity import HumidityControl
from .aiogree.features.mode import Mode, in_its_modes
from .aiogree.features.temperature import TargetTemperature
from .const import (
    GATTR_ENERGY_SAVING_COOL_LIMIT,
    GATTR_ENERGY_SAVING_HEAT_LIMIT,
    GATTR_FEAT_ENERGY_SAVING,
    GATTR_FEAT_HUMIDITY,
    GATTR_FEAT_HUMIDITY_TARGET,
    GATTR_ZONE_TARGET_TEMPERATURE,
    UNITS_GREE_TO_HA,
)
from .coordinator import GreeConfigEntry, GreeCoordinator
from .entity import GreeEntity, GreeEntityDescription
from .helpers import temperature_unit
from .platform_helpers import supported_descriptions

_LOGGER = logging.getLogger(__name__)


def _min_temperature(device: GreeDevice) -> int:
    """Return the lowest target temperature, in the unit of the device."""
    return MIN_TEMP_F if temperature_unit(device) is TemperatureUnits.F else MIN_TEMP_C


def _max_temperature(device: GreeDevice) -> int:
    """Return the highest target temperature, in the unit of the device."""
    return MAX_TEMP_F if temperature_unit(device) is TemperatureUnits.F else MAX_TEMP_C


class GreeNumberDescription(
    GreeEntityDescription, NumberEntityDescription, frozen_or_thawed=True
):
    """Description of a Gree number."""

    value_func: Callable[[GreeDevice], float | None]
    set_func: Callable[[GreeDevice, float], None]
    min_func: Callable[[GreeDevice], int] | None = None
    max_func: Callable[[GreeDevice], int] | None = None
    # The unit and the step, when the device decides them, such as Celsius
    # in half degrees or whole Fahrenheit
    unit_func: Callable[[GreeDevice], str] | None = None
    step_func: Callable[[GreeDevice], float] | None = None
    updates_device: bool = True


def _limit_number(key: str, mode: OperationMode) -> GreeNumberDescription:
    """Return the number of a limit of energy saving of a zone controller.

    In whole degrees, like on the wall panel. Other units have energy saving
    without limits.
    """
    return GreeNumberDescription(
        feature_key_override=GATTR_FEAT_ENERGY_SAVING,
        key=key,
        feature=ZoneEnergySaving,
        translation_key=key,
        device_filter=lambda device: device.features[ZoneEnergySaving].has_limit(mode),
        device_class=NumberDeviceClass.TEMPERATURE,
        entity_category=EntityCategory.CONFIG,
        mode=NumberMode.BOX,
        native_step=1,
        min_func=_min_temperature,
        max_func=_max_temperature,
        unit_func=lambda device: UNITS_GREE_TO_HA[temperature_unit(device)],
        value_func=lambda device: device.features[ZoneEnergySaving].limit(mode),
        set_func=lambda device, value: device.features[ZoneEnergySaving].set_limit(
            mode, value
        ),
        updates_device=True,
    )


NUMBER_TYPES: list[GreeNumberDescription] = [
    GreeNumberDescription(
        feature_key_override=GATTR_FEAT_HUMIDITY,
        key=GATTR_FEAT_HUMIDITY_TARGET,
        feature=HumidityControl,
        translation_key=GATTR_FEAT_HUMIDITY_TARGET,
        device_class=NumberDeviceClass.HUMIDITY,
        mode=NumberMode.AUTO,
        native_step=5,
        native_unit_of_measurement=PERCENTAGE,
        value_func=lambda device: device.features[HumidityControl].target,
        set_func=lambda device, value: device.features[HumidityControl].set_target(
            int(value)
        ),
        additional_available_func=lambda device: (
            in_its_modes(device.features[HumidityControl])
            and device.features[HumidityControl].value is HumidityControlMode.target_dry
        ),
        min_func=lambda device: device.features[HumidityControl].target_range[0],
        max_func=lambda device: device.features[HumidityControl].target_range[1],
        updates_device=True,
    ),
    GreeNumberDescription(
        key=GATTR_ZONE_TARGET_TEMPERATURE,
        feature=TargetTemperature,
        translation_key=GATTR_ZONE_TARGET_TEMPERATURE,
        auto_device_support=True,
        device_filter=lambda device: not device.kind.has_climate,
        device_class=NumberDeviceClass.TEMPERATURE,
        mode=NumberMode.BOX,
        min_func=_min_temperature,
        max_func=_max_temperature,
        unit_func=lambda device: UNITS_GREE_TO_HA[temperature_unit(device)],
        step_func=lambda device: device.features[TargetTemperature].step,
        # In Auto the controller sets the target of every zone itself
        additional_available_func=lambda device: (
            device.features.value(Mode) not in (None, OperationMode.auto)
        ),
        value_func=lambda device: device.features[TargetTemperature].value,
        set_func=lambda device, value: device.features[TargetTemperature].set(value),
        updates_device=True,
    ),
    _limit_number(GATTR_ENERGY_SAVING_COOL_LIMIT, OperationMode.cool),
    _limit_number(GATTR_ENERGY_SAVING_HEAT_LIMIT, OperationMode.heat),
]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GreeConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up switches from a config entry."""

    _LOGGER.debug("Setting up Number Entities")

    entities: list[GreeNumber] = []

    for coordinator in entry.runtime_data.values():
        descriptions = supported_descriptions(
            NUMBER_TYPES,
            coordinator.device,
            coordinator.device_config,
        )

        _LOGGER.debug(
            "Adding Number Entities for device '%s': %s",
            coordinator.device.mac_address,
            [d.key for d in descriptions],
        )

        entities.extend(
            GreeNumber(
                description,
                coordinator,
                coordinator.restore_states,
                coordinator.check_availability,
            )
            for description in descriptions
        )

    async_add_entities(entities)


class GreeNumber(GreeEntity, NumberEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """Defines a Gree Number entity."""

    entity_description: GreeNumberDescription

    def __init__(
        self,
        description: GreeNumberDescription,
        coordinator: GreeCoordinator,
        restore_state: bool = True,
        check_availability: bool = True,
    ) -> None:
        """Initialize switch."""
        super().__init__(description, coordinator, restore_state, check_availability)

        self.entity_description = description  # pyright: ignore[reportIncompatibleVariableOverride]
        _LOGGER.debug(
            "Initialized number: %s (check_availability=%s)",
            self.unique_id,
            self.check_availability,
        )

    @property
    @override
    def native_min_value(self) -> float:
        """Return the minimum allowed value."""
        if self.entity_description.min_func is not None:
            return self.entity_description.min_func(self.device)

        return super().native_min_value

    @property
    @override
    def native_max_value(self) -> float:
        """Return the maximum allowed value."""
        if self.entity_description.max_func is not None:
            return self.entity_description.max_func(self.device)

        return super().native_max_value

    @property
    @override
    def native_step(self) -> float | None:
        """Return the step, from the device when it decides it."""
        if self.entity_description.step_func is not None:
            return self.entity_description.step_func(self.device)

        return super().native_step

    @property
    @override
    def native_unit_of_measurement(self) -> str | None:
        """Return the unit, from the device when it decides it."""
        if self.entity_description.unit_func is not None:
            return self.entity_description.unit_func(self.device)

        return super().native_unit_of_measurement

    @property
    @override
    def native_value(self) -> float | None:
        """Return the state of the sensor."""
        return self.entity_description.value_func(self.device)

    @override
    async def async_set_native_value(self, value: float) -> None:
        """Update the current value."""
        if not self.available:
            raise HomeAssistantError("Entity unavailable")

        try:
            self.entity_description.set_func(self.device, value)

            if self.entity_description.updates_device:
                await self.coordinator.push_device_status()

            # notify coordinator listeners of state change so that dependent entities are updated immediately
            self.coordinator.async_update_listeners()

        except Exception as err:
            raise HomeAssistantError("Failed to turn on switch") from err

        self.async_write_ha_state()
