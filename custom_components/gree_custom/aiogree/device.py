"""Contains the API to interface with the Gree device."""

import asyncio
from collections.abc import Mapping
from dataclasses import asdict
import logging
from typing import Any

from aiomqtt import MqttError
from packaging.version import Version

from .api import (
    QUIET_ON,
    QUIET_ON_FALLBACK,
    ZONE_CONTROLLER_AC_UNIT_SUFFIX,
    ZONE_CONTROLLER_NAME_PREFIX,
    DeviceType,
    EncryptionVersion,
    GreeProp,
    InfoProp,
    StatusResult,
    extract_fw_version,
)
from .cloud_api import FirmwareInfoResponse, GreeRegion, gree_get_latest_firmware_info
from .const import DEFAULT_DEVICE_USERID
from .device_api_client import DeviceApiClient
from .device_state import DeviceState
from .errors import GreeBindingError, GreeConnectionError, GreeError, GreeProtocolError
from .features import KINDS, FeatureSet, Kind, features_for
from .features.fan import Quiet
from .features.power import Beeper
from .helpers import redact_str
from .transport import GreeBaseTransport
from .transport_mqtt import GreeMqttTransport
from .transport_udp import GreeUdpTransport

_LOGGER = logging.getLogger(__name__)


class GreeDevice:
    """Representation of a Gree device."""

    def __init__(
        self,
        name: str,
        mac_addr: str,
        preferred_encryption_key: str | None = None,
        user_id: int = DEFAULT_DEVICE_USERID,
        capabilities: list[GreeProp] | None = None,
    ) -> None:
        """Initialize the Gree device."""

        _LOGGER.info(
            "[%s] Initializing the GREE Device API",
            mac_addr,
        )

        self._name: str = name

        self._mac_addr = mac_addr

        self._preferred_encryption_key: str | None = preferred_encryption_key

        self._capabilities: list[GreeProp] = capabilities or list(GreeProp)

        # Whether the Quiet fallback was tried. Kept in memory only, so each
        # start tries again (issue 633). See _quiet_fallback_applies.
        self._quiet_fallback_tried: bool = False

        # The values of the last push that failed, for requeue_failed_values.
        self._failed_values: dict[GreeProp, int] = {}

        # One push at a time. A push copies pending when it starts, so a
        # second push while the first waits would send the same values again,
        # without the Quiet fallback (PR 664).
        self._push_lock = asyncio.Lock()

        self._firmware_version: str | None = None
        self._firmware_code: str | None = None
        self._firmware_protocol_version: str = ""

        self._device_type: DeviceType = DeviceType.AC_UNIT

        self._state = DeviceState(
            device_id=self.unique_id, capabilities=self._capabilities
        )

        self._api = DeviceApiClient(
            mac=self._mac_addr,
            userid=user_id,
        )

        # The features of the kind of unit, all of them, and the ones the unit
        # answered at the last bind. Before the first bind both are the list
        # of a standalone unit, because the type is AC until then. See
        # _set_up_features and _filter_features.
        self._features_kind: DeviceType = self._device_type
        self._kind_features: FeatureSet = self._new_features(self._device_type)
        self._features: FeatureSet = self._kind_features

    async def bind_with_transport(
        self,
        preferred_local_version: EncryptionVersion | None = None,
        local_controller_mac: str | None = None,
        local_transport: GreeUdpTransport | None = None,
        mqtt_controller_mac: str | None = None,
        mqtt_transport: GreeMqttTransport | None = None,
    ) -> None:
        """Bind the device to a new transport. It will try local transport first and then MQTT."""
        await self._api.unbind()

        if not local_transport and not mqtt_transport:
            raise GreeBindingError(
                f"No transport provided for {self._mac_addr} to bind with"
            )

        attempts: list[tuple[GreeBaseTransport, str, EncryptionVersion | None]] = []

        if local_transport:
            if not local_controller_mac:
                _LOGGER.error("No controller MAC provided for local transport")
            else:
                attempts.append(
                    (local_transport, local_controller_mac, preferred_local_version)
                )

        if mqtt_transport:
            if not mqtt_controller_mac:
                _LOGGER.error("No controller MAC provided for MQTT transport")
            else:
                attempts.append(
                    (mqtt_transport, mqtt_controller_mac, EncryptionVersion.V1)
                )

        error: Exception = GreeBindingError(
            f"Could not perform binding with {self._mac_addr} with any transport"
        )

        for transport, mac_controller, version in attempts:
            await self._api.set_transport(transport)
            try:
                await self._api.bind(
                    controller_mac=mac_controller,
                    preferred_version=version,
                    preferred_key=self._preferred_encryption_key,
                )

            except GreeError as err:
                error = err
                await self._api.unbind()
                _LOGGER.warning(
                    "[%s] Failed binding via %s",
                    self.unique_id,
                    transport,
                    exc_info=True,
                )
            except MqttError as err:
                error = err
                await self._api.unbind()
                _LOGGER.warning(
                    "[%s] Failed binding via %s",
                    self.unique_id,
                    transport,
                    exc_info=True,
                )
            else:
                self._api.add_status_listener(self._device_pushed_status)
                await self._set_up_after_bind(transport)
                return

        raise error

    async def _set_up_after_bind(self, transport: GreeBaseTransport) -> None:
        """Read the device info and the first status after a successful bind.

        When a step fails, the device is taken off the transport again before
        the error is raised. The transport holds the device since the bind, so
        without that it never closes its connection (issue 686). The error of
        the step is the one to raise, so an error of the unbind is only logged.
        """
        try:
            await self.fetch_device_info()
            self._detect_device_type()
            self._set_up_features()
            await self._fetch_bind_status()
            self._remove_unsupported_props()
            self._filter_features()
        except Exception:
            try:
                await self._api.unbind()
            except Exception:
                _LOGGER.exception(
                    "[%s] Failed unbinding via %s after a failed setup",
                    self.unique_id,
                    transport,
                )
            raise

    def _new_features(self, kind: DeviceType) -> FeatureSet:
        """Build the features of a kind of unit and attach them to this device."""
        features = FeatureSet(features_for(kind))
        for feature in features:
            feature.attach(self)
        return features

    def _set_up_features(self) -> None:
        """Build the feature list again when the bind found another kind.

        A bind that finds the same kind keeps the list, with everything the
        features learned. A feature of a new list takes over the user options
        that were set before the bind.
        """
        if self._features_kind is self._device_type:
            return

        previous = self._kind_features
        features = self._new_features(self._device_type)
        for feature in features:
            old = previous.get(type(feature))
            if old is not None:
                feature.adopt(old)
        self._features_kind = self._device_type
        self._kind_features = features
        self._features = features

    def _filter_features(self) -> None:
        """Keep the features whose columns the unit answered at bind.

        The configuration does not count, so a feature the user turned off stays.
        The beeper is only written, so it always counts as answered and stays.
        An empty status reply never gets here: the prune before it raises.
        """
        self._features = self._kind_features.keep(lambda feature: feature.answered())
        _LOGGER.debug(
            "[%s] Features the unit answered: %s", self.unique_id, self._features
        )
        _LOGGER.debug(
            "[%s] Features in use, with the columns in use: %s",
            self.unique_id,
            {
                type(feature).__name__: [
                    str(column)
                    for column in feature.columns
                    if self._state.uses(column)
                ]
                for feature in self._features
                if feature.used()
            },
        )

    @property
    def features(self) -> FeatureSet:
        """The features of the device.

        After a bind, only the ones whose columns the unit answered. Before
        the first bind, every feature of a standalone unit.
        """
        return self._features

    @property
    def kind(self) -> Kind:
        """The facts about the kind of unit. Those of a standalone unit until the first bind."""
        return KINDS[self._device_type]

    @property
    def state(self) -> DeviceState:
        """The local state of the device, for its features."""
        return self._state

    def _device_pushed_status(self, status: dict[str, str]) -> None:
        _LOGGER.debug("[%s] Got data pushed from the device", self.unique_id)
        self._process_new_state(status)

    def _process_new_state(self, status: dict[str, str]) -> None:
        """Take a polled or pushed status, and let the features look at it."""
        self._state.process_new_state(status)

        for feature in self._features:
            feature.on_status(status)

    def _detect_device_type(self) -> None:
        """Find out what kind of device this is.

        A unit that is not a sub-unit is a standalone unit. A sub-unit of a
        zone controller answers the info request with the name of the zone
        controller, and its MAC suffix tells the ducted unit from the zones.
        Every other sub-unit is a VRF indoor unit.

        The columns a device uses come from what it answers. The type is only
        used where the columns cannot tell: the mode numbers and turbo of a
        zone controller, the StTem of its ducted unit, which is always 0, and
        the facts in Kind.
        """
        name = self._state.info.get(InfoProp.DEVICE_NAME, "")
        if not self.is_sub_unit:
            self._device_type = DeviceType.AC_UNIT
        elif not name.startswith(ZONE_CONTROLLER_NAME_PREFIX):
            self._device_type = DeviceType.VRF_UNIT
        elif self._mac_addr.endswith(ZONE_CONTROLLER_AC_UNIT_SUFFIX):
            self._device_type = DeviceType.ZONE_CONTROLLER
        else:
            self._device_type = DeviceType.ZONE

        _LOGGER.debug("[%s] Device type: %s", self.unique_id, self._device_type)

    async def unbind_device(self) -> None:
        """Properly disconnect the device from transport."""
        if not self._api.bound:
            return

        try:
            await self._api.unbind()
        except GreeConnectionError:
            raise

        except Exception as err:
            raise GreeBindingError(
                f"Problem unbinding {self._mac_addr} in {self.transport}"
            ) from err

    async def fetch_device_info(self) -> None:
        """Update the device info state fields."""

        _LOGGER.debug(
            "[%s:%s] Trying to get device info",
            self.unique_id,
            self.transport,
        )

        try:
            props = [prop.value for prop in InfoProp]
            try:
                result = await self._api.query_props(props, len(props))
            except GreeProtocolError as err:
                # Some GCM units name more info columns than they send values
                # for (seen: cols=10, dat=9). The values cannot be matched to
                # the names, so ask one column at a time. A column without a
                # value is then reported as missing. A unit that stops
                # answering still raises GreeConnectionError.
                _LOGGER.warning(
                    "[%s:%s] Device info reply could not be read (%s). Asking for each column on its own",
                    self.unique_id,
                    self.transport,
                    err,
                )
                result = await self._api.query_props(
                    props, 1, error_as_missing=True, max_attempts=1
                )

        except GreeConnectionError, GreeProtocolError:
            _LOGGER.exception(
                "[%s:%s] Failed fetching device device info",
                self.unique_id,
                self.transport,
            )
            raise

        except Exception as err:
            _LOGGER.exception(
                "[%s:%s] Failed fetching device device info",
                self.unique_id,
                self.transport,
            )
            raise GreeProtocolError(
                f"Failed fetching device info for {self._mac_addr} via {self.transport}"
            ) from err

        else:
            _LOGGER.debug(
                "[%s:%s] Got device info: %s",
                self.unique_id,
                self.transport,
                result.prop_values,
            )

            self._state.process_new_state(result.prop_values)

            _LOGGER.debug(self._state.info)

            self._firmware_protocol_version = self._state.info.get(
                InfoProp.PROTOCOL_VERSION, ""
            ).lstrip("V")

            self._firmware_version, self._firmware_code = extract_fw_version(
                self._state.info.get(InfoProp.HID, "")
            )

    async def fetch_device_status(self, first_fetch: bool = False) -> None:
        """Get the device status (async)."""
        _LOGGER.debug(
            "[%s:%s] Trying to get status",
            self.unique_id,
            self.transport,
        )

        try:
            result = await self._api.query_props(
                [prop.value for prop in self._state.polled_properties],
                len(self._state.polled_properties),
                error_as_missing=first_fetch,
            )

            _LOGGER.debug(
                "[%s:%s] Got device status: %s",
                self.unique_id,
                self.transport,
                result.prop_values,
            )

            self._process_new_state(result.prop_values)

        except GreeConnectionError, GreeProtocolError:
            _LOGGER.exception(
                "[%s:%s] Failed fetching device device status",
                self.unique_id,
                self.transport,
            )
            raise

        except Exception as err:
            _LOGGER.exception(
                "[%s:%s] Failed fetching device device status",
                self.unique_id,
                self.transport,
            )
            raise GreeError(f"Error getting {self._mac_addr} status") from err

    async def _fetch_bind_status(self) -> None:
        """Read the status that the prune at bind works on.

        Over a transport that can deliver a late copy of an earlier reply, the
        status is read twice. See _fetch_device_status_again.
        """
        await self.fetch_device_status(first_fetch=True)
        if self.transport is not None and self.transport.repeats_replies:
            await self._fetch_device_status_again()

    async def _fetch_device_status_again(self) -> None:
        """Read the status a second time at bind and merge it into the first read.

        The Gree cloud can answer the first read with a late copy of an earlier
        reply, such as the one column reply of the column probe. The prune after
        the bind would then drop every prop that copy left out. This read is
        merged into the first, so a prop is only dropped when both reads miss
        it. See docs/protocol.md, section Cloud.

        A failure here is not an error: the bind goes on with the first read
        only, as it did without this read. So it is logged at debug level.
        """
        try:
            result = await self._api.query_props(
                [prop.value for prop in self._state.polled_properties],
                len(self._state.polled_properties),
                error_as_missing=True,
            )
        except (GreeConnectionError, GreeProtocolError) as err:
            _LOGGER.debug(
                "[%s:%s] Second status read failed, using the first read only: %s",
                self.unique_id,
                self.transport,
                err,
            )
            return

        _LOGGER.debug(
            "[%s:%s] Got device status again: %s",
            self.unique_id,
            self.transport,
            result.prop_values,
        )
        self._process_new_state(result.prop_values)

    async def push_device_status(self) -> None:
        """Send the new local device state to the device and updates local state if successfull.

        A push that starts while another one runs waits for it, and then
        sends only what is still pending.
        """
        async with self._push_lock:
            await self._push_device_status()

    async def _push_device_status(self) -> None:
        """Send the pending values in one command, see push_device_status."""

        _LOGGER.debug(
            "[%s:%s] Trying to set status",
            self.unique_id,
            self.transport,
        )

        # If there is no change in the properties, do nothing
        if not self._state.has_pending_updates:
            _LOGGER.info(
                "[%s] No changes in properties, skipping update to device",
                self.unique_id,
            )
            self._state.clear_pending()
            return

        # A remote command turns the beeper on again, so the setting rides
        # along with every command. See Beeper.
        beeper = self._features.get(Beeper)
        if beeper is not None:
            beeper.add_to_command()

        sent = dict(self._state.pending)
        try:
            try:
                applied = await self._send_values(sent)
            except Exception:
                # Kept in pending, the values would show as set, and they would
                # ride along in every later command and make it fail too
                # (issue 633). A value set while the command was on its way
                # stays.
                self._state.drop_pending(sent)
                self._failed_values = sent
                raise

            _LOGGER.debug("[%s:%s] Device status set", self.unique_id, self.transport)
            self._hold_sent_values(applied)
            self._state.drop_pending(sent)
            self._failed_values = {}

            await self.fetch_device_status()
            if applied is not sent:
                self._learn_quiet_value(applied)
            self._log_unconfirmed_values(applied)

        except GreeConnectionError, GreeProtocolError:
            _LOGGER.exception(
                "[%s:%s] Failed pushing device device status",
                self.unique_id,
                self.transport,
            )
            raise

        except Exception as err:
            _LOGGER.exception(
                "[%s:%s] Failed pushing device device status",
                self.unique_id,
                self.transport,
            )
            raise GreeError(f"Error setting device {self._mac_addr} status") from err

    def _hold_sent_values(self, applied: Mapping[GreeProp, int]) -> None:
        """Keep showing sent values that the read after the command may not show.

        Only when the connection says a read can be stale: a VRF gateway answers
        it from its cache. Every sent value is then held until the unit reports
        it. On any other unit a value the unit corrects, for example an
        unsupported swing mode, shows at once.
        """
        if self._api.reads_may_be_stale:
            self._state.hold(applied)

    async def _send_values(self, sent: dict[GreeProp, int]) -> dict[GreeProp, int]:
        """Send the values in one command.

        Returns the values of the command the unit answered. That is `sent`
        itself, or a copy with the fallback value of Quiet, see
        _quiet_fallback_applies.
        """
        try:
            await self._api.set_props({k.value: v for k, v in sent.items()})
        except GreeConnectionError:
            quiet = self._features.get(Quiet)
            if quiet is None or not self._quiet_fallback_applies(quiet, sent):
                raise
        else:
            return sent

        self._quiet_fallback_tried = True
        retry = {**sent, quiet.column: QUIET_ON_FALLBACK}
        _LOGGER.info(
            "[%s:%s] No answer to a command with Quiet %d. Sending it again with Quiet %d",
            self.unique_id,
            self.transport,
            QUIET_ON,
            QUIET_ON_FALLBACK,
        )
        await self._api.set_props({k.value: v for k, v in retry.items()})
        return retry

    def _quiet_fallback_applies(
        self, quiet: Quiet, sent: Mapping[GreeProp, int]
    ) -> bool:
        """Return True when a command without an answer is worth a Quiet 1 try.

        Some units never answer a command with Quiet 2, but answer and take
        Quiet 1 (issue 633). The try costs a second full set of retries, so it
        runs at most once per start: the unit must still answer a status read,
        or it is offline and not refusing Quiet. A unit whose reads may be
        stale (a sub-unit, read from the gateway cache) is left out, because
        the read cannot confirm Quiet 1. So is a unit in Energy Saving or
        Smart Heat: it ignores Quiet, so the read cannot confirm Quiet 1 and
        the one try would be wasted.
        """
        return (
            sent.get(quiet.column) == QUIET_ON
            and not self._quiet_fallback_tried
            and not self._api.reads_may_be_stale
            and not self._features.fan_and_target_ignored
            and self.available
        )

    def _learn_quiet_value(self, applied: Mapping[GreeProp, int]) -> None:
        """Keep the Quiet fallback value when the read after it shows Quiet on."""
        quiet = self._features.get(Quiet)
        if quiet is None or quiet.column not in applied:
            return

        if self._state.raw.get(quiet.column, 0):
            quiet.use_fallback()
            _LOGGER.warning(
                "[%s] The unit does not answer a command with Quiet %d, but takes Quiet %d. Using %d to turn Quiet on until the integration starts again",
                self.unique_id,
                QUIET_ON,
                QUIET_ON_FALLBACK,
                QUIET_ON_FALLBACK,
            )
            return

        _LOGGER.info(
            "[%s] The unit answered Quiet %d, but reports Quiet off. Keeping Quiet %d",
            self.unique_id,
            QUIET_ON_FALLBACK,
            QUIET_ON,
        )

    def requeue_failed_values(self) -> None:
        """Put the values of the last failed push back in pending.

        A failed push drops its values from pending. Call this before the
        values are sent again to a new IP address. A value set since the
        failure is newer, so it stays.
        """
        self._state.restore_pending(self._failed_values)
        self._failed_values = {}

    def _remove_unsupported_props(self) -> None:
        """Remove unsupported properties from the list to update."""

        # An empty status is a failed request, not proof that nothing is supported.
        # Pruning on it would leave the device with no properties to poll for good.
        if self._state.polled_properties and not self._state.raw:
            raise GreeProtocolError(
                f"Device '{self._mac_addr}' returned no status values, cannot detect supported properties"
            )

        # Remove all unsupported properties
        self._state.invalidate_missing_properties()

        # A unit can answer a column that only another kind of unit uses: a
        # zone answers the Quiet, X-Fan and energy saving columns of the
        # ducted unit, always with 0. No feature of its kind reads it.
        own = {column for feature in self._kind_features for column in feature.columns}
        for column in self._state.polled_properties:
            if column not in own:
                self._state.remove(column)

        for feature in self._kind_features:
            feature.prune()

        # Last, so detection is done on the full poll list. Some units do not
        # answer a command that holds certain columns (issue 633), so a column
        # that no configured feature needs is neither polled nor written.
        self._state.apply_capabilities()

    def gather_diagnostics(self) -> dict[str, Any]:
        """Return diagnostic info for the device."""
        data: dict[str, Any] = {}

        info = {
            "transport": str(self._api.transport),
            "mac": self.mac_address,
            "mac_controller": self.mac_address_controller,
            "device_type": self._device_type.value,
            "name": self.name,
            "fw": self.firmware_version,
            "is_bound": self._api.bound,
            "is_available": self._api.available,
            "beeper": bool(self._features.value(Beeper)),
            "encryption": str(self._api.encryption_version),
            "key": redact_str(self._api.encryption_key),
        }

        data["info"] = info
        data["kind"] = asdict(self.kind)
        # The features the unit answered. One that is not used is not
        # configured by the user, so it is not polled or written.
        data["features"] = {
            type(feature).__name__: {
                "columns": [str(column) for column in feature.columns],
                "used": feature.used(),
            }
            for feature in self._features
        }
        data["state_info"] = dict(self._state.info)
        data["state"] = {str(k): v for k, v in self._state.raw.items()}
        data["state_pending"] = {str(k): v for k, v in self._state.pending.items()}
        data["state_held"] = {str(k): v for k, v in self._state.held.items()}
        data["state_unknown"] = {str(k): v for k, v in self._state.unknown.items()}

        return data

    async def query_props(
        self,
        props: list[str],
        request_batch: int = 1,
        error_as_missing: bool = False,
        max_attempts: int | None = None,
    ) -> StatusResult:
        """Query the value of the given props."""
        return await self._api.query_props(
            props, request_batch, error_as_missing, max_attempts
        )

    async def query_props_all(
        self,
        request_batch: int = 1,
        error_as_missing: bool = False,
        max_attempts: int | None = None,
    ) -> StatusResult:
        """Query all possible props."""
        return await self._api.query_all_props(
            request_batch, error_as_missing, max_attempts
        )

    async def set_props(self, values: Mapping[str, int]) -> None:
        """Allow setting generic property value set to the device.

        Caution: Don't set random property status.
        """
        return await self._api.set_props(values)

    async def check_fw_updates(self) -> tuple[bool, FirmwareInfoResponse | None]:
        """Check for device updates. Returns the latest firmware info if possible."""
        if not self._firmware_code:
            _LOGGER.error(
                "Unable to retrieve firmware because firmware code is unknown"
            )
            return False, None

        latest_fw = await gree_get_latest_firmware_info(
            GreeRegion.EU, self._firmware_code
        )

        if not latest_fw:
            _LOGGER.error("Unable to retrieve firmware because of a bad server request")
            return False, None

        if not self._firmware_version:
            _LOGGER.error(
                "Unable to assess because current firmware version is unknown"
            )
            return False, latest_fw

        if not latest_fw.version:
            _LOGGER.error("Unable to assess because latest firmware version is unknown")
            return False, latest_fw

        return Version(self._firmware_version) < Version(latest_fw.version), latest_fw

    @property
    def transport(self) -> GreeBaseTransport | None:
        """The Transport assigned to the device."""
        return self._api.transport

    async def set_transport(self, transport: GreeBaseTransport) -> None:
        """Update the transport used by the device for communication."""
        await self._api.set_transport(transport)
        await self._api.rebind()

    @property
    def api_client(self) -> DeviceApiClient:
        """Clinet to interface with the device API."""
        return self._api

    @property
    def name(self) -> str:
        """Friendly name of the device."""
        return self._name

    @property
    def encryption_key(self) -> str | None:
        """Encryption key of the device."""
        return self._api.encryption_key

    @property
    def encryption_version(self) -> EncryptionVersion | None:
        """Return the encryption version of the device."""
        return self._api.encryption_version

    @property
    def unique_id(self) -> str:
        """Return the unique ID of the device (MAC)."""
        return self._mac_addr

    @property
    def mac_address(self) -> str:
        """Return the main MAC address of the device."""
        return self._mac_addr

    @property
    def mac_address_controller(self) -> str:
        """Return the secondary MAC address of the device. For non VRF is the same as MAC otherwise is the MAC of the main controller (same as MAC for the main device)."""
        return self._api.controller_mac

    @property
    def firmware_version(self) -> str | None:
        """Returns the firmware version."""
        fw_str = ""

        if self._firmware_version:
            fw_str += f"{self._firmware_version} "

        if self._firmware_protocol_version.strip():
            fw_str += f"(Protocol: {self._firmware_protocol_version}) "

        return fw_str.strip() or None

    @property
    def firmware_code(self) -> str | None:
        "Code for the firmware WIFI module."
        code: str = self._firmware_code or ""
        if isinstance(self.transport, GreeUdpTransport):
            code += " (UDP)"
        else:
            code += " (MQTT)"
        return code.strip()

    @property
    def device_model_id(self) -> str:
        """The model of the unit."""
        mt = self._state.info.get(InfoProp.MODEL_TYPE, "")
        v = self._state.info.get(InfoProp.VENDER, "")
        model = ""
        if mt.strip():
            model += mt
        if v.strip() and model.strip():
            model += f" ({v})"
        return model

    @property
    def available(self) -> bool:
        """Return True if the device is bound and last connection was successful."""
        return self._api.bound and self._api.available

    def _log_unconfirmed_values(self, sent: Mapping[GreeProp, int]) -> None:
        """Log sent values that the read right after the command does not show.

        This runs for every device, held or not. It shows in the field which
        devices and transports answer with an old or a corrected value.
        """
        for prop, value in sent.items():
            reported = self._state.raw.get(prop)
            if reported is not None and reported != value:
                _LOGGER.debug(
                    "[%s:%s] The read right after the command reports %s=%d, but %d was sent (sub-unit: %s)",
                    self.unique_id,
                    self.transport,
                    prop,
                    reported,
                    value,
                    self.is_sub_unit,
                )

    @property
    def is_sub_unit(self) -> bool:
        """Return True if the device is an indoor unit behind a VRF gateway.

        Connection state, for naming and grouping. How a sub-unit is read and
        held is up to the connection, see DeviceApiClient.reads_may_be_stale.
        """
        return self._api.is_sub_unit

    @property
    def device_type(self) -> DeviceType:
        """Return what kind of device this is. Known after the first bind."""
        return self._device_type

    @property
    def has_held_values(self) -> bool:
        """Return True if sent values still wait for the device to confirm them."""
        return bool(self._state.held)

    @property
    def is_bound(self) -> bool:
        """Return True if the device is bound."""
        return self._api.bound
