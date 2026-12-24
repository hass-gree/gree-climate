"""Gree climate integration init."""

# Standard library imports
import asyncio
from collections.abc import Mapping
import copy
from dataclasses import dataclass
import json
import logging
from typing import Any

from aiomqtt.exceptions import MqttConnectError

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    CONF_HOST,
    CONF_NAME,
    CONF_PORT,
    CONF_SCAN_INTERVAL,
    CONF_TIMEOUT,
    Platform,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
)
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from homeassistant.helpers.typing import ConfigType

from .aiogree.api import DeviceType
from .aiogree.cipher import EncryptionVersion
from .aiogree.device import GreeDevice
from .aiogree.errors import GreeConnectionError
from .aiogree.features.sensors import RoomTemperature
from .aiogree.features.temperature import TargetTemperature
from .aiogree.transport_mqtt import GreeMqttTransport
from .aiogree.transport_udp import GreeUdpTransport
from .config_schema import (
    CONFIG_SCHEMA as CONFIG_SCHEMA,
    options_without_temperature_step,
)

# Local imports
from .const import (
    CONF_CLOUD,
    CONF_DEVICE_CONNECTION,
    CONF_DEVICE_CONNECTION_CLOUD,
    CONF_DEVICE_CONNECTION_LOCAL,
    CONF_DEVICE_OPTIONS,
    CONF_DEVICES,
    CONF_DISABLE_AVAILABLE_CHECK,
    CONF_ENCRYPTION_KEY,
    CONF_ENCRYPTION_VERSION,
    CONF_HALF_DEGREES,
    CONF_MAC_CONTROLLER_CLOUD,
    CONF_MAC_CONTROLLER_LOCAL,
    CONF_MAX_ONLINE_ATTEMPTS,
    CONF_PREFER_CLOUD,
    CONF_RESTORE_STATES,
    CONF_ROOM_TEMPERATURE_COLUMN,
    CONF_SETPOINT_MEMORY,
    CONF_UID,
    CONFENTRY_ID_LOCAL_ONLY,
    CURRENT_CONF_MINOR_VERSION,
    CURRENT_CONF_VERSION,
    DEFAULT_CONNECTION_MAX_ATTEMPTS,
    DEFAULT_CONNECTION_TIMEOUT,
    DEFAULT_DEVICE_PORT,
    DEFAULT_DEVICE_UID,
    DEFAULT_DISABLE_AVAILABLE_CHECK,
    DEFAULT_ENCRYPTION_VERSION,
    DEFAULT_PREFER_CLOUD,
    DEFAULT_RESTORE_STATES,
    DEFAULT_ROOM_TEMPERATURE_COLUMN,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_SETPOINT_MEMORY,
    DOMAIN,
    ENCRYPTION_VERSION_AUTO,
    ROOM_TEMPERATURE_COLUMNS,
    TO_REDACT,
)
from .coordinator import GreeConfigEntry, GreeCoordinator
from .helpers import (
    async_disconnect_transports,
    async_refresh_cloud_token,
    create_mqtt_transport,
    get_vrf_controller_mac,
    is_mqtt_auth_refusal,
    reconcile_vrf_controllers,
    try_find_new_ip,
)
from .migration import (
    async_migrate_legacy_registry,
    async_prepare_legacy_migration,
    async_remove_unprovided_entities,
    async_unload_legacy_entries,
)
from .platform_helpers import device_capabilities
from .services import async_setup_services
from .setpoint_memory import SetpointMemory, offers_setpoint_memory

ISSUE_DEVICE_CONNECTION_FAILED = "device_connection_failed"
ISSUE_YAML_IMPORT_FAILED = "yaml_import_failed"
PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.CLIMATE,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
]

_LOGGER = logging.getLogger(__name__)

# A unit that did not answer during the setup is tried again in the background
# after this many seconds, then with a wait that doubles up to the maximum.
# When it answers, the entry reloads, so the unit gets its coordinator and its
# entities (issue 670).
UNREACHABLE_RETRY_MIN = 30.0
UNREACHABLE_RETRY_MAX = 300.0
# hass.data key: the wait of the next background try, per entry id. It is
# kept across the reload, so a unit that answers and then fails again in the
# reload does not reload the entry every 30 s. It is removed when every unit
# is set up.
DATA_RETRY_DELAYS = f"{DOMAIN}_retry_delays"


@dataclass(frozen=True)
class _PendingDevice:
    """A unit of the entry that is made but not bound yet."""

    mac: str
    name: str
    dev_config: dict[str, Any]
    device: GreeDevice
    preferred_local_version: EncryptionVersion | None
    mac_controller_local: str | None
    mac_controller_cloud: str | None
    local_transport: GreeUdpTransport | None
    scan_interval: int
    check_availability: bool


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the Gree component."""

    async_setup_services(hass)

    # Bring over a 4.x setup, then set up the YAML entries
    items = await async_prepare_legacy_migration(
        hass, config, list(config.get(DOMAIN, []))
    )
    for gree_config in items:
        hass.async_create_task(
            hass.config_entries.flow.async_init(
                DOMAIN,
                context={"source": "import"},
                data=gree_config,
            )
        )

    return True


async def async_setup_entry(hass: HomeAssistant, entry: GreeConfigEntry) -> bool:  # noqa: C901
    """Set up Gree from a config entry."""

    # The title of a cloud entry holds the email, so log the unique id: the
    # user id of the account, or local_only.
    _LOGGER.info("Setup entry '%s': %s", entry.entry_id, entry.unique_id)
    _LOGGER.debug(
        "Setup entry '%s': data=%s",
        entry.entry_id,
        json.dumps(async_redact_data(entry.data, TO_REDACT)),
    )

    conf = entry.data
    if conf is None or not conf[CONF_DEVICES]:
        _LOGGER.info("No devices configured in entry %s", entry.unique_id)
        return True

    cloud_conf = conf.get(CONF_CLOUD) or {}
    # The stored token is refreshed at most once per setup
    token_refreshed = False
    device_configs: dict[str, Any] = conf[CONF_DEVICES]
    pending: list[_PendingDevice] = []
    mqtt_transport: GreeMqttTransport | None = None
    local_transports: dict[str, GreeUdpTransport] = {}

    cleanup_device_connection_issues(hass, entry.entry_id, set(device_configs.keys()))

    # Stop the 4.x entries of these devices, so only one client talks to a unit
    await async_unload_legacy_entries(hass, entry)

    for mac, dev_config in device_configs.items():
        connection = dev_config.get(CONF_DEVICE_CONNECTION)
        options = dev_config.get(CONF_DEVICE_OPTIONS)
        if not connection or not options:
            _LOGGER.error("Bad data for device %s", mac)
            continue

        name = options.get(CONF_NAME)
        _LOGGER.debug("Creating device %s: %s", mac, name)

        connection_local = connection.get(CONF_DEVICE_CONNECTION_LOCAL, {})
        connection_cloud = connection.get(CONF_DEVICE_CONNECTION_CLOUD, {})

        mac_controller_local = connection_local.get(CONF_MAC_CONTROLLER_LOCAL)
        mac_controller_cloud = connection_cloud.get(CONF_MAC_CONTROLLER_CLOUD)

        if not mac_controller_local and not mac_controller_cloud:
            _LOGGER.error("Bad data for device %s. No controller MAC", mac)
            continue

        host = connection_local.get(CONF_HOST)
        port = connection_local.get(CONF_PORT, DEFAULT_DEVICE_PORT)
        uid = connection.get(CONF_UID, cloud_conf.get(CONF_UID, DEFAULT_DEVICE_UID))
        disable_available_check = connection.get(
            CONF_DISABLE_AVAILABLE_CHECK, DEFAULT_DISABLE_AVAILABLE_CHECK
        )
        max_online_attempts = connection_local.get(
            CONF_MAX_ONLINE_ATTEMPTS, DEFAULT_CONNECTION_MAX_ATTEMPTS
        )
        timeout = connection_local.get(CONF_TIMEOUT, DEFAULT_CONNECTION_TIMEOUT)
        scan_interval = connection.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        prefer_cloud = connection_cloud.get(CONF_PREFER_CLOUD, DEFAULT_PREFER_CLOUD)
        preferred_encryption_key = connection.get(CONF_ENCRYPTION_KEY)
        encryption_version_value = connection_local.get(
            CONF_ENCRYPTION_VERSION, DEFAULT_ENCRYPTION_VERSION
        )
        preferred_local_version = (
            None
            if encryption_version_value == ENCRYPTION_VERSION_AUTO
            else EncryptionVersion(int(encryption_version_value))
        )
        if host and port and mac_controller_local:
            if mac_controller_local not in local_transports:
                local_transports[mac_controller_local] = GreeUdpTransport(
                    ip_addr=host,
                    port=port,
                    max_retries=max_online_attempts,
                    timeout=timeout,
                )

        if mac_controller_cloud and cloud_conf and not mqtt_transport:
            _LOGGER.debug(
                "Creating MQTT transport for user %s", cloud_conf.get(CONF_UID)
            )

            mqtt_transport = create_mqtt_transport(cloud_conf)
            if mqtt_transport is None:
                raise ConfigEntryAuthFailed(
                    translation_domain=DOMAIN, translation_key="no_account_info"
                )

        device = GreeDevice(
            name=name,
            mac_addr=mac,
            preferred_encryption_key=preferred_encryption_key,
            user_id=uid,
            # Poll and write only what the configured features need
            capabilities=device_capabilities(dev_config),
        )
        half_degrees = options.get(CONF_HALF_DEGREES)
        device.features[TargetTemperature].set_half_degrees(
            None if half_degrees is None else bool(half_degrees)
        )
        device.features[RoomTemperature].force_column(
            ROOM_TEMPERATURE_COLUMNS[
                options.get(
                    CONF_ROOM_TEMPERATURE_COLUMN, DEFAULT_ROOM_TEMPERATURE_COLUMN
                )
            ]
        )

        local_transport = (
            None if prefer_cloud else local_transports.get(mac_controller_local)
        )

        pending.append(
            _PendingDevice(
                mac=mac,
                name=name,
                dev_config=dev_config,
                device=device,
                preferred_local_version=preferred_local_version,
                mac_controller_local=mac_controller_local,
                mac_controller_cloud=mac_controller_cloud,
                local_transport=local_transport,
                scan_interval=scan_interval,
                check_availability=not disable_available_check,
            )
        )

    # Units that did not answer, tried again after the setup (issue 670)
    unreachable: list[_PendingDevice] = []

    async def bind_unit(unit: _PendingDevice) -> GreeCoordinator | None:
        """Bind one unit and make its coordinator. None when it is not reachable."""
        nonlocal cloud_conf, mqtt_transport, token_refreshed
        device = unit.device

        try:
            try:
                await device.bind_with_transport(
                    preferred_local_version=unit.preferred_local_version,
                    local_controller_mac=unit.mac_controller_local,
                    local_transport=unit.local_transport,
                    mqtt_controller_mac=unit.mac_controller_cloud,
                    mqtt_transport=mqtt_transport,
                )
            except MqttConnectError as err:
                if token_refreshed or not is_mqtt_auth_refusal(err):
                    raise

                # The stored token is no longer valid, log in again once
                token_refreshed = True
                cloud_conf = await _async_refresh_entry_token(hass, entry, cloud_conf)
                await async_disconnect_transports([mqtt_transport])
                mqtt_transport = create_mqtt_transport(cloud_conf)

                # The local transport failed already, so only MQTT is retried
                await device.bind_with_transport(
                    preferred_local_version=unit.preferred_local_version,
                    local_controller_mac=unit.mac_controller_local,
                    local_transport=None,
                    mqtt_controller_mac=unit.mac_controller_cloud,
                    mqtt_transport=mqtt_transport,
                )
            # A unit that takes the bind but sends no status goes to the
            # last except below, as a unit that does not answer.
            coordinator = await _async_new_coordinator(hass, entry, unit)
        except ConfigEntryAuthFailed:
            raise
        except MqttConnectError as err:
            # The broker's reason, so a user log shows why the login failed
            _LOGGER.warning(
                "Gree Cloud refused the MQTT connection for entry '%s': %s",
                entry.title,
                err,
            )
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="bad_credentials"
            ) from err
        except GreeConnectionError as err:
            # Also when the unit was found at a new address: it is not bound
            # yet, so it is tried again below, at that address.
            if not await try_find_new_ip(hass, device, entry):
                _LOGGER.exception("Error setting up device %s", unit.mac)
                create_device_connection_issue(
                    hass, entry.entry_id, unit.mac, unit.name
                )
                # The MQTT link dropped during setup. Try the setup again, as
                # for any other cloud error. The transport is closed first, so
                # it does not reconnect next to the one of the next try. As in
                # an unload, the devices set up so far unbind before that.
                if isinstance(device.transport, GreeMqttTransport):
                    for coordinator in bound.values():
                        await coordinator.async_shutdown()
                    await async_disconnect_transports([mqtt_transport])
                    raise ConfigEntryNotReady from err
            unreachable.append(unit)
            return None
        except Exception:
            # For example an empty status. The units that work still load,
            # and this one is tried again. When no unit works, the setup is
            # retried as a whole, see below.
            _LOGGER.exception("Error setting up device %s", unit.mac)
            create_device_connection_issue(hass, entry.entry_id, unit.mac, unit.name)
            unreachable.append(unit)
            return None

        delete_device_connection_issue(hass, entry.entry_id, unit.mac)
        _LOGGER.debug("Setup entry '%s': Bound to device %s", entry.entry_id, unit.mac)
        return coordinator

    bound: dict[str, GreeCoordinator] = {}

    async def bind_units(units: list[_PendingDevice]) -> None:
        """Bind units one after another, for units that share a transport."""
        for unit in units:
            coordinator = await bind_unit(unit)
            if coordinator is not None:
                bound[unit.mac] = coordinator

    if mqtt_transport is None:
        # Units on their own controller bind at the same time, so a slow or
        # offline unit does not hold up the binds of the others (issue 635).
        # The setup still ends when the slowest unit is done. The sub-units
        # of one controller share a transport and one bind, so they still bind
        # one after another. With MQTT every unit shares one connection and
        # the token refresh, so those entries keep binding one at a time.
        groups: dict[str | None, list[_PendingDevice]] = {}
        for unit in pending:
            groups.setdefault(unit.mac_controller_local, []).append(unit)
        results = await asyncio.gather(
            *(bind_units(units) for units in groups.values()),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result
    else:
        await bind_units(pending)

    # Keep the order of the entry, whichever unit was bound first
    coordinators = {unit.mac: bound[unit.mac] for unit in pending if unit.mac in bound}

    # Clear MQTT Transport if not used
    if mqtt_transport and not any(
        (c.device.is_bound and isinstance(c.device.transport, GreeMqttTransport))
        for c in coordinators.values()
    ):
        await mqtt_transport.disconnect()

    retry_delays: dict[str, float] = hass.data.setdefault(DATA_RETRY_DELAYS, {})
    if not unreachable:
        retry_delays.pop(entry.entry_id, None)

    if unreachable and not coordinators:
        # Nothing to set up yet. Home Assistant tries the setup again later,
        # with its own backoff, so the units bind once they answer.
        raise ConfigEntryNotReady(
            "No unit of this entry answered: "
            + ", ".join(unit.name or unit.mac for unit in unreachable)
        )

    if unreachable:
        # The units that answered work now. The others are tried again in the
        # background, and the entry reloads when one of them answers.
        entry.async_create_background_task(
            hass,
            _async_retry_unreachable(hass, entry, unreachable, mqtt_transport),
            f"{DOMAIN} retry unreachable units {entry.entry_id}",
        )

    entry.runtime_data = {}
    entry.runtime_data = coordinators

    _setup_setpoint_memory(coordinators)

    # Move the 4.x registry rows before the entities are created
    moved = await async_migrate_legacy_registry(hass, entry)

    # Create the VRF controller devices before their sub-units
    reconcile_vrf_controllers(hass, entry, device_configs, link_sub_units=False)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    async_remove_unprovided_entities(hass, entry, moved)

    # The sub-unit devices exist now, link them to their controller
    reconcile_vrf_controllers(hass, entry, device_configs)
    return True


async def _async_new_coordinator(
    hass: HomeAssistant, entry: GreeConfigEntry, unit: _PendingDevice
) -> GreeCoordinator:
    """Make the coordinator of a bound unit and read its first status.

    When the first status fails, the coordinator is shut down, so the device
    leaves the transport, and ConfigEntryNotReady is raised.
    """
    options = unit.dev_config[CONF_DEVICE_OPTIONS]
    coordinator = GreeCoordinator(
        hass=hass,
        config_entry=entry,
        scan_interval=unit.scan_interval,
        check_availability=unit.check_availability,
        restore_states=options.get(CONF_RESTORE_STATES, DEFAULT_RESTORE_STATES),
        device_config=unit.dev_config,
        device=unit.device,
    )
    try:
        await coordinator.async_config_entry_first_refresh()
    except ConfigEntryNotReady:
        await coordinator.async_shutdown()
        raise
    return coordinator


async def _async_retry_unreachable(
    hass: HomeAssistant,
    entry: GreeConfigEntry,
    units: list[_PendingDevice],
    mqtt_transport: GreeMqttTransport | None,
) -> None:
    """Try the units that did not answer at setup, and reload when one answers.

    The entry reload binds every unit again and makes their coordinators. The
    task belongs to the entry, so an unload stops it. The wait doubles after
    each try, and the reload keeps it, see DATA_RETRY_DELAYS.
    """
    retry_delays: dict[str, float] = hass.data.setdefault(DATA_RETRY_DELAYS, {})
    delay = retry_delays.get(entry.entry_id, UNREACHABLE_RETRY_MIN)
    try:
        while True:
            await asyncio.sleep(delay)
            delay = min(delay * 2, UNREACHABLE_RETRY_MAX)
            # A unit that the user removed is not tried again
            remaining = [u for u in units if u.mac in entry.data.get(CONF_DEVICES, {})]
            if not remaining:
                await _async_close_retry_transports(entry, units, mqtt_transport)
                return
            for unit in remaining:
                if not await _async_try_bind(hass, entry, unit, mqtt_transport, delay):
                    continue

                _LOGGER.info(
                    "Device %s answers again, reloading entry '%s'",
                    unit.mac,
                    entry.entry_id,
                )
                # The reload binds it again with a coordinator, so this bind
                # must not keep the device on the transport.
                try:
                    await unit.device.unbind_device()
                except Exception:
                    _LOGGER.debug("Error unbinding device %s", unit.mac, exc_info=True)
                retry_delays[entry.entry_id] = delay
                await _async_close_retry_transports(entry, units, mqtt_transport)
                hass.config_entries.async_schedule_reload(entry.entry_id)
                return
    except asyncio.CancelledError:
        if entry.state is ConfigEntryState.LOADED:
            # Home Assistant stops. The coordinators still use their
            # transports and close them later, so only the others close.
            await _async_close_retry_transports(entry, units, mqtt_transport)
        else:
            # An unload cancels the task after it closed the transports of
            # the coordinators. A try can open one of them again before the
            # cancel, so every transport of the tries is closed. Closing a
            # closed transport does nothing.
            await async_disconnect_transports(
                (*(unit.local_transport for unit in units), mqtt_transport)
            )
        raise


async def _async_try_bind(
    hass: HomeAssistant,
    entry: GreeConfigEntry,
    unit: _PendingDevice,
    mqtt_transport: GreeMqttTransport | None,
    next_delay: float,
) -> bool:
    """Bind a unit that did not answer. True when it answers.

    A unit that discovery finds at a new address is tried again at once, at
    that address.
    """
    for _ in range(2):
        try:
            await unit.device.bind_with_transport(
                preferred_local_version=unit.preferred_local_version,
                local_controller_mac=unit.mac_controller_local,
                local_transport=unit.local_transport,
                mqtt_controller_mac=unit.mac_controller_cloud,
                mqtt_transport=mqtt_transport,
            )
        except GreeConnectionError as err:
            _LOGGER.debug("Device %s still does not answer: %s", unit.mac, err)
            try:
                if await try_find_new_ip(hass, unit.device, entry):
                    continue
            except Exception:
                _LOGGER.debug("Error finding device %s", unit.mac, exc_info=True)
        except Exception:
            _LOGGER.debug("Device %s still does not answer", unit.mac, exc_info=True)
        else:
            return True
        break

    _LOGGER.debug("Next try for device %s in %.0f s", unit.mac, next_delay)
    return False


async def _async_close_retry_transports(
    entry: GreeConfigEntry,
    units: list[_PendingDevice],
    mqtt_transport: GreeMqttTransport | None,
) -> None:
    """Close the transports of the background tries that no coordinator uses.

    A background try can open the MQTT client, or the socket of a unit
    without a coordinator. Before the reload, they are closed here. The
    reload closes the transports of the coordinators.
    """
    coordinators: dict[str, GreeCoordinator] = (
        getattr(entry, "runtime_data", None) or {}
    )
    in_use = [c.device.transport for c in coordinators.values()]
    await async_disconnect_transports(
        transport
        for transport in (*(unit.local_transport for unit in units), mqtt_transport)
        if transport is not None and not any(transport is t for t in in_use)
    )


async def async_migrate_entry(hass: HomeAssistant, entry: GreeConfigEntry) -> bool:
    """Bring an entry of an older minor version up to date.

    Minor version 2 replaced the device option target_temp_step with
    half_degrees. An entry of another major version is refused, as Home
    Assistant did before this function existed.
    """
    if entry.version != CURRENT_CONF_VERSION:
        _LOGGER.error(
            "Entry '%s' has version %s, this release only reads version %s",
            entry.title,
            entry.version,
            CURRENT_CONF_VERSION,
        )
        return False

    if entry.minor_version < 2:
        data = copy.deepcopy(dict(entry.data))
        for dev_config in data.get(CONF_DEVICES, {}).values():
            options = dev_config.get(CONF_DEVICE_OPTIONS)
            if options is not None:
                dev_config[CONF_DEVICE_OPTIONS] = options_without_temperature_step(
                    options
                )
        hass.config_entries.async_update_entry(
            entry, data=data, minor_version=CURRENT_CONF_MINOR_VERSION
        )
        _LOGGER.info(
            "Entry '%s': the temperature step option is now Use half-degrees °C",
            entry.title,
        )

    return True


async def _async_refresh_entry_token(
    hass: HomeAssistant, entry: GreeConfigEntry, cloud_conf: Mapping[str, Any]
) -> dict[str, Any]:
    """Log in with the stored account and store the new token in the entry.

    The token is stored right after the login, because the login made the
    old token invalid. Raises ConfigEntryAuthFailed when the login fails.
    """
    try:
        new_cloud_conf = await async_refresh_cloud_token(cloud_conf, entry.title)
    except Exception as err:
        _LOGGER.warning(
            "Gree Cloud login with the stored account failed for entry '%s': %s",
            entry.title,
            err,
        )
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN, translation_key="bad_credentials"
        ) from err

    # This integration has no update listener, so this does not reload
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_CLOUD: new_cloud_conf}
    )
    return new_cloud_conf


def _setup_setpoint_memory(coordinators: dict[str, GreeCoordinator]) -> None:
    """Give the units with the setpoint_memory option a memory.

    The ducted unit of a zone controller shares it with its zones, as the wall
    panel does: they learn into it, and its mode change sets them. See
    setpoint_memory.py.
    """
    for coordinator in coordinators.values():
        device = coordinator.device
        if not offers_setpoint_memory(device) or not coordinator.device_config.get(
            CONF_DEVICE_OPTIONS, {}
        ).get(CONF_SETPOINT_MEMORY, DEFAULT_SETPOINT_MEMORY):
            continue

        coordinator.setpoint_memory = SetpointMemory()
        coordinator.zone_coordinators = [
            zone
            for zone in coordinators.values()
            if zone.device.device_type is DeviceType.ZONE
            and zone.device.mac_address_controller == device.mac_address_controller
        ]
        for zone in coordinator.zone_coordinators:
            zone.setpoint_memory = coordinator.setpoint_memory


async def async_unload_entry(hass: HomeAssistant, entry: GreeConfigEntry) -> bool:
    """Unload a config entry and close its connections.

    Every reload sets up new transports, so the old ones must close here.
    The coordinators unbind their devices first. Home Assistant calls their
    shutdown again after this, which then does nothing.
    """
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False

    # An entry without devices sets no runtime data
    coordinators: dict[str, GreeCoordinator] = getattr(entry, "runtime_data", {})
    transports = [c.device.transport for c in coordinators.values()]

    for coordinator in coordinators.values():
        try:
            await coordinator.async_shutdown()
        except Exception:
            _LOGGER.exception(
                "Error unbinding device %s", coordinator.device.mac_address
            )

    await async_disconnect_transports(transports)
    return True


async def async_remove_config_entry_device(
    hass: HomeAssistant, config_entry: GreeConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Remove a device from a config entry."""

    # A controller has no config of its own, it goes with its last sub-unit
    if get_vrf_controller_mac(device_entry) is not None:
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="remove_vrf_controller"
        )

    # Find MAC address for this device (from identifiers)
    mac: str | None = next(
        (
            identifier
            for domain, identifier in device_entry.identifiers
            if domain == DOMAIN
        ),
        None,
    )

    if mac is None:
        return False

    # A unit that did not answer at setup has no coordinator, and an entry
    # that waits for a setup retry has no runtime data. Such a unit can still
    # be removed.
    coordinators: dict[str, GreeCoordinator] = (
        getattr(config_entry, "runtime_data", None) or {}
    )
    coordinator = coordinators.pop(mac, None)
    if coordinator is not None:
        await coordinator.async_shutdown()
    delete_device_connection_issue(hass, config_entry.entry_id, mac)

    data: dict[str, Any] = dict(config_entry.data)
    device_configs: dict[str, Any] = data.get(CONF_DEVICES, {})
    new_device_configs = {k: v for k, v in device_configs.items() if k != mac}

    if len(new_device_configs) == len(device_configs):
        # Nothing to remove
        return False

    data[CONF_DEVICES] = new_device_configs

    device_registry = dr.async_get(hass)
    device_registry.async_remove_device(device_entry.id)

    if new_device_configs:
        # There are still other devices, update the entry
        updated = hass.config_entries.async_update_entry(config_entry, data=data)
        # Remove the controller at once when this was its last sub-unit
        reconcile_vrf_controllers(hass, config_entry, new_device_configs)
        return updated

    # No other devices, remove the entry if local
    if config_entry.unique_id == CONFENTRY_ID_LOCAL_ONLY:
        await hass.config_entries.async_remove(config_entry.entry_id)

    return True


def _device_issue_id(config_entry_id: str, device_id: str) -> str:
    return f"{ISSUE_DEVICE_CONNECTION_FAILED}_{config_entry_id}_{device_id}"


def create_device_connection_issue(
    hass: HomeAssistant,
    config_entry_id: str,
    device_id: str,
    device_name: str,
) -> None:
    """Create device connection issue."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        _device_issue_id(config_entry_id, device_id),
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_DEVICE_CONNECTION_FAILED,
        translation_placeholders={
            "device": device_name,
        },
    )


def delete_device_connection_issue(
    hass: HomeAssistant,
    config_entry_id: str,
    device_id: str,
) -> None:
    """Delete device connection issue."""
    ir.async_delete_issue(
        hass,
        DOMAIN,
        _device_issue_id(config_entry_id, device_id),
    )


def _yaml_import_issue_id(item_id: str) -> str:
    return f"{ISSUE_YAML_IMPORT_FAILED}_{item_id}"


def create_yaml_import_issue(
    hass: HomeAssistant,
    item_id: str,
    reason: str,
) -> None:
    """Create a YAML import issue."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        _yaml_import_issue_id(item_id),
        is_fixable=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key=ISSUE_YAML_IMPORT_FAILED,
        translation_placeholders={
            "item": item_id,
            "reason": reason,
        },
    )


def delete_yaml_import_issue(
    hass: HomeAssistant,
    item_id: str,
) -> None:
    """Delete a YAML import issue."""
    ir.async_delete_issue(
        hass,
        DOMAIN,
        _yaml_import_issue_id(item_id),
    )


def cleanup_device_connection_issues(
    hass: HomeAssistant,
    config_entry_id: str,
    configured_device_ids: set[str],
) -> None:
    """Cleanup all device connection issues for a given ConfigEntry which are not in its configuration."""
    registry = ir.async_get(hass)
    prefix = f"{ISSUE_DEVICE_CONNECTION_FAILED}_{config_entry_id}_"

    # Loop over a copy, the delete below changes the dict
    for domain, issue_id in list(registry.issues):
        if domain != DOMAIN or not issue_id.startswith(prefix):
            continue

        device_id = issue_id.removeprefix(prefix)

        if device_id not in configured_device_ids:
            ir.async_delete_issue(hass, DOMAIN, issue_id)
