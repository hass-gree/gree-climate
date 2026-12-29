"""Tests for adding an entry: the user flow, the YAML import and reauth.

See `conftest.py` for what is real and what is faked.
"""

# pylint: disable=redefined-outer-name
# A test takes a fixture as an argument with the same name. That is the
# pytest pattern, not shadowing.

import copy
import logging
from typing import Any

from aiomqtt.exceptions import MqttConnectError, MqttError
import pytest

from custom_components.gree_custom import helpers as gree_helpers
from custom_components.gree_custom.aiogree import transport_mqtt
from custom_components.gree_custom.aiogree.api import GreeDiscoveredDevice
from custom_components.gree_custom.aiogree.transport_mqtt import GreeMqttTransport
from custom_components.gree_custom.aiogree.transport_udp import GreeUdpTransport
from custom_components.gree_custom.config_schema import CONFIG_SCHEMA
from custom_components.gree_custom.const import (
    CONF_CLOUD,
    CONF_DEVICE_CONNECTION,
    CONF_DEVICE_CONNECTION_CLOUD,
    CONF_DEVICE_CONNECTION_LOCAL,
    CONF_DEVICE_OPTIONS,
    CONF_DEVICES,
    CONF_EXTRA_SCAN_HOSTS,
    CONF_MAC_CONTROLLER_CLOUD,
    CONF_MAX_ONLINE_ATTEMPTS,
    CONF_PREFER_CLOUD,
    CONF_UID,
    CONFENTRY_ID_LOCAL_ONLY,
    DOMAIN,
)
from custom_components.gree_custom.coordinator import GreeCoordinator
from custom_components.gree_custom.helpers import is_mqtt_auth_refusal
from homeassistant.config_entries import (
    SOURCE_IMPORT,
    SOURCE_REAUTH,
    SOURCE_USER,
    ConfigEntry,
    ConfigEntryState,
)
from homeassistant.const import (
    CONF_DISCOVERY,
    CONF_HOST,
    CONF_NAME,
    CONF_PORT,
    CONF_TIMEOUT,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.setup import async_setup_component
from tests.config_flow.conftest import (
    CLOUD_LOGIN,
    DEPRECATED_LOOKUP,
    MAC_A,
    MAC_B,
    MAC_C,
    GreeEnv,
    add_entry,
    binds,
    registry_device,
    start_reconfigure,
    submit,
    submit_device_forms,
)
from tests.conftest import RecordingHandler
from tests.fakes.cloud import TOKEN, USER_ID
from tests.fakes.device import FakeGreeDevice
from tests.fakes.mqtt import BrokerClient, connack_reason
from tests.fakes.vrf import GATEWAY_MAC, FakeVrfGateway, sub_device_macs

# A unit that only the YAML knows.
MAC_D = "c03937d40004"
MAC_E = "c03937e50005"
NEW_TOKEN = "cloud-token-after-reauth"


async def test_user_setup_with_cloud_and_local(
    hass: HomeAssistant, gree: GreeEnv
) -> None:
    """Cloud and local discovery, one LAN unit and one cloud-only unit.

    The cloud lists three units and the LAN scan finds one of them. The user
    picks that one and a cloud-only one. The flow logs in once, binds A over
    UDP and B over MQTT, and closes its own connections when the entry is made.
    """
    host_a = await gree.start_udp(gree.devices[MAC_A])

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["step_id"] == "user"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_DISCOVERY: ["cloud", "local"]}
    )
    assert result["step_id"] == "cloud_add"

    result = await submit(hass, result, **CLOUD_LOGIN)
    assert result["step_id"] == "local_add"
    assert gree.logins == 1

    result = await submit(hass, result, **{CONF_EXTRA_SCAN_HOSTS: [host_a]})
    assert result["step_id"] == "device_picker"
    assert result["description_placeholders"]["devices_found"] == "3"

    result = await submit(hass, result, **{CONF_DEVICES: [MAC_A, MAC_B]})
    assert result["step_id"] == "connection_options"

    result = await submit_device_forms(hass, result, [MAC_A, MAC_B])
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    entry = result["result"]
    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id == str(USER_ID)
    assert entry.data[CONF_CLOUD]["token"] == TOKEN
    assert set(entry.data[CONF_DEVICES]) == {MAC_A, MAC_B}

    conn_a = entry.data[CONF_DEVICES][MAC_A][CONF_DEVICE_CONNECTION]
    conn_b = entry.data[CONF_DEVICES][MAC_B][CONF_DEVICE_CONNECTION]
    assert conn_a[CONF_DEVICE_CONNECTION_LOCAL][CONF_HOST] == host_a
    assert conn_a[CONF_DEVICE_CONNECTION_CLOUD][CONF_MAC_CONTROLLER_CLOUD] == MAC_A
    assert not conn_b[CONF_DEVICE_CONNECTION_LOCAL].get(CONF_HOST)
    assert conn_b[CONF_DEVICE_CONNECTION_CLOUD][CONF_MAC_CONTROLLER_CLOUD] == MAC_B

    # One login in total, the entry setup uses the stored token
    assert gree.logins == 1
    # The flow and the entry each bound A and B once
    assert binds(gree.devices[MAC_A]) == 2
    assert binds(gree.devices[MAC_B]) == 2
    assert binds(gree.devices[MAC_C]) == 0

    # The flow connected to the broker and closed it again. The entry has
    # its own client, for B.
    assert len(gree.broker.clients) == 2
    assert gree.broker.clients[0].exited
    assert len(gree.open_mqtt()) == 1
    gree.assert_only_entry_connections()


async def test_user_setup_passes_connection_options_to_local_bind(
    hass: HomeAssistant,
    gree: GreeEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The local bind uses the timeout and retry count from its form."""
    host_a = await gree.start_udp(gree.devices[MAC_A])
    transports: list[GreeUdpTransport] = []
    real_init = GreeUdpTransport.__init__

    def recording_init(self: GreeUdpTransport, *args: Any, **kwargs: Any) -> None:
        real_init(self, *args, **kwargs)
        transports.append(self)

    monkeypatch.setattr(GreeUdpTransport, "__init__", recording_init)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await submit(hass, result, **{CONF_DISCOVERY: ["local"]})
    result = await submit(hass, result, **{CONF_EXTRA_SCAN_HOSTS: [host_a]})
    result = await submit(hass, result, **{CONF_DEVICES: [MAC_A]})
    # Discovery has finished. The bind now needs more than the class default
    # of three attempts and a timeout longer than the class default of two
    # seconds before the device answers.
    gree.devices[MAC_A].ignore_first = 3
    gree.devices[MAC_A].reply_delay = 3
    result = await submit_device_forms(
        hass,
        result,
        [MAC_A],
        connection={
            MAC_A: {
                CONF_DEVICE_CONNECTION_LOCAL: {
                    CONF_TIMEOUT: 17,
                    CONF_MAX_ONLINE_ATTEMPTS: 7,
                }
            }
        },
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert any(
        transport.ip_addr == host_a
        and transport.timeout == 17
        and transport.max_retries == 7
        for transport in transports
    )
    await hass.async_block_till_done()
    gree.assert_only_entry_connections()


async def test_a_migrated_device_gets_the_cloud_side_of_its_connection(
    hass: HomeAssistant, gree: GreeEnv
) -> None:
    """A unit added over the LAN keeps a cloud controller MAC when moved.

    The cloud entry takes it over from the local-only entry. That stored config
    only has the local side, so the move fills the cloud side in from the
    discovery that matched the device.
    """
    host_a = await gree.start_udp(gree.devices[MAC_A])
    local_entry = await add_entry(hass, ["local"], [MAC_A], [host_a])
    assert local_entry.unique_id == CONFENTRY_ID_LOCAL_ONLY

    # The cloud flow picks only B, so A is moved and not configured again
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_DISCOVERY: ["cloud", "local"]}
    )
    result = await submit(hass, result, **CLOUD_LOGIN)
    result = await submit(hass, result, **{CONF_EXTRA_SCAN_HOSTS: [host_a]})
    result = await submit(hass, result, **{CONF_DEVICES: [MAC_B]})
    result = await submit_device_forms(hass, result, [MAC_B])
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    entry = result["result"]
    assert entry.state is ConfigEntryState.LOADED
    assert set(entry.data[CONF_DEVICES]) == {MAC_A, MAC_B}
    assert hass.config_entries.async_entries(DOMAIN) == [entry]

    conn_a = entry.data[CONF_DEVICES][MAC_A][CONF_DEVICE_CONNECTION]
    # The cloud side came from the discovery, so MQTT has something to address
    assert conn_a[CONF_DEVICE_CONNECTION_CLOUD][CONF_MAC_CONTROLLER_CLOUD] == MAC_A
    assert conn_a[CONF_UID] == USER_ID
    # The local side, and the preference for it, are untouched
    assert conn_a[CONF_DEVICE_CONNECTION_LOCAL][CONF_HOST] == host_a
    assert conn_a[CONF_DEVICE_CONNECTION_CLOUD][CONF_PREFER_CLOUD] is False


async def test_closing_the_user_flow_after_login_closes_its_connection(
    hass: HomeAssistant, gree: GreeEnv
) -> None:
    """The user closes the flow at the LAN step, after the cloud login."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_DISCOVERY: ["cloud", "local"]}
    )
    result = await submit(hass, result, **CLOUD_LOGIN)
    assert result["step_id"] == "local_add"
    assert len(gree.open_mqtt()) == 1

    hass.config_entries.flow.async_abort(result["flow_id"])
    await hass.async_block_till_done()

    assert gree.logins == 1
    assert not gree.open_mqtt()
    assert not hass.config_entries.async_entries(DOMAIN)


async def test_a_cloud_only_bind_logs_no_error(
    hass: HomeAssistant, gree: GreeEnv, component_logs: RecordingHandler
) -> None:
    """Binding a unit that has no host is normal and is not an error."""
    host_a = await gree.start_udp(gree.devices[MAC_A])
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_DISCOVERY: ["cloud", "local"]}
    )
    result = await submit(hass, result, **CLOUD_LOGIN)
    result = await submit(hass, result, **{CONF_EXTRA_SCAN_HOSTS: [host_a]})
    result = await submit(hass, result, **{CONF_DEVICES: [MAC_B]})
    result = await submit(hass, result)
    assert result["step_id"] == "device_options"

    try:
        assert "No controller MAC provided for local transport" not in (
            component_logs.messages(logging.ERROR)
        )
    finally:
        hass.config_entries.flow.async_abort(result["flow_id"])
        await hass.async_block_till_done()


def yaml_device(host: str, port: int, name: str) -> dict:
    """One device as a user writes it in configuration.yaml."""
    return {
        CONF_DEVICE_CONNECTION: {
            CONF_DEVICE_CONNECTION_LOCAL: {CONF_HOST: host, CONF_PORT: port}
        },
        CONF_DEVICE_OPTIONS: {CONF_NAME: name},
    }


async def test_yaml_managed_entry_cannot_be_reconfigured(
    hass: HomeAssistant, gree: GreeEnv, caplog: pytest.LogCaptureFixture
) -> None:
    """An entry from configuration.yaml refuses reconfigure.

    The YAML would put its own values back at the next start. When the YAML
    drops a device, the import removes it from the device registry, without
    the lookup that Home Assistant 2026.10 reports as deprecated.
    """
    hosts: dict[str, tuple[str, int]] = {}
    for mac, name in ((MAC_D, "Study"), (MAC_E, "Washok")):
        gree.devices[mac] = FakeGreeDevice(mac=mac, name=name)
        host = await gree.start_udp(gree.devices[mac], port=0)
        hosts[mac] = (host, gree.devices[mac].port)

    config = {
        DOMAIN: [
            {
                CONF_DEVICES: {
                    MAC_D: yaml_device(*hosts[MAC_D], "Study"),
                    MAC_E: yaml_device(*hosts[MAC_E], "Washok"),
                }
            }
        ]
    }
    assert await async_setup_component(hass, DOMAIN, config)
    await hass.async_block_till_done()

    entries = hass.config_entries.async_entries(DOMAIN)
    assert len(entries) == 1
    entry = entries[0]
    assert entry.unique_id == CONFENTRY_ID_LOCAL_ONLY
    assert entry.state is ConfigEntryState.LOADED
    assert registry_device(hass, entry, MAC_E) is not None

    result = await start_reconfigure(hass, entry)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "yaml_managed"

    # The next start reads a YAML without E. async_setup runs once per test,
    # so this hands the validated item to the import step, as it does.
    item = CONFIG_SCHEMA(
        {DOMAIN: [{CONF_DEVICES: {MAC_D: yaml_device(*hosts[MAC_D], "Study")}}]}
    )[DOMAIN][0]
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_IMPORT}, data=item
    )
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()

    assert set(entry.data[CONF_DEVICES]) == {MAC_D}
    assert registry_device(hass, entry, MAC_E) is None
    assert registry_device(hass, entry, MAC_D) is not None
    assert entry.state is ConfigEntryState.LOADED
    assert DEPRECATED_LOOKUP not in caplog.text

    assert gree.logins == 0
    gree.assert_only_entry_connections()


def reauth_flows(hass: HomeAssistant) -> list:
    """Return the reauth flows in progress."""
    return [
        flow
        for flow in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        if flow["context"]["source"] == SOURCE_REAUTH
    ]


# What the fake cloud answers to a wrong password.
BAD_LOGIN = {"r": 400, "msg": "Wrong password"}


async def test_reauth_after_the_broker_refuses_the_token(
    hass: HomeAssistant, gree: GreeEnv, cloud_entry: ConfigEntry
) -> None:
    """A refused token and a failed login with the stored account start reauth.

    Setup tries one login with the stored account. When that fails too, it
    starts reauth. Reauth logs in once and reloads. Only the cloud block of
    the entry changes. The devices stay as they are.
    """
    devices_before = copy.deepcopy(dict(cloud_entry.data[CONF_DEVICES]))

    gree.broker.refuse_connect = True
    gree.cloud.login_response = BAD_LOGIN
    await hass.config_entries.async_reload(cloud_entry.entry_id)
    await hass.async_block_till_done()

    assert cloud_entry.state is ConfigEntryState.SETUP_ERROR
    flows = reauth_flows(hass)
    assert len(flows) == 1
    assert gree.logins == 1
    assert cloud_entry.data[CONF_CLOUD]["token"] == TOKEN
    # A was bound over UDP before B failed. The failed setup closed it again.
    assert not gree.open_udp()
    assert not gree.open_mqtt()

    gree.broker.refuse_connect = False
    gree.cloud.login_response = {"uid": USER_ID, "token": NEW_TOKEN}

    # Show the form of the step the flow waits in, then submit the stored account
    result = await hass.config_entries.flow.async_configure(flows[0]["flow_id"])
    assert result["step_id"] == "cloud_add"
    result = await submit(hass, result)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()

    assert cloud_entry.state is ConfigEntryState.LOADED
    assert cloud_entry.data[CONF_CLOUD]["token"] == NEW_TOKEN
    assert dict(cloud_entry.data[CONF_DEVICES]) == devices_before
    assert not reauth_flows(hass)

    assert gree.logins == 2
    # The entry connects with the new token
    assert [c.options["password"] for c in gree.open_mqtt()] == [NEW_TOKEN]
    gree.assert_only_entry_connections()


async def test_setup_refreshes_a_revoked_token_once(
    hass: HomeAssistant,
    gree: GreeEnv,
    cloud_entry: ConfigEntry,
    component_logs: RecordingHandler,
) -> None:
    """The Gree app logged in after Home Assistant, so the stored token is dead.

    Regression for the maintainer's report: "Save and reload" right after he
    created a cloud entry raised reauth with bad_credentials, because the
    broker refused the stored token. Setup now logs in once with the stored account, binds B with the new token
    and stores it. Storing the token does not reload the entry again.
    """
    gree.revoke_token(NEW_TOKEN)
    await hass.config_entries.async_reload(cloud_entry.entry_id)
    await hass.async_block_till_done()

    assert cloud_entry.state is ConfigEntryState.LOADED
    assert cloud_entry.data[CONF_CLOUD]["token"] == NEW_TOKEN
    assert cloud_entry.data[CONF_CLOUD]["uid"] == USER_ID
    assert not reauth_flows(hass)

    assert gree.logins == 1
    assert gree.setup_calls == 1
    assert binds(gree.devices[MAC_B]) == 1
    assert any("refused the stored token" in line for line in component_logs.warnings())

    assert [c.options["password"] for c in gree.open_mqtt()] == [NEW_TOKEN]
    gree.assert_only_entry_connections()


async def test_setup_binds_a_cloud_device_that_ignores_the_handshake(
    hass: HomeAssistant,
    gree: GreeEnv,
    cloud_entry: ConfigEntry,
    component_logs: RecordingHandler,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cloud device may never answer bind, as on the China Mainland broker.

    The account already holds the real key, so the setup falls back to it and
    still loads the entry. Local UDP devices keep their normal handshake.
    The fake cloud logs in to EU, so the China Mainland behaviour is patched in.
    """
    monkeypatch.setattr(GreeMqttTransport, "bind_reply_optional", True)
    gree.devices[MAC_B].answer_bind = False
    await hass.config_entries.async_reload(cloud_entry.entry_id)
    await hass.async_block_till_done()

    assert cloud_entry.state is ConfigEntryState.LOADED
    assert not reauth_flows(hass)
    assert binds(gree.devices[MAC_B]) >= 1
    assert any(
        "cloud account instead" in line
        for line in component_logs.messages(logging.INFO)
    )
    # Falling back to the account key is expected here, not a failure.
    assert not [r for r in component_logs.records if r.levelno >= logging.ERROR]
    gree.assert_only_entry_connections()


async def test_setup_starts_reauth_when_the_new_login_fails(
    hass: HomeAssistant, gree: GreeEnv, cloud_entry: ConfigEntry
) -> None:
    """A revoked token and a changed password: one login, then reauth."""
    gree.revoke_token(NEW_TOKEN)
    gree.cloud.login_response = BAD_LOGIN
    await hass.config_entries.async_reload(cloud_entry.entry_id)
    await hass.async_block_till_done()

    assert cloud_entry.state is ConfigEntryState.SETUP_ERROR
    assert len(reauth_flows(hass)) == 1
    assert cloud_entry.data[CONF_CLOUD]["token"] == TOKEN

    assert gree.logins == 1
    assert not gree.open_udp()
    assert not gree.open_mqtt()


async def test_setup_starts_reauth_when_the_new_token_is_refused_too(
    hass: HomeAssistant, gree: GreeEnv, cloud_entry: ConfigEntry
) -> None:
    """The login works, but the broker refuses the new token too: no loop.

    The login made the old token invalid, so the new one stays stored.
    """
    gree.broker.refuse_connect = True
    gree.cloud.login_response = {"uid": USER_ID, "token": NEW_TOKEN}
    await hass.config_entries.async_reload(cloud_entry.entry_id)
    await hass.async_block_till_done()

    assert cloud_entry.state is ConfigEntryState.SETUP_ERROR
    assert len(reauth_flows(hass)) == 1
    assert cloud_entry.data[CONF_CLOUD]["token"] == NEW_TOKEN

    assert gree.logins == 1
    assert not gree.open_udp()
    assert not gree.open_mqtt()


async def test_a_connect_error_that_is_not_about_the_token_does_not_log_in(
    hass: HomeAssistant, gree: GreeEnv, cloud_entry: ConfigEntry
) -> None:
    """A broker that is unavailable is no reason for a new login."""
    gree.broker.refuse_connect = True
    gree.broker.refuse_reason = connack_reason("Server unavailable")
    await hass.config_entries.async_reload(cloud_entry.entry_id)
    await hass.async_block_till_done()

    assert cloud_entry.state is ConfigEntryState.SETUP_ERROR
    assert cloud_entry.data[CONF_CLOUD]["token"] == TOKEN
    assert gree.logins == 0
    assert not gree.open_mqtt()


@pytest.mark.parametrize(
    ("rc", "refused"),
    [
        (4, True),
        (5, True),
        (connack_reason("Bad user name or password"), True),
        (connack_reason("Not authorized"), True),
        (3, False),
        (connack_reason("Server unavailable"), False),
    ],
)
def test_which_connect_errors_are_about_the_token(rc: object, refused: bool) -> None:
    """The MQTT 3.1.1 codes 4 and 5 and the MQTT 5 codes 134 and 135."""
    assert is_mqtt_auth_refusal(MqttConnectError(rc)) is refused
    assert not is_mqtt_auth_refusal(MqttError("lost connection"))


async def test_units_on_their_own_controller_bind_at_the_same_time(
    hass: HomeAssistant, gree: GreeEnv
) -> None:
    """Issue 635: the units of an entry bound one after another.

    A slow or offline unit held up every unit after it. Units with their own
    controller now bind at the same time, so the requests to a slow unit and
    to the other unit overlap.
    """
    unit_a = gree.devices[MAC_A]
    unit_b = gree.devices[MAC_B]
    host_a = await gree.start_udp(unit_a)
    host_b = await gree.start_udp(unit_b)
    entry = await add_entry(hass, ["local"], [MAC_A, MAC_B], [host_a, host_b])

    unit_a.reply_delay = 0.3
    unit_b.reply_delay = 0.3
    gree.reset_counts()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert list(entry.runtime_data) == [MAC_A, MAC_B]
    assert binds(unit_a) == 1
    assert binds(unit_b) == 1
    assert min(unit_b.request_times) < max(unit_a.request_times)
    assert min(unit_a.request_times) < max(unit_b.request_times)
    gree.assert_only_entry_connections()


async def test_sub_units_of_one_gateway_still_bind_once(
    hass: HomeAssistant, gree: GreeEnv
) -> None:
    """The sub-units of a VRF gateway share one transport and one bind.

    They bind one after another, so the second one finds the bind of the
    first and the gateway gets one bind request.
    """
    gateway = FakeVrfGateway(sub_count=2)
    gree.devices["gateway"] = gateway
    host = await gree.start_udp(gateway)
    sub_macs = sub_device_macs(GATEWAY_MAC, 2)
    entry = await add_entry(hass, ["local"], sub_macs, [host])

    gree.reset_counts()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert all(entry.runtime_data[mac].device.is_bound for mac in sub_macs)
    assert binds(gateway) == 1
    gree.assert_only_entry_connections()


async def test_a_failed_parallel_bind_leaves_no_unit_on_a_transport(
    hass: HomeAssistant, gree: GreeEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 686 with the parallel bind of issue 635.

    B fails after its bind while A binds at the same time. B takes itself off
    its transport, and Home Assistant shuts down the coordinator of A, so no
    transport of the failed setup still holds a unit.
    """
    transports: list[GreeUdpTransport] = []
    real_init = GreeUdpTransport.__init__

    def recording_init(self: GreeUdpTransport, *args: Any, **kwargs: Any) -> None:
        real_init(self, *args, **kwargs)
        transports.append(self)

    monkeypatch.setattr(GreeUdpTransport, "__init__", recording_init)
    unit_a = gree.devices[MAC_A]
    unit_b = gree.devices[MAC_B]
    host_a = await gree.start_udp(unit_a)
    host_b = await gree.start_udp(unit_b)
    entry = await add_entry(hass, ["local"], [MAC_A, MAC_B], [host_a, host_b])

    # Every status read of B comes back empty, so its bind stops on GreeProtocolError
    unit_b.max_columns = 0
    # Only the transports of the failed setup count, not those of the config flow
    transports.clear()
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert len(transports) == 2
    assert all(not t.connections for t in transports)
    assert not gree.open_udp()


async def test_a_failed_bind_closes_the_mqtt_transport(
    hass: HomeAssistant, gree: GreeEnv, cloud_entry: ConfigEntry
) -> None:
    """B connects over MQTT but its bind fails, so setup retries later.

    Regression for issue 686: no device was bound to the MQTT transport, so
    no coordinator closed it, and the client stayed connected next to the one
    of the next try.
    """
    # Every status read comes back empty, so the bind stops on GreeProtocolError
    gree.devices[MAC_B].max_columns = 0
    await hass.config_entries.async_reload(cloud_entry.entry_id)
    await hass.async_block_till_done()

    assert cloud_entry.state is ConfigEntryState.SETUP_RETRY
    assert not gree.open_mqtt()
    assert not gree.open_udp()


async def test_a_failed_first_refresh_closes_the_mqtt_transport(
    hass: HomeAssistant,
    gree: GreeEnv,
    cloud_entry: ConfigEntry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B binds over MQTT, then its first refresh fails, so setup retries later.

    Regression for issue 686: the coordinator of B unbinds B, but that only
    unsubscribes. The MQTT client stayed connected.
    """
    real_first_refresh = GreeCoordinator.async_config_entry_first_refresh

    async def failing_first_refresh(self: GreeCoordinator) -> None:
        if self.device.mac_address == MAC_B:
            raise ConfigEntryNotReady("first refresh failed")
        await real_first_refresh(self)

    monkeypatch.setattr(
        GreeCoordinator, "async_config_entry_first_refresh", failing_first_refresh
    )
    await hass.config_entries.async_reload(cloud_entry.entry_id)
    await hass.async_block_till_done()

    assert cloud_entry.state is ConfigEntryState.SETUP_RETRY
    assert not gree.open_mqtt()
    assert not gree.open_udp()


async def test_a_lost_mqtt_link_during_setup_retries_the_setup(
    hass: HomeAssistant,
    gree: GreeEnv,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A cloud device must not be left out until a manual reload.

    B is set up, then the link drops at the first request after the bind of
    C. B unbinds before the transport closes, so the retry logs no errors
    from its shutdown.
    """
    entry = await add_entry(hass, ["cloud"], [MAC_B, MAC_C])
    publish = BrokerClient.publish
    requests_c = 0

    async def drop_after_the_bind_of_c(
        self: BrokerClient, topic: str, payload: str, qos: int = 0
    ) -> None:
        nonlocal requests_c
        if topic == f"request/{MAC_C}":
            requests_c += 1
            if requests_c == 2:
                self.drop()
                return
        await publish(self, topic, payload, qos)

    monkeypatch.setattr(transport_mqtt, "_RECONNECT_DELAY_MIN", 60.0)
    monkeypatch.setattr(BrokerClient, "publish", drop_after_the_bind_of_c)
    caplog.clear()
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert requests_c == 2
    assert not gree.open_mqtt()
    assert "never retrieved" not in caplog.text
    assert "GreeBindingError" not in caplog.text


async def test_a_new_address_found_by_discovery_is_saved(
    hass: HomeAssistant, gree: GreeEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """try_find_new_ip changed the entry data in place.

    async_update_entry then saw no change and saved nothing, so the address
    was lost at the next start.
    """
    unit_a = gree.devices[MAC_A]
    host_a = await gree.start_udp(unit_a)
    entry = await add_entry(hass, ["local"], [MAC_A], [host_a])
    device = entry.runtime_data[MAC_A].device
    stored = entry.data
    new_host = "192.0.2.77"

    async def discover(**_kwargs: Any) -> list[GreeDiscoveredDevice]:
        return [GreeDiscoveredDevice(mac=device.mac_address_controller, host=new_host)]

    async def no_addresses(_hass: HomeAssistant) -> list[str]:
        return []

    monkeypatch.setattr(gree_helpers, "gree_discover_devices", discover)
    monkeypatch.setattr(gree_helpers, "get_discovery_addresses", no_addresses)
    saved: list[bool] = []
    real_update = hass.config_entries.async_update_entry

    def spy_update(*args: Any, **kwargs: Any) -> bool:
        result = real_update(*args, **kwargs)
        saved.append(result)
        return result

    monkeypatch.setattr(hass.config_entries, "async_update_entry", spy_update)

    assert await gree_helpers.try_find_new_ip(hass, device, entry)

    assert saved == [True]
    local = entry.data[CONF_DEVICES][MAC_A][CONF_DEVICE_CONNECTION][
        CONF_DEVICE_CONNECTION_LOCAL
    ]
    assert local[CONF_HOST] == new_host
    old_local = stored[CONF_DEVICES][MAC_A][CONF_DEVICE_CONNECTION][
        CONF_DEVICE_CONNECTION_LOCAL
    ]
    assert old_local[CONF_HOST] != new_host
