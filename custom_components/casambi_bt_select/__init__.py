"""The Casambi Bluetooth Select integration."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
import json
import logging
from pathlib import Path
from typing import Final

from CasambiBt import Casambi, Group, Scene, Unit, UnitControlType
from CasambiBt.errors import AuthenticationError, BluetoothError, NetworkNotFoundError

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS, CONF_PASSWORD
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
)
from homeassistant.helpers import (
    config_validation as cv,
    device_registry as dr,
    entity_registry as er,
)
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.httpx_client import get_async_client
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN, PLATFORMS
from .selection import ImportSelection
from .web import async_register_ui

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

_LOGGER: Final = logging.getLogger(__name__)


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

    devices = dr.async_get(hass)
    hub = devices.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, api.casa.networkId)},
        name=api.casa.networkName,
        manufacturer="Casambi",
        model="Network",
    )
    api.hub_device_id = hub.id

    if entry.options:
        registry = er.async_get(hass)
        affected_devices: dict[str, str] = {}
        for entity_id in api.selection.obsolete_entities(
            hass,
            entry,
            api.casa.networkId,
            keep_legacy_status="selected_units" not in entry.options,
        ):
            row = registry.async_get(entity_id)
            if (
                row
                and row.device_id
                and row.unique_id.startswith(
                    (f"{api.casa.networkId}-group-", f"{api.casa.networkId}-scene-")
                )
            ):
                affected_devices[row.device_id] = row.unique_id
            registry.async_remove(entity_id)

        # Keep the scene device (and its area) across a scene/light transition.
        # Only retire an empty card that belonged to an explicitly removed object.
        selected_devices = {
            (DOMAIN, f"{api.casa.networkId}-{kind}-{uid}")
            for kind, ids in (
                ("group", api.selection.groups),
                ("scene", api.selection.scenes),
            )
            for uid in ids
        }
        for device_id, object_key in affected_devices.items():
            device = devices.async_get(device_id)
            if (
                device
                and device.via_device_id == hub.id
                and (DOMAIN, object_key) in device.identifiers
                and not device.identifiers.intersection(selected_devices)
                and not er.async_entries_for_device(
                    registry, device_id, include_disabled_entities=True
                )
            ):
                if hasattr(device, "config_entry_id"):
                    if device.config_entry_id == entry.entry_id:
                        devices.async_remove_device(device_id)
                elif device.config_entries == {entry.entry_id}:
                    devices.async_remove_device(device_id)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    casa_api: CasambiApi = hass.data[DOMAIN][entry.entry_id]
    await casa_api.disconnect()

    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id)

    return unload_ok


def get_cache_dir(hass: HomeAssistant) -> Path:
    """Return the cache dir that should be used by CasambiBt."""
    conf_path = Path(hass.config.config_dir)
    return conf_path / ".storage" / DOMAIN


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
            with path.open("rb") as cache:
                scenes = json.load(cache)["network"]["scenes"]
            return {
                str(scene["sceneID"])
                for scene in scenes
                if scene.get("hidden") in (True, 1)
            }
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

        self.hub_device_id: str | None = None
        self.hass = hass
        self.conf_entry = conf_entry
        self.selection = ImportSelection()
        self.hidden_scenes: set[str] = set()
        self.connection_signal = f"{DOMAIN}_{conf_entry.entry_id}_connection"
        self.address = address
        self.password = password
        self.casa: Casambi = Casambi(get_async_client(hass), get_cache_dir(hass))

        self._callback_map: dict[int, list[Callable[[Unit], None]]] = {}
        self._cancel_bluetooth_callback: Callable[[], None] | None = None
        self._reconnect_lock = asyncio.Lock()
        self._first_disconnect = True

    def _register_bluetooth_callback(self) -> None:
        self._cancel_bluetooth_callback = bluetooth.async_register_callback(
            self.hass,
            self._bluetooth_callback,
            {"address": self.address, "connectable": True},
            bluetooth.BluetoothScanningMode.ACTIVE,
        )

    async def connect(self) -> None:
        """Connect to the Casmabi network."""
        try:
            device = bluetooth.async_ble_device_from_address(
                self.hass, self.address, connectable=True
            )
            if not device:
                raise NetworkNotFoundError  # noqa: TRY301

            if self._cancel_bluetooth_callback is None:
                self.casa.registerDisconnectCallback(self._casa_disconnect)
                self.casa.registerUnitChangedHandler(self._unit_changed_handler)

            await self.casa.connect(device, self.password)
            self.hidden_scenes = await get_hidden_scenes(
                self.hass, device.address, self.casa.networkId
            )
            self._first_disconnect = True
        except BluetoothError as err:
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

        # Only register bluetooth callback after connection.
        # Otherwise we get an immediate callback and attempt two connections at once.
        if not self._cancel_bluetooth_callback:
            self._register_bluetooth_callback()
        async_dispatcher_send(self.hass, self.connection_signal)

    @property
    def available(self) -> bool:
        """Return True if the controller is available."""
        return self.casa.connected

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
        """Disconnects from the controller and disables automatic reconnect."""
        async with self._reconnect_lock:
            if self._cancel_bluetooth_callback is not None:
                self._cancel_bluetooth_callback()
                self._cancel_bluetooth_callback = None

            # This needs to happen before we disconnect.
            # We don't want to be informed about disconnects initiated by us.
            self.casa.unregisterDisconnectCallback(self._casa_disconnect)

            try:
                await self.casa.disconnect()
            except Exception:
                _LOGGER.exception("Error during disconnect.")
            self.casa.unregisterUnitChangedHandler(self._unit_changed_handler)

    @callback
    def _casa_disconnect(self) -> None:
        async_dispatcher_send(self.hass, self.connection_signal)
        if self._first_disconnect:
            self._first_disconnect = False
            self.conf_entry.async_create_background_task(
                self.hass, self._delayed_reconnect(), "Delayed reconnect"
            )

    async def _delayed_reconnect(self) -> None:
        await asyncio.sleep(30)

        async with self._reconnect_lock:
            if self.casa.connected:
                return

        _LOGGER.debug("Starting delayed reconnect.")
        device = bluetooth.async_ble_device_from_address(self.hass, self.address)
        if device is not None:
            try:
                await self.try_reconnect()
            except Exception:
                _LOGGER.exception("Error during reconnect. This is not unusual.")
        else:
            _LOGGER.debug("Skipping reconnect. HA reports device not present.")

    async def try_reconnect(self) -> None:
        """Attemtps to reconnect to the Casambi network. Disconnects first to ensure a consitent state."""
        if self._reconnect_lock.locked():
            return

        # Use locking to ensure that only one reconnect can happen at a time.
        # Not sure if this is necessary.
        await self._reconnect_lock.acquire()

        try:
            try:
                await self.casa.disconnect()
            # HACK: This is a workaround for https://github.com/lkempf/casambi-bt-hass/issues/26
            # We don't actually need to disconnect except to clean up so this should be ok to ignore.
            except AttributeError:
                _LOGGER.debug("Unexpected failure during disconnect.")
            await self.connect()
        finally:
            self._reconnect_lock.release()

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
        if unit.deviceId not in self._callback_map:
            return
        for c in self._callback_map[unit.deviceId]:
            c(unit)

    @callback
    def _bluetooth_callback(
        self,
        service_info: bluetooth.BluetoothServiceInfoBleak,
        _change: bluetooth.BluetoothChange,
    ) -> None:
        if not self.casa.connected and service_info.connectable:
            self.conf_entry.async_create_background_task(
                self.hass, self.try_reconnect(), "Reconnect"
            )
