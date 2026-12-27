"""Config flow for Casambi Bluetooth Select integration."""

from __future__ import annotations

from collections.abc import Mapping
import logging
import re
from typing import Any

from CasambiBt import Casambi, UnitControlType
from CasambiBt._network import Network
from CasambiBt.errors import AuthenticationError, CasambiBtError, NetworkNotFoundError
from httpx import HTTPError, HTTPStatusError, RequestError, codes
import voluptuous as vol

from homeassistant import config_entries
from homeassistant.components.bluetooth import (
    async_ble_device_from_address,
    async_scanner_count,
)
from homeassistant.components.bluetooth.models import BluetoothServiceInfoBleak
from homeassistant.const import CONF_ADDRESS, CONF_PASSWORD
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.exceptions import HomeAssistantError
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.httpx_client import get_async_client
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)
from homeassistant.helpers.translation import async_get_translations

from . import CasambiApi, get_cache_dir, get_hidden_scenes
from .const import CASA_LIGHT_CTRL_TYPES, DOMAIN
from .selection import ImportSelection
from .web import async_register_ui

_LOGGER = logging.getLogger(__name__)

USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_ADDRESS): cv.string,
        vol.Required(CONF_PASSWORD): cv.string,
    }
)

REAUTH_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_PASSWORD): cv.string,
    }
)


class ImportForm:
    """Snapshot of the objects displayed during setup or in options."""

    def __init__(self, casa: Casambi | Network, hidden_scenes: set[str]) -> None:
        """Copy IDs and names while the network is connected."""
        controls = {*CASA_LIGHT_CTRL_TYPES, UnitControlType.VERTICAL}
        self.units = {
            u.uuid: u.name
            for u in casa.units
            if any(c.type in controls for c in u.unitType.controls)
        }
        self.groups = {str(g.groudId): g.name for g in casa.groups}
        self.hidden_scenes = hidden_scenes
        self.scene_fields = {
            f"{s.name} ({s.sceneId})": str(s.sceneId)
            for s in sorted(casa.scenes, key=lambda s: (s.name.casefold(), s.sceneId))
            if str(s.sceneId) not in hidden_scenes
        }


class ImportSteps:
    """Edit a private draft shared by the setup and options menus."""

    form: ImportForm
    pending: ImportSelection
    menu_category = "config"

    async def async_step_select_objects(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Return to the menu without committing any changes."""
        # Sending label values keeps the four choices readable even when an
        # open browser still has translations from before the menu existed.
        labels = await async_get_translations(
            self.hass, self.hass.config.language, self.menu_category, {DOMAIN}
        )
        prefix = (
            f"component.{DOMAIN}.{self.menu_category}.step.select_objects.menu_options."
        )
        fallback = {
            "units": "Luminaires",
            "groups": "Groups",
            "scenes": "Scenes",
        }
        if self.menu_category == "options":
            fallback["refresh_catalog"] = "Refresh device list"
        fallback["apply"] = "Apply selection"
        return self.async_show_menu(
            step_id="select_objects",
            menu_options={
                key: labels.get(prefix + key) or name for key, name in fallback.items()
            },
        )

    async def _checkbox_step(
        self,
        key: str,
        names: dict[str, str],
        selected: set[str],
        user_input: dict[str, Any] | None,
    ) -> FlowResult:
        if user_input is not None:
            selected.difference_update(names)
            selected.update(set(user_input.get(key, [])) & names.keys())
            return await self.async_step_select_objects()
        schema = {}
        if names:
            schema[
                vol.Optional(
                    key,
                    description={"suggested_value": sorted(selected & names.keys())},
                )
            ] = SelectSelector(
                SelectSelectorConfig(
                    options=[
                        {
                            "value": uid,
                            "label": name if key == "units" else f"{name} ({uid})",
                        }
                        for uid, name in names.items()
                    ],
                    multiple=True,
                    mode=SelectSelectorMode.LIST,
                    sort=True,
                )
            )
        return self.async_show_form(step_id=key, data_schema=vol.Schema(schema))

    async def async_step_units(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Choose luminaires."""
        return await self._checkbox_step(
            "units", self.form.units, self.pending.units, user_input
        )

    async def async_step_groups(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Choose groups independently of their member luminaires."""
        return await self._checkbox_step(
            "groups", self.form.groups, self.pending.groups, user_input
        )

    async def async_step_scenes(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Offer one mutually exclusive mode per visible scene."""
        if user_input is not None:
            for field, uid in self.form.scene_fields.items():
                self.pending.set_scene_mode(uid, user_input[field])
            return await self.async_step_select_objects()
        labels = await async_get_translations(
            self.hass, self.hass.config.language, "selector", {DOMAIN}
        )
        prefix = f"component.{DOMAIN}.selector.scene_mode.options."
        choices = [
            {"value": value, "label": labels.get(prefix + value) or fallback}
            for value, fallback in (
                ("skip", "Do not import"),
                ("scene", "Scene"),
                ("light", "Dimmable light"),
            )
        ]
        schema = {}
        for field, uid in self.form.scene_fields.items():
            mode = self.pending.scene_domain(uid) or "skip"
            schema[vol.Required(field, default=mode)] = SelectSelector(
                SelectSelectorConfig(
                    options=choices,
                    translation_key="scene_mode",
                    mode=SelectSelectorMode.DROPDOWN,
                )
            )
        return self.async_show_form(step_id="scenes", data_schema=vol.Schema(schema))


async def _validate_input(
    hass: HomeAssistant, data: dict[str, Any]
) -> tuple[str, ImportForm]:
    """Authenticate and snapshot the catalog before releasing the BLE connection."""
    client = get_async_client(hass)
    casa = Casambi(client, get_cache_dir(hass))
    bt_device = async_ble_device_from_address(
        hass, data[CONF_ADDRESS], connectable=True
    )

    if not bt_device:
        raise NetworkNotFoundError

    await casa.invalidateCache(bt_device.address)
    await casa.connect(bt_device, data[CONF_PASSWORD])

    try:
        hidden = await get_hidden_scenes(hass, bt_device.address, casa.networkId)
        return casa.networkName, ImportForm(casa, hidden)
    finally:
        await casa.disconnect()


class ConfigFlow(ImportSteps, config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Casambi Bluetooth Select."""

    discovery_info: BluetoothServiceInfoBleak | None = None

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(
        _config_entry: config_entries.ConfigEntry,
    ) -> CasambiOptionsFlow:
        """Open the object selection for an existing Casambi network."""
        return CasambiOptionsFlow()

    async def async_step_apply(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Create the entry only after the explicit Apply menu action."""
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title=self.network_name,
            data=self.credentials,
            options=self.pending.options({}),
        )

    async def async_step_bluetooth_error(
        self, _user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle bluetooth errors.

        The config flow can't proceed if there is a bluetooth error so this is the last step.
        """
        return self.async_abort(reason="bluetooth_error")

    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> FlowResult:
        """Handle bluetooth discovery."""
        self.discovery_info = discovery_info

        if not discovery_info.connectable:
            return self.async_abort(reason="Unsuitable discovery.")

        await self.async_set_unique_id(discovery_info.address)
        self._abort_if_unique_id_configured()

        _LOGGER.debug(
            "Discovery: [%s] %s from %s. Advertisement: %s.",
            discovery_info.address,
            discovery_info.name,
            discovery_info.source,
            discovery_info.advertisement,
        )

        return await self.async_step_user()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle entry of network information and attempt to connect."""

        await async_register_ui(self.hass)
        suggested_input = {}
        if self.discovery_info:
            suggested_input[CONF_ADDRESS] = self.discovery_info.address

        if async_scanner_count(self.hass, connectable=True) < 1:
            return self.async_show_form(step_id="bluetooth_error")

        if user_input:
            errors = {}

            address = format_mac(user_input[CONF_ADDRESS].strip()).upper()

            if re.fullmatch(r"[0-9A-F]{2}(?::[0-9A-F]{2}){5}", address):
                credentials = {**user_input, CONF_ADDRESS: address}
                await self.async_set_unique_id(address)
                self._abort_if_unique_id_configured()
                try:
                    self.network_name, self.form = await _validate_input(
                        self.hass, credentials
                    )
                except NetworkNotFoundError:
                    errors["base"] = "cannot_connect"
                except AuthenticationError:
                    errors["base"] = "invalid_auth"
                except Exception:  # pylint: disable=broad-except
                    _LOGGER.exception("Unexpected exception")
                    errors["base"] = "unknown"
                else:
                    self.credentials = credentials
                    self.pending = ImportSelection()
                    return await self.async_step_select_objects()
            else:
                errors["base"] = "invalid_address"

            return self.async_show_form(
                step_id="user",
                data_schema=self.add_suggested_values_to_schema(
                    USER_SCHEMA, user_input
                ),
                errors=errors,
            )

        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                USER_SCHEMA, suggested_input
            ),
        )

    async def async_step_reauth(self, _entry_data: Mapping[str, Any]) -> FlowResult:
        """Handle re-authentication with Casambi."""
        await async_register_ui(self.hass)
        self.entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Confirm re-authentication with Casambi."""
        errors: dict[str, str] = {}
        assert self.entry is not None

        if user_input:
            data = {
                **self.entry.data,
                **user_input,
            }

            try:
                await _validate_input(self.hass, data)
            except NetworkNotFoundError:
                errors["base"] = "cannot_connect"
            except AuthenticationError:
                errors["base"] = "invalid_auth"
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Unexpected exception")
                errors["base"] = "unknown"
            else:
                self.hass.config_entries.async_update_entry(
                    self.entry,
                    data=data,
                )
                await self.hass.config_entries.async_reload(self.entry.entry_id)
                return self.async_abort(reason="reauth_successful")

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=self.add_suggested_values_to_schema(
                REAUTH_SCHEMA, self.entry.data
            ),
            errors=errors,
        )


class CasambiOptionsFlow(ImportSteps, config_entries.OptionsFlowWithReload):
    """Select objects from one snapshot of the connected network."""

    menu_category = "options"

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Show import choices and preview registry removals before saving."""
        entry = self.config_entry
        api: CasambiApi | None = self.hass.data.get(DOMAIN, {}).get(entry.entry_id)
        if api is None or not api.available:
            return self.async_abort(reason="network_unavailable")

        # Older entries with no saved choices imported everything automatically.
        # Start their first selection empty; removals still require confirmation.
        self.pending = (
            ImportSelection.from_entry(self.hass, entry, api.casa.networkId)
            if entry.options
            else ImportSelection()
        )
        self.original = dict(entry.options)
        self.network_id = api.casa.networkId
        self._use_catalog(api)
        return await self.async_step_select_objects()

    def _use_catalog(self, api: CasambiApi) -> None:
        self.catalog, hidden_scenes = api.catalog
        self.form = ImportForm(self.catalog, hidden_scenes)
        # Previously imported scenes that became hidden are included in the
        # normal removal preview. Opening the menu never removes registry rows.
        self.pending.scenes.difference_update(self.form.hidden_scenes)
        self.pending.scene_lights.intersection_update(self.pending.scenes)

    def _selection_is_current(self, api: CasambiApi) -> bool:
        catalog, hidden_scenes = api.catalog
        return (
            api.casa.networkId == self.network_id
            and self.config_entry.options == self.original
            and catalog is self.catalog
            and hidden_scenes == self.form.hidden_scenes
        )

    async def async_step_refresh_catalog(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Refresh from Casambi and open the updated luminaire list."""
        if user_input is not None:
            return await self.async_step_select_objects()
        entry = self.config_entry
        api: CasambiApi | None = self.hass.data.get(DOMAIN, {}).get(entry.entry_id)
        if api is None or not api.available:
            return self.async_abort(reason="network_unavailable")
        if not self._selection_is_current(api):
            return self.async_abort(reason="selection_changed")

        try:
            await api.async_refresh_catalog()
        except (
            CasambiBtError,
            HTTPError,
            HomeAssistantError,
            OSError,
            ValueError,
            KeyError,
            TypeError,
        ) as err:
            status = (
                err.response.status_code if isinstance(err, HTTPStatusError) else None
            )
            if isinstance(err, AuthenticationError):
                # The pinned library includes the HTTP code before the response body.
                login_status = re.match(r"Login failed: (\d{3})\b", str(err))
                if login_status:
                    status = int(login_status[1])
            _LOGGER.warning(
                "Could not refresh the Casambi catalog (%s%s)",
                type(err).__name__,
                f", HTTP {status}" if status is not None else "",
            )
            if status in (codes.UNAUTHORIZED, codes.FORBIDDEN, codes.GONE) or (
                isinstance(err, AuthenticationError) and status is None
            ):
                reason = "catalog_auth"
            elif isinstance(err, RequestError):
                reason = "catalog_offline"
            elif status is not None:
                reason = "catalog_service"
            else:
                reason = "catalog_data"
            return self.async_show_form(
                step_id="refresh_catalog",
                data_schema=vol.Schema({}),
                errors={"base": reason},
            )

        if (
            self.hass.data.get(DOMAIN, {}).get(entry.entry_id) is not api
            or entry.options != self.original
        ):
            return self.async_abort(reason="selection_changed")
        self._use_catalog(api)
        return await self.async_step_units()

    async def async_step_apply(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Preview removals, then commit the entire draft at once."""
        entry = self.config_entry
        api = self.hass.data.get(DOMAIN, {}).get(entry.entry_id)
        if api is None or not api.available:
            return self.async_abort(reason="network_unavailable")
        if not self._selection_is_current(api):
            return self.async_abort(reason="selection_changed")
        self.affected = self.pending.obsolete_entities(
            self.hass, entry, self.network_id
        )
        if self.affected:
            return await self.async_step_confirm()
        return self.async_create_entry(
            title="", data=self.pending.options(self.original)
        )

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Wait for explicit confirmation before removing registry entries."""
        if user_input is not None:
            entry = self.config_entry
            api = self.hass.data.get(DOMAIN, {}).get(entry.entry_id)
            if api is None or not api.available:
                return self.async_abort(reason="network_unavailable")
            if (
                not self._selection_is_current(api)
                or self.pending.obsolete_entities(self.hass, entry, self.network_id)
                != self.affected
            ):
                return self.async_abort(reason="selection_changed")
            return self.async_create_entry(
                title="", data=self.pending.options(self.original)
            )
        return self.async_show_form(
            step_id="confirm",
            data_schema=vol.Schema({}),
            description_placeholders={
                "entities": "\n".join(f"- `{e}`" for e in self.affected)
            },
            last_step=True,
        )
