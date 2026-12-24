# Architecture

Everything lives under `custom_components/gree_custom/`. There are two layers. The protocol layer (`aiogree/`) knows the device and nothing about Home Assistant. The Home Assistant layer knows entities and config entries and calls into `aiogree/`.

## Protocol layer, `aiogree/`

No Home Assistant imports here.

| File | What it does |
|---|---|
| `api.py` | Wire protocol. `GreeProp`, `InfoProp` and `OtherProps` enums, pack builders, status and command requests, discovery, `StatusResult`. |
| `cipher.py` | `CipherV1` (AES-128 ECB) and `CipherV2` (AES-128 GCM). `EncryptionVersion` enum. |
| `transport.py` | `GreeBaseTransport` and `BindingInfo`. Shared request and listener logic. `request_json()` encrypts, sends, decrypts. Owns the binding: one `BindingInfo` (key, version, cipher) per controller MAC, shared by every device of that controller, see [protocol.md](protocol.md#one-bind-per-controller). `add_device()` and `remove_device()` track which devices use it. |
| `transport_udp.py` | Local UDP transport. Port 7000. A new socket per request, one request at a time, retries with backoff. |
| `transport_mqtt.py` | Gree Cloud MQTT transport, one broker per region. |
| `cloud_api.py` | Gree Cloud REST login and device list, one host per region. |
| `device.py` | `GreeDevice`, the core of a device: bind, probe, poll, state, transport, write, type detection, diagnostics and identity. What a unit can do is in its features, see [Feature components](#feature-components). |
| `features/` | The feature components: `base.py` (`Feature`, `FeatureSet`), `kinds.py` (the feature list of each kind of unit), and one module per group: `power.py`, `mode.py`, `fan.py` (fan speed, turbo, quiet), `comfort.py` (sleep, smart heat, energy saving, auxiliary heat), `humidity.py`, `temperature.py`, `swing.py`, `on_off.py` (the light, health and other plain on/off features), `sensors.py`. |
| `device_api_client.py` | `DeviceApiClient`. Holds the transport and the controller MAC of one device. Says whether a read may be stale after a command (`reads_may_be_stale`, true for a sub-unit). Binds through the transport and reads the key and cipher from it, so it does not keep its own. Runs the property queries. |
| `device_state.py` | `DeviceState`. Raw values, pending values, info values, which props are polled. |
| `helpers.py` | Encrypt and decrypt packs, temperature math, `TempOffsetResolver`, `redact_str`, `chunked`. |
| `const.py` | Protocol constants: `MAX_PACK_SIZE`, `MIN_PACK_PROPS`, `STATUS_CANARY_PROP`, `PROBE_TIMEOUT`, `PROBE_TIMEOUT_LOCAL`, `STATUS_CANARY_PROP_MAX_REQUESTS`, temperature and humidity ranges. |
| `errors.py` | Exceptions. `GreeConnectionError` means no answer. `GreeProtocolError` means a bad answer. `GreeBindingError` means the key exchange failed. |

## Home Assistant layer

| File | What it does |
|---|---|
| `__init__.py` | Entry setup. Builds transports and devices, binds them, starts one `GreeCoordinator` per device. Creates and links the VRF controller devices, see [VRF controller device](#vrf-controller-device). |
| `coordinator.py` | `GreeCoordinator`. Polls on `scan_interval` and listens for status pushed by the device. Polls again every 2 s after a command while the device has not confirmed it, until the hold ends. |
| `setpoint_memory.py` | `SetpointMemory`. The target temperature of a device per mode, stored with its unit per device MAC. Used unless the `setpoint_memory` option is off: by the ducted unit of a zone controller for its zones, so a mode change works like one on the wall panel, and by a standalone or VRF unit for itself. The coordinators feed it after every read and send what it sets, and the climate entity keeps it in its restore state. It does no I/O and imports nothing from Home Assistant. See [protocol.md](protocol.md#target-temperatures-per-mode). |
| `config_flow.py` | Setup, reconfigure, reauth and YAML import flows. Local discovery, cloud login, device picker, per device options. Reconfigure is a menu over the same steps, see [config-entry.md](config-entry.md#reconfigure). `async_step_import` turns one validated YAML item into a config entry. |
| `config_schema.py` | `CONFIG_SCHEMA` for the `gree_custom:` block in `configuration.yaml`. Validates the YAML, normalizes the MAC addresses and fills the defaults. It also holds the form schemas that the config flow shows. |
| `migration.py` | Moves a 4.x setup (domain `gree`) to this integration: config entries, the `gree:` YAML block, and the device and entity registry rows. See [config-entry.md](config-entry.md#migration-from-4x). |
| `climate.py`, `switch.py`, `sensor.py`, `binary_sensor.py`, `number.py`, `select.py` | Entity platforms. |
| `entity.py`, `platform_helpers.py` | Base entity, availability logic, shared helpers. |
| `repairs.py` | Fix flow for the `legacy_entries` repair issue, which removes the disabled 4.x entries. |
| `services.py`, `services.yaml` | Services `get_prop_values` and `get_prop_values_all`. |
| `diagnostics.py` | Diagnostics download for the entry and for a device. Redacts keys and passwords. |
| `helpers.py` | Discovery addresses, IP recovery, config entry lookups, and `reconcile_vrf_controllers()`. |
| `const.py` | Config keys, defaults, mode maps, `CURRENT_CONF_VERSION`. |

Also in the repo root: `supported-devices.md`, `manual-configuration.yaml`, `hacs.json`.

## Discovery

Discovery runs before any device object exists, and it has its own path.

- `gree_discover_devices_local()` sends a `scan` broadcast and reads whatever
  answers inside the listen window. The window is a plain sleep, so it always
  takes the full timeout.
- `gree_discover_device_local()` scans one host. A host that does not answer
  gives an empty list and a debug message, not an error.
- A host that answers with `subCnt` above zero is a VRF gateway. It is bound,
  asked for its sub-device list, and then left out of the result itself. Only
  the units behind it are returned. The list request has three forms, see
  [protocol.md](protocol.md#vrf-gateways).
- `gree_discover_devices_local()` handles the scan replies side by side, so
  one slow gateway does not hold up the others.

Both functions build their own `GreeUdpTransport` and neither closes it. The
socket opens on the first request and is closed again when the function returns,
because `asyncio_dgram` closes it in `__del__`. Measured over 12 discovery runs
in a row, the number of open file descriptors stayed flat, so nothing builds up.
An explicit `disconnect()` would still be clearer, because this leans on
reference counting rather than on the code saying what it means.

## How a device comes to life

`GreeDevice.bind_with_transport()` runs these steps in order:

1. Bind. Try the local transport first, then MQTT. Binding is the key exchange, see [protocol.md](protocol.md#encryption). Right after the key exchange, `probe_device_limits()` measures how many columns one status request may carry on this firmware, see [protocol.md](protocol.md#requests-and-batching).
2. `fetch_device_info()`. Asks for the `InfoProp` columns (MAC, name, model, firmware). If the reply has fewer values than columns, it asks again for one column per request, see [protocol.md](protocol.md#requests-and-batching). Then `_detect_device_type()` finds the kind of unit, and `_set_up_features()` builds the feature list of that kind, see [Feature components](#feature-components).
3. `fetch_device_status()`. Asks for all polled `GreeProp` columns. The request is split into batches, see [protocol.md](protocol.md#requests-and-batching). Over MQTT the status is read a second time and both reads are merged, because the cloud can answer the first read with a late copy of an earlier reply. See [protocol.md](protocol.md#cloud).
4. `_remove_unsupported_props()`. Any prop the device did not return is removed from polling for the life of the object. If the device returned nothing at all, this raises `GreeProtocolError` instead, so the unit does not set up. See [Recovery](#recovery) for what happens then. Then every feature of the kind runs its `prune()`. Where one value has several columns (the sensors, and the target temperature, its bit and the unit), the feature keeps one column per group, and then reads and writes only that column. See [protocol.md](protocol.md#temperature). The compressor telemetry temperatures are only kept when they are not 0. The compressor frequency is kept when the unit answers it, also at 0, see [protocol.md](protocol.md#compressor-telemetry).
5. `DeviceState.apply_capabilities()`, at the end of step 4. It records which props the device answered, then drops from the poll list every prop that is not in the capabilities. See [Detection and capabilities](#detection-and-capabilities).
6. `_filter_features()`. `device.features` keeps the features whose columns the unit answered. The beeper is only written, so it always counts as answered. The debug log lists these features, and then the ones in use, each with its columns in use: those the user also configured.

When step 2, 3, 4, 5 or 6 fails, the device unbinds again before the error is raised. The transport holds the device from step 1 on, and a transport only closes its connection when its last device is gone. Without the unbind, a failed setup left an MQTT client connected that nothing used (issue 686). When the first refresh of the coordinator fails, setup shuts that coordinator down, which unbinds the device. When the whole setup fails later, Home Assistant shuts down the coordinators of the units that did bind. Units that bind at the same time (issue 635) do not change this: setup waits for every unit before it raises, so a unit that did bind always has its coordinator.

After that the coordinator calls `fetch_device_status()` every `scan_interval` seconds (default 60).

`async_setup_entry` first makes every device and transport of the entry, then binds them. In an entry without an MQTT transport, the devices of different local controllers bind at the same time, so a slow or offline unit does not hold up the binds of the others (issue 635). The sub-units of one controller share one transport and one bind, so they bind one after another. In an entry with an MQTT transport every device binds one after another, because they share one MQTT connection and the token refresh. Either way the platforms are set up after the last bind, so an offline unit still makes the whole setup wait for its own retries. The coordinators keep the order of the entry. A unit that fails its bind or its first refresh gets no coordinator, and the other units still load, see [Recovery](#recovery).


Entities are only created for features the device has, see [Feature components](#feature-components). A device with few features gets few entities. That is by design.

## VRF controller device

The indoor units behind one local VRF gateway are grouped under a controller device in the device registry. The device page of the gateway then shows the units under **Connected devices**.

- A sub-unit is a device whose `connection.local.mac_controller_local` is set and differs from its own MAC. The runtime `mac_address_controller` is not used, because for MQTT it comes from the cloud MAC.
- Every local controller MAC with at least one sub-unit gets one controller device. Its identifier is `(gree_custom, "controller_<mac>")`, its model is `VRF gateway`, and its name comes from the `vrf_controller` device translation.
- A zone controller gets the same controller device, with model `Zone controller` and the `zone_controller` translation. The `device_type` of a bound sub-unit decides which. With no bound sub-unit the registry keeps the last known model and name, and a new device gets the VRF label.
- The controller has no entities. Its `connections` hold the gateway MAC. Discovery never returns the gateway itself as a device, so no other device of this integration has that MAC.
- Its `sw_version` and `hw_version` come from the first bound sub-unit, because the firmware belongs to the WiFi module of the gateway. With no bound sub-unit the registry keeps the last known values.
- A cloud-only VRF has no local controller MAC, so it gets no controller device yet.

`reconcile_vrf_controllers()` in `helpers.py` does the work. Entry setup calls it twice. The first call, before the platforms are set up, creates the wanted controllers and removes the ones without a sub-unit. A wanted controller is never removed and created again, so its device id, user name and area survive a restart. The second call, after the platforms are set up, links each sub-unit with `async_update_device(via_device_id=...)`. The sub-unit devices only exist once their entities are added.

The link is set from setup code with `async_update_device(via_device_id=...)`, and not through `DeviceInfo`. This was needed while the floor was 2026.3, because there `DeviceInfo` only had `via_device`, a tuple. With the 2026.11 floor that reason is gone, so the link can move to `DeviceInfo` (`via_device_id`) or `ChildDeviceInfo` later. The sub-units are looked up in `async_entries_for_config_entry()`, because `async_get_device()` is deprecated in 2026.9. That call works on every version.

A user cannot delete the controller. `async_remove_config_entry_device()` raises the `remove_vrf_controller` error for it. After a sub-unit is deleted, the reconcile runs with the new device list, so a controller without sub-units goes away at once. The device diagnostics of a controller list the diagnostics of its sub-units.

## State model

State lives in `DeviceState`, one per device.

- `raw` is what the device last reported, as integers.
- `pending` is what we want to send next. `set()` writes here. Reads check `pending` first, then `held`, then `raw`.
- `held` is what was sent in the last commands to a VRF sub-unit and is not confirmed by the gateway yet. The device holds when the connection says a read may be stale (`DeviceApiClient.reads_may_be_stale`), not by checking the kind itself. A hold ends when the device reports the sent value, or after 8 s. See [protocol.md](protocol.md#stale-state-after-a-command).
- `push_device_status()` sends the pending values in one command, moves them to `held`, and then refreshes `raw`.
- When the command fails, `push_device_status()` drops the sent values from `pending` and raises. The entities then show what the unit reports, and the failed values do not ride along in the next command (issue 633). A value set while the command was on its way is newer, so it stays (`DeviceState.drop_pending()`).
- One push runs at a time for each device. A push that starts while another one waits on the unit waits for it, and then sends only what is still pending. Without that, the second push copied the values of the first one, for example Quiet 2 during the Quiet fallback, and failed with them (PR 664).
- `info` holds the `InfoProp` values as strings.
- `unknown` holds columns the device sent that we do not know. They show up in diagnostics.
- `uses(prop)` is true only if the prop is in `raw` and in the capability list. The beeper is never in `raw`, so it only needs the capability list.
- `answers(prop)` is true if the device answered the prop at bind, whatever the capability list. The beeper always counts as answered.
- `polled_properties` is the list that goes out on every poll. It only shrinks.
- Push-only props (`_push_only_props`) are not polled, but are taken from a status the device sends on its own. `accept_pushed(prop)` moves a prop there from the poll list. They count as answered, and `apply_capabilities()` gates them like polled props. Only `ElcAll` uses this, on a unit that answers `ElcEn=1` over a transport that delivers pushes. See [protocol.md](protocol.md#energy-metering).

## Detection and capabilities

A device polls and writes only the props that its configured features and climate options need.

- The capability list comes from `device_capabilities()` in `platform_helpers.py`. It is every `GreeProp`, minus the columns of the features in `FEATURE_CLASSES` that the user did not turn on. The kind of unit is not known yet, so these are the default columns of each feature class, with the columns of the features it needs (`needs`): Light Sensor also polls `Lig`. `Dwet` belongs to Humidity Control, together with `Dmod`. A prop that two features share, such as `Lig`, is kept when either one is on.
- The climate options leave out more props, but only when the option is set and empty. An option that is not set keeps its props, because the climate entity then uses its default list.
  - No HVAC modes: there is no climate entity, so `SetTem`, `TemRec`, `Add0.5` and `Add0.1` are left out. `Mod` is left out too, unless a feature that reads the mode is on: Sleep, Smart Heat 8°C, Energy Saving and Humidity Control check the mode before they turn on, Auxiliary Heat is only available in some modes, and Auto X-Fan acts in Cool. `StTem` and `StFahFlg` stay, because a zone uses them.
  - No fan modes: `WdSpd`, `Quiet` and `Tur` are left out. Without Quiet or Turbo in the list, `Quiet` or `Tur` is left out. A zone controller has turbo as a fan speed, so `WdSpd` stays while the list has any mode.
  - No vertical swing modes: `SwUpDn`. No horizontal swing modes: `SwingLfRig`.
  - Half degrees off: `Add0.5` and `Add0.1`. `TemRec` stays, because it is also the bit for whole degrees Fahrenheit. When the option is not set, both columns stay, because a zone then uses half degrees. The options form shows the field on `detects_half_degrees`, which ignores the capabilities.
- Some props are never left out: `Pow`, which the zone feature maps to, and every column of `SENSOR_CLASSES`, such as `CompressorFqy`. The temperature units are in no feature and no option, so they stay too.
- Entry setup passes the list to `GreeDevice`. The config flow does not, so a device bound in the flow keeps every prop.
- Detection does not use the list. The bind asks for the full poll list and prunes on what the device answered. Only after that does `apply_capabilities()` take the other props out of the poll list.
- A second bind of the same object keeps the detection of the props outside the list, because it can no longer see them.
- `Feature.used()` uses the list, and decides on the entities and on what is written. `Feature.offered()` does not. The options form uses `offered()` for the features field, the climate options and setpoint memory, because Edit device reuses the running device to skip a bind. A feature the user turned off, or an option left empty, is still offered there.
- A change of the features or the options reloads the entry, which builds the device again with the new list.
- The beeper columns are only sent with the beeper feature. The three features Sleep, Smart Heat 8°C and Energy Saving turn each other off, but only the ones the device supports. So no column outside the list is sent. Some units do not answer a command that holds the beeper columns or `StHt` (issue 633).

## Feature components

What a unit can do lives in feature components, in `aiogree/features/`. `device.py` keeps only the core.

- A feature (`Feature`) is one thing a unit can do or report: power, the mode, the fan speed, turbo, a sensor. It owns its columns, how it reads and writes them, and its rules. The columns are constructor settings, and every feature can be made without them, with its default columns. A feature has one type of value, as in `Feature[OperationMode]`, and `value` returns it, or None when the unit lacks the feature or the user did not configure it. `aiogree` never makes up a value: the caller decides what None means.
- A feature the user can set extends `WritableFeature`. `check()` refuses a value the unit cannot take now, `write()` puts the columns in the next command, and `set()` does both and applies the rules below. The sensors are read-only.
- Most features are one column. They extend `ColumnFeature`, `WritableColumnFeature`, or `OnOffFeature` for an on/off column. A feature without its own constructor names its column in `default_column`; the others show it as the default of the argument.
- The operation modes in which a feature works are in its `modes`, and `in_its_modes()` in `mode.py` checks them. The check of a feature uses it to refuse a write, and the entity uses it for its availability. So do not repeat these modes in an entity.
- A kind of unit (a standalone unit, a VRF unit, the ducted unit of a zone controller, a zone) is not a subclass of the device. `features_for()` in `kinds.py` gives every kind the same features in the same order, and a kind only names the ones it sets up in its own way. The units of a zone controller have their own mode tables, and turbo as fan speed 6.
- A fact about a kind that does not depend on what the unit answers is in `Kind`, and `device.kind` returns it: a zone has no climate entity (`has_climate`), and the ducted unit sets the mode of all its zones (`drives_zones`). Do not use a feature to find the kind of a unit: a feature is dropped when the unit does not answer its columns.
- The bind builds the list again only when it finds another kind than before. Until the first bind a device is a standalone unit. `adopt()` lets a feature take over a user option that was set before that bind: the beeper setting, the half degree option and the picked column of a sensor.
- After the bind, `device.features` keeps the features whose columns the unit answered. An empty status never gets that far, because the prune raises.

`features.value(X)` reads a feature, and `features.set(X, value)` sets it as a user write. Neither needs a check first: `value()` returns None and `set()` returns False when there is nothing to read or set. For the other cases there are three questions about a feature, and each has one call:

| Question | Call | Used by |
|---|---|---|
| Does the unit have it? | `features.get(X)`, or None. `features[X]` raises `GreeFeatureUnavailable`, a `GreeError` | Another property of a feature, such as `TargetTemperature.step` |
| Does the unit have it, and did the user configure it? | `features.used(X)`, or None (issue 633) | Creating entities, a rule that writes its own column |
| Can the user turn it on? | `features.offers(X)` | The options form |

`used()` needs one of the main columns of a feature, `offers()` needs all of them, and also the features in `needs`. `main_columns` leaves out a helper column, such as the target of humidity control.

The code outside `aiogree` asks for a feature and never for a column:

- Every entity description names its `feature`. `supported_descriptions()` creates the entity only when the unit supports that feature, and the entity is unavailable when the feature is gone.
- `FEATURE_CLASSES` in `const.py` names the feature behind each option of the features field. The poll list is made from the same classes, before the bind. So a kind of unit must keep the default columns of these features, and a test checks that.
- `aiogree` does not know Home Assistant, so a default for a missing value is chosen here. A missing mode, fan speed or swing shows as Auto or default, and `temperature_unit()` in `helpers.py` gives Celsius.

The core keeps the Quiet fallback in its push code. It tells `Quiet` with `use_fallback()` when the unit took the fallback value.

### Rules between features

A user write is `set()` of a feature. It writes its own columns, and then `FeatureSet.tell_others()` calls `on_user_write(source)` on every other feature, in the order of the kind list. The source already has its new value, so a rule reads `source.value`. A rule writes only the own columns of its feature, through `write()`, which tells nobody. So only a user write is passed on. A rule turns its feature off with `turn_off_for()`, which logs what caused it. `FeatureSet.tell_others()` also refuses a second round while one runs.

A push sends the mode and the temperature first, and power and the beeper last. The other values go in the order they were written. The order matters, because a unit may handle a command column by column. So at the end `set()` moves its own columns behind the ones of the features it turned off, with `DeviceState.send_last()`. Quiet is the one exception. `test_kind_pins.py` pins it.

| User write | Rules, in order, then its own columns |
|---|---|
| Mode | Humidity control off, energy saving off outside Cool, smart heat off outside Heat, turbo off outside Cool and Heat on a zone controller. Then `Mod`. |
| Fan speed other than Auto | Energy saving off, smart heat off. Then `WdSpd`. |
| Sleep on | Energy saving off, smart heat off. Then the sleep columns. |
| Smart heat on | Sleep off, energy saving off. Then `StHt`. |
| Energy saving on | Sleep off, smart heat off. Then `SvSt`. |
| Turbo on | `Quiet` 0. Then `Tur`, or `WdSpd` 6 on a zone controller. |
| Quiet on | `Quiet` first, then turbo off. |

### Not a feature

- The device type stays on the device, because detection is part of the bind. Only `helpers.py` (the model name of the controller device) and the zone list in `__init__.py` read it.
- `is_sub_unit` stays on the device as connection state, for naming and grouping.
- The once-per-start flag of the Quiet fallback stays on the device, because the push code owns the fallback.

## Availability

An entity is available when the last coordinator poll succeeded and the device client reports itself available. One missed poll makes the entity unavailable until the next good poll. `disable_available_check` in the device options turns this off, and the entity is then always available.

`max_online_attempts` in the local connection options sets how many times one UDP request is retried. It does not set how many polls may fail in a row.

## Recovery

A unit that does not set up (no answer, an empty status, or a failed first refresh) gets a "Device connection failed" repair issue. What happens next:

- When no unit of the entry sets up, setup raises `ConfigEntryNotReady`, and Home Assistant retries the whole setup with its own backoff.
- When some units set up, the entry loads with them. A background task of the entry tries the other units again: first after 30 s, then with a wait that doubles up to 5 minutes. When a try of a local unit fails, it also runs `try_find_new_ip()`, and tries the unit again at once when it has a new address. This does not work for a unit whose last try was over MQTT. When a unit answers, the task reloads the entry, so the unit gets its coordinator and its entities (issue 670). During the reload the units that work are unavailable until the setup ends. When the unit that answered stops answering again, that takes as long as its bind timeout, about 33 s with the default options.
- The wait is kept across that reload, per entry. So a unit that answers the try and then fails in the reload is tried again after a longer wait, not after 30 s. The wait goes back to 30 s when every unit sets up.
- Before the reload, the task closes the transports of its tries that no coordinator uses, for example the MQTT client of a unit whose local bind failed. An unload cancels the task, and the task then closes all transports of its tries. When Home Assistant stops, it cancels the task while the coordinators still run, so the task then closes only the transports that no coordinator uses.
- A unit that the user removes from the entry is not tried again.
- Over MQTT one exception stays: when the MQTT link drops during the bind of a unit, the whole setup is retried, because every unit of the entry uses that link.

When a poll fails with `GreeConnectionError`, the coordinator runs `try_find_new_ip()`. That does a discovery broadcast, and if the device's MAC shows up with a new IP, the config entry is updated and the poll is retried once. A failed command is retried the same way: `GreeCoordinator.push_device_status()` first calls `GreeDevice.requeue_failed_values()`, because the failed push dropped its values from `pending`.
