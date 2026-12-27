"""The Casambi Bluetooth Select integration."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from functools import partial
import json
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from typing import Final

from bleak.backends.device import BLEDevice
from CasambiBt import Casambi, Group, Scene, Unit, UnitControlType
from CasambiBt._cache import Cache
from CasambiBt._constants import CASA_UUID
from CasambiBt._network import SESSION_CACHE_FILE, TYPES_CACHE_FILE, Network
from CasambiBt.errors import AuthenticationError, BluetoothError, NetworkNotFoundError

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS, CONF_PASSWORD
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
    HomeAssistantError,
    IntegrationError,
)
from homeassistant.helpers import (
    config_validation as cv,
    device_registry as dr,
    entity_registry as er,
)
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.httpx_client import get_async_client
from homeassistant.helpers.typing import ConfigType

from .catalog import CatalogRefreshNetwork
from .connection import CasambiConnection
from .const import DOMAIN, PLATFORMS
from .selection import ImportSelection
from .web import async_register_ui

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

_LOGGER: Final = logging.getLogger(__name__)
_RECONNECT_DELAY = 2
_MAX_RECONNECT_DELAY = 30
_DISCONNECT_TIMEOUT = 10
_RECENTLY_OFFLINE_WINDOW = 10
_STATE_RECOVERY_TIMEOUT = 15
_CASAMBI_MANUFACTURER = 963


async def async_setup(hass: HomeAssistant, _config: ConfigType) -> bool:
    """Make the bundled settings help available before a network is connected."""
    await async_register_ui(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Casambi Bluetooth Select from a config entry."""
    api = CasambiApi(hass, entry, entry.data[CONF_ADDRESS], entry.data[CONF_PASSWORD])
    await api.connect()
    api.selection = ImportSelection.from_entry(hass, entry, api.casa.networkId)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = api

    if entry.options:
        registry = er.async_get(hass)
        for entity_id in api.selection.obsolete_entities(
            hass,
            entry,
            api.casa.networkId,
            keep_legacy_status="selected_units" not in entry.options,
        ):
            registry.async_remove(entity_id)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    _remove_obsolete_devices(hass, entry, api)

    return True


@callback
def _remove_obsolete_devices(
    hass: HomeAssistant, entry: ConfigEntry, api: CasambiApi
) -> None:
    """Remove the old network card and unselected, empty Casambi devices."""
    devices = dr.async_get(hass)
    registry = er.async_get(hass)
    network_id = api.casa.networkId
    hub_key = (DOMAIN, network_id)
    network_devices = dr.async_entries_for_config_entry(devices, entry.entry_id)
    hub = next(
        (device for device in network_devices if hub_key in device.identifiers), None
    )
    unit_keys = {(DOMAIN, unit.uuid) for unit in api.casa.units}
    virtual_prefixes = (f"{network_id}-group-", f"{network_id}-scene-")
    selected = {(DOMAIN, uid) for uid in api.selection.units}
    selected.update(
        (DOMAIN, f"{network_id}-{kind}-{uid}")
        for kind, ids in (
            ("group", api.selection.groups),
            ("scene", api.selection.scenes),
        )
        for uid in ids
    )
    hub_to_remove = None
    for device in network_devices:
        if not device.identifiers or any(
            domain != DOMAIN for domain, _ in device.identifiers
        ):
            continue
        if hasattr(device, "config_entry_id"):
            if device.config_entry_id != entry.entry_id:
                continue
        elif device.config_entries != {entry.entry_id}:
            continue

        rows = er.async_entries_for_device(
            registry, device.id, include_disabled_entities=True
        )
        if hub and device.id == hub.id:
            # Older releases attached group and scene entities here. HA will
            # bind them to their own devices when their platforms add them.
            # Detach any remaining rows (such as disabled entities) so removal
            # of the network card cannot delete their registry settings.
            if any(
                row.platform != DOMAIN or row.config_entry_id != entry.entry_id
                for row in rows
            ):
                continue
            for row in rows:
                registry.async_update_entity(row.entity_id, device_id=None)
            hub_to_remove = device.id
        elif (
            not rows
            and device.identifiers.isdisjoint(selected)
            and (
                (hub and device.via_device_id == hub.id)
                or bool(device.identifiers & unit_keys)
                or any(
                    key.startswith(virtual_prefixes) for _, key in device.identifiers
                )
            )
        ):
            devices.async_remove_device(device.id)

    if hub_to_remove:
        devices.async_remove_device(hub_to_remove)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        casa_api: CasambiApi = hass.data[DOMAIN][entry.entry_id]
        await casa_api.disconnect()
        hass.data[DOMAIN].pop(entry.entry_id)

    return unload_ok


def get_cache_dir(hass: HomeAssistant) -> Path:
    """Return the cache dir that should be used by CasambiBt."""
    conf_path = Path(hass.config.config_dir)
    return conf_path / ".storage" / DOMAIN


def _read_hidden_scene_ids(path: Path) -> set[str]:
    with path.open("rb") as cache:
        scenes = json.load(cache)["network"]["scenes"]
    return {
        str(scene["sceneID"]) for scene in scenes if scene.get("hidden") in (True, 1)
    }


async def get_hidden_scenes(
    hass: HomeAssistant, address: str, network_id: str
) -> set[str]:
    """Read scene visibility omitted by the pinned library's Scene model."""
    # casambi-bt writes the raw network response under the normalized BLE address.
    directory = address.replace(":", "").lower()
    if not directory.isalnum() or not network_id or Path(network_id).name != network_id:
        return set()
    path = get_cache_dir(hass) / directory / f"{network_id}.json"

    def read_hidden_ids() -> set[str]:
        try:
            return _read_hidden_scene_ids(path)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            _LOGGER.warning(
                "Scene visibility is unavailable in the Casambi network cache"
            )
            return set()

    return await hass.async_add_executor_job(read_hidden_ids)


class CasambiApi:
    """Defines a Casambi API."""

    def __init__(
        self,
        hass: HomeAssistant,
        conf_entry: ConfigEntry,
        address: str,
        password: str,
    ) -> None:
        """Initialize a Casambi API."""

        self.hass = hass
        self.conf_entry = conf_entry
        self.selection = ImportSelection()
        self.hidden_scenes: set[str] = set()
        self._refreshed_catalog: tuple[Network, set[str]] | None = None
        self.connection_signal = f"{DOMAIN}_{conf_entry.entry_id}_connection"
        self.address = address
        self.password = password
        self.casa = self._new_client()
        self._network_id: str | None = None
        self._active_address = address
        self._node_addresses = {address}
        self._client_listening = False
        self._recovering = False
        self._online_units: set[str] = set()
        self._recently_offline: dict[str, float] = {}
        self._states_changed = asyncio.Event()

        self._callback_map: dict[int, list[Callable[[Unit], None]]] = {}
        self._cancel_bluetooth_callback: Callable[[], None] | None = None
        self._reconnect_lock = asyncio.Lock()
        self._reconnect_task: asyncio.Task[None] | None = None

    def _new_client(self) -> CasambiConnection:
        return CasambiConnection(get_async_client(self.hass), get_cache_dir(self.hass))

    async def connect(self) -> None:
        """Connect to the configured Casambi network and start monitoring BLE."""
        device = self._ble_device(self.address)
        if device is None:
            raise ConfigEntryNotReady(
                f"Network with address {self.address} wasn't found"
            )

        self._listen_to_client()
        try:
            await self._connect_device(device)
        except IntegrationError:
            await self._disconnect_device()
            raise

        self._cancel_bluetooth_callback = bluetooth.async_register_callback(
            self.hass,
            self._bluetooth_callback,
            {"address": self.address, "connectable": True},
            bluetooth.BluetoothScanningMode.ACTIVE,
        )
        async_dispatcher_send(self.hass, self.connection_signal)
        self._schedule_reconnect()

    def _ble_device(self, address: str) -> BLEDevice | None:
        return bluetooth.async_ble_device_from_address(
            self.hass, address, connectable=True
        )

    def _listen_to_client(self) -> None:
        self.casa.registerDisconnectCallback(self._casa_disconnect)
        self.casa.registerUnitChangedHandler(self._unit_changed_handler)
        self._client_listening = True

    async def _connect_device(self, device: BLEDevice) -> None:
        try:
            await self.casa.connect_node(device, self.address, self.password)
        except (BluetoothError, TimeoutError) as err:
            raise ConfigEntryNotReady("Failed to use bluetooth") from err
        except NetworkNotFoundError as err:
            raise ConfigEntryNotReady(
                f"Network with address {self.address} wasn't found"
            ) from err
        except AuthenticationError as err:
            raise ConfigEntryAuthFailed(
                f"Failed to authenticate to network {self.address}"
            ) from err
        except Exception as err:  # pylint: disable=broad-except
            raise ConfigEntryError(
                f"Unexpected error creating network {self.address}"
            ) from err

        network_id = self.casa.networkId
        if self._network_id is not None and network_id != self._network_id:
            raise ConfigEntryError("Casambi network changed during reconnect")
        self._network_id = network_id
        self._node_addresses = {self.address} | {
            dr.format_mac(unit.address).upper()
            for unit in self.casa.units
            if isinstance(unit.address, str) and unit.address
        }
        self._active_address = device.address.upper()
        self.hidden_scenes = await get_hidden_scenes(
            self.hass, self.address, network_id
        )

    @property
    def available(self) -> bool:
        """Return True if the controller is available."""
        return self.casa.connected and not self._recovering

    def unit_is_online(self, unit: Unit) -> bool:
        """Return availability from notifications received on the current session."""
        return unit.uuid in self._online_units

    @property
    def catalog(self) -> tuple[Casambi | Network, set[str]]:
        """Return the catalog used for choosing devices."""
        return self._refreshed_catalog or (self.casa, self.hidden_scenes)

    async def async_refresh_catalog(self) -> None:
        """Fetch a full cloud catalog while keeping the active BLE connection."""
        async with self._reconnect_lock:
            uuid = self.address.replace(":", "").lower()
            network_id = self.casa.networkId
            if (
                not uuid.isalnum()
                or not network_id
                or Path(network_id).name != network_id
            ):
                raise HomeAssistantError("Casambi network identity is unavailable")

            live_cache_dir = get_cache_dir(self.hass)
            temporary = await self.hass.async_add_executor_job(
                partial(
                    TemporaryDirectory,
                    prefix="casambi-refresh-",
                    dir=live_cache_dir.parent,
                )
            )
            try:
                refresh_dir = Path(temporary.name) / "cache"
                refresh_cache = Cache(refresh_dir)
                await refresh_cache.setUuid(uuid)
                live_cache = Cache(live_cache_dir)
                await live_cache.setUuid(uuid)
                filename = f"{network_id}.json"
                cached_files = (SESSION_CACHE_FILE, TYPES_CACHE_FILE, filename)
                snapshot: dict[str, bytes] = {}
                async with live_cache as source:
                    for name in cached_files:
                        try:
                            snapshot[name] = await (source / name).read_bytes()
                        except FileNotFoundError:
                            continue

                async with refresh_cache as target:
                    for name, data in snapshot.items():
                        await (target / name).write_bytes(data)

                revision = 0
                if filename in snapshot:
                    try:
                        revision = int(
                            json.loads(snapshot[filename])["network"]["revision"]
                        )
                    except (ValueError, KeyError, TypeError):
                        _LOGGER.debug("Cached Casambi catalog has no usable revision")
                network = CatalogRefreshNetwork(
                    uuid, get_async_client(self.hass), refresh_cache, network_id
                )
                await network.load()
                fresh = await network.fetch_catalog(self.password, revision)
                if fresh is not None:
                    async with refresh_cache as target:
                        await (target / filename).write_bytes(fresh)

                await network.update(forceOffline=True)
                hidden = await self.hass.async_add_executor_job(
                    _read_hidden_scene_ids, refresh_dir / uuid / filename
                )
                async with live_cache as target:
                    for name in cached_files:
                        staged = refresh_dir / uuid / name
                        await self.hass.async_add_executor_job(
                            staged.replace, Path(target) / name
                        )
                self._refreshed_catalog = (network, hidden)
            finally:
                await self.hass.async_add_executor_job(temporary.cleanup)

    def get_units(
        self, control_types: list[UnitControlType] | None = None
    ) -> Iterable[Unit]:
        """Return imported units, optionally filtered by control type."""

        units = (u for u in self.casa.units if u.uuid in self.selection.units)
        if not control_types:
            return units

        return filter(
            lambda u: any(uc.type in control_types for uc in u.unitType.controls),  # type: ignore[arg-type]
            units,
        )

    def get_groups(self) -> Iterable[Group]:
        """Return imported groups."""

        return (g for g in self.casa.groups if str(g.groudId) in self.selection.groups)

    def get_scenes(self, domain: str = "scene") -> Iterable[Scene]:
        """Return scenes selected for the requested platform."""

        return (
            s
            for s in self.casa.scenes
            if str(s.sceneId) not in self.hidden_scenes
            and self.selection.scene_domain(str(s.sceneId)) == domain
        )

    async def disconnect(self) -> None:
        """Stop automatic reconnect and disconnect from the controller."""
        if self._cancel_bluetooth_callback is not None:
            self._cancel_bluetooth_callback()
            self._cancel_bluetooth_callback = None

        if self._reconnect_task is not None and not self._reconnect_task.done():
            self._reconnect_task.cancel()
            await asyncio.gather(self._reconnect_task, return_exceptions=True)

        async with self._reconnect_lock:
            await self._disconnect_device()

    async def _disconnect_device(self) -> None:
        if self._client_listening:
            self.casa.unregisterDisconnectCallback(self._casa_disconnect)
            self.casa.unregisterUnitChangedHandler(self._unit_changed_handler)
            self._client_listening = False
        try:
            async with asyncio.timeout(_DISCONNECT_TIMEOUT):
                await self.casa.disconnect()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Casambi connection cleanup failed (%s)", type(err).__name__)

    @callback
    def _casa_disconnect(self) -> None:
        # CasambiBt calls its handlers before it marks the BLE link disconnected.
        self.hass.loop.call_soon(self._handle_connection_loss, self.casa)

    @callback
    def _handle_connection_loss(self, client: CasambiConnection) -> None:
        if client is not self.casa or client.connected:
            return
        self._schedule_reconnect()

    @callback
    def _schedule_reconnect(self) -> None:
        if self._cancel_bluetooth_callback is None or self.casa.connected:
            return
        self._states_changed.set()
        if self._reconnect_task is None or self._reconnect_task.done():
            cutoff = monotonic() - _RECENTLY_OFFLINE_WINDOW
            expected = self._online_units | {
                uuid for uuid, when in self._recently_offline.items() if when >= cutoff
            }
            self._recovering = True
            self._reconnect_task = self.conf_entry.async_create_background_task(
                self.hass, self._reconnect(expected), "Reconnect to Casambi"
            )
            async_dispatcher_send(self.hass, self.connection_signal)

    def _ble_candidates(self, avoid_address: str | None) -> Iterable[BLEDevice]:
        """Use connectable HA advertisements from nodes in the network catalog."""
        seen = bluetooth.async_discovered_service_info(self.hass, connectable=True)
        addresses = [self._active_address, self.address]
        addresses.extend(
            info.address.upper()
            for info in sorted(seen, key=lambda info: info.rssi, reverse=True)
            if info.address.upper() in self._node_addresses
            and _CASAMBI_MANUFACTURER in info.manufacturer_data
            and CASA_UUID in info.service_uuids
        )
        for address in sorted(
            dict.fromkeys(addresses), key=lambda addr: addr == avoid_address
        ):
            if device := self._ble_device(address):
                yield device

    async def _restore_ble(self, avoid_address: str | None) -> bool:
        async with self._reconnect_lock:
            for device in self._ble_candidates(avoid_address):
                await self._disconnect_device()
                self.casa = self._new_client()
                self._online_units.clear()
                self._recently_offline.clear()
                self._states_changed.clear()
                self._listen_to_client()
                try:
                    await self._connect_device(device)
                except IntegrationError as err:
                    _LOGGER.debug("Casambi reconnect failed (%s)", type(err).__name__)
                    await self._disconnect_device()
                    continue
                if self.casa.connected:
                    return True
        return False

    async def _reconnect(self, expected: set[str]) -> None:
        delay = _RECONNECT_DELAY
        avoid_address = None
        while True:
            await asyncio.sleep(delay)
            try:
                connected = await self._restore_ble(avoid_address)
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Error while preparing Casambi reconnect")
                connected = False
            if not connected:
                delay = min(delay * 2, _MAX_RECONNECT_DELAY)
                continue

            delay = _RECONNECT_DELAY
            try:
                async with asyncio.timeout(_STATE_RECOVERY_TIMEOUT):
                    while self.casa.connected and not expected <= self._online_units:
                        await self._states_changed.wait()
                        self._states_changed.clear()
            except TimeoutError:
                pass

            if not self.casa.connected:
                continue
            missing = expected - self._online_units
            if missing and avoid_address is None:
                avoid_address = self._active_address
                _LOGGER.debug(
                    "Retrying Casambi via another node if available; %d states missing",
                    len(missing),
                )
                async with self._reconnect_lock:
                    await self._disconnect_device()
                continue
            if missing:
                _LOGGER.warning(
                    "Casambi reconnected, but %d devices have not reported availability",
                    len(missing),
                )
            self._recovering = False
            async_dispatcher_send(self.hass, self.connection_signal)
            return

    def register_unit_updates(self, unit: Unit, c: Callable[[Unit], None]) -> None:
        """Register a callback for unit updates.

        :param unit: The unit for which changes should be reported.
        :param c: The callback.
        """
        self._callback_map.setdefault(unit.deviceId, []).append(c)

    def unregister_unit_updates(self, unit: Unit, c: Callable[[Unit], None]) -> None:
        """Unregister a callback for unit updates.

        :param unit: The unit for which changes should no longer be reported.
        :param c: The callback.
        """
        self._callback_map[unit.deviceId].remove(c)

    @callback
    def _unit_changed_handler(self, unit: Unit) -> None:
        if unit.online:
            self._online_units.add(unit.uuid)
            self._recently_offline.pop(unit.uuid, None)
        elif unit.uuid in self._online_units:
            self._online_units.remove(unit.uuid)
            self._recently_offline[unit.uuid] = monotonic()
        self._states_changed.set()

        for c in self._callback_map.get(unit.deviceId, ()):
            c(unit)

    @callback
    def _bluetooth_callback(
        self,
        service_info: bluetooth.BluetoothServiceInfoBleak,
        _change: bluetooth.BluetoothChange,
    ) -> None:
        if (
            service_info.connectable
            and service_info.address.upper() in self._node_addresses
        ):
            self._schedule_reconnect()
