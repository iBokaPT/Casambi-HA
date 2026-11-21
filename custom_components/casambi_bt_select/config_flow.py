"""Config flow for Casambi Bluetooth Select integration."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

from CasambiBt import Casambi, UnitControlType
from CasambiBt.errors import AuthenticationError, NetworkNotFoundError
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
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.httpx_client import get_async_client
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from . import CasambiApi, get_cache_dir
from .const import CASA_LIGHT_CTRL_TYPES, DOMAIN
from .selection import ImportSelection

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

    def __init__(self, casa: Casambi) -> None:
        """Copy IDs and names while the network is connected."""
        controls = {*CASA_LIGHT_CTRL_TYPES, UnitControlType.VERTICAL}
        self.units = {
            u.uuid: u.name
            for u in casa.units
            if any(c.type in controls for c in u.unitType.controls)
        }
        self.groups = {str(g.groudId): g.name for g in casa.groups}
        self.scene_fields = {
            f"{s.name} ({s.sceneId})": str(s.sceneId)
            for s in sorted(casa.scenes, key=lambda s: (s.name.casefold(), s.sceneId))
        }

    def schema(self, selection: ImportSelection) -> vol.Schema:
        """Build checkboxes using the current import preferences."""
        schema = {}
        for key, names, checked in (
            ("units", self.units, set(self.units) & selection.units),
            (
                "groups",
                self.groups,
                set(self.groups) & selection.groups,
            ),
        ):
            if names:
                schema[
                    vol.Optional(key, description={"suggested_value": sorted(checked)})
                ] = SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            {"value": uid, "label": f"{name} ({uid})"}
                            for uid, name in names.items()
                        ],
                        multiple=True,
                        mode=SelectSelectorMode.LIST,
                        sort=True,
                    )
                )

        for field, scene_id in self.scene_fields.items():
            flags = []
            if scene_id in selection.scenes:
                flags.append("import")
            if scene_id in selection.scene_lights:
                flags.append("as_light")
            schema[vol.Optional(field, description={"suggested_value": flags})] = (
                SelectSelector(
                    SelectSelectorConfig(
                        options=["import", "as_light"],
                        translation_key="scene_flags",
                        multiple=True,
                        mode=SelectSelectorMode.LIST,
                    )
                )
            )

        return vol.Schema(schema)

    def apply(self, selection: ImportSelection, user_input: dict[str, Any]) -> None:
        """Update choices for just the objects shown to the user."""
        selection.update(
            set(self.units),
            set(user_input.get("units", [])),
            set(self.groups),
            set(user_input.get("groups", [])),
            {
                scene_id: user_input.get(field, [])
                for field, scene_id in self.scene_fields.items()
            },
        )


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
        return casa.networkName, ImportForm(casa)
    finally:
        await casa.disconnect()


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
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

    async def async_step_select_objects(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Create the config entry only after the user submits import choices."""
        selection = ImportSelection()
        if user_input is None:
            return self.async_show_form(
                step_id="select_objects",
                data_schema=self.form.schema(selection),
                last_step=True,
            )
        self._abort_if_unique_id_configured()
        self.form.apply(selection, user_input)
        return self.async_create_entry(
            title=self.network_name,
            data=self.credentials,
            options=selection.options({}),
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

        suggested_input = {}
        if self.discovery_info:
            suggested_input[CONF_ADDRESS] = self.discovery_info.address

        if async_scanner_count(self.hass, connectable=True) < 1:
            return self.async_show_form(step_id="bluetooth_error")

        if user_input:
            errors = {}

            user_input[CONF_ADDRESS] = format_mac(user_input[CONF_ADDRESS]).upper()

            if len(user_input[CONF_ADDRESS]) == 17:
                await self.async_set_unique_id(user_input[CONF_ADDRESS])
                self._abort_if_unique_id_configured()
                try:
                    self.network_name, self.form = await _validate_input(
                        self.hass, user_input
                    )
                except NetworkNotFoundError:
                    errors["base"] = "cannot_connect"
                except AuthenticationError:
                    errors["base"] = "invalid_auth"
                except Exception:  # pylint: disable=broad-except
                    _LOGGER.exception("Unexpected exception")
                    errors["base"] = "unknown"
                else:
                    self.credentials = dict(user_input)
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


class CasambiOptionsFlow(config_entries.OptionsFlowWithReload):
    """Select objects from one snapshot of the connected network."""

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
        selection = (
            ImportSelection.from_entry(self.hass, entry, api.casa.networkId)
            if entry.options
            else ImportSelection()
        )
        if user_input is not None:
            if api.casa.networkId != self.network_id or entry.options != self.original:
                return self.async_abort(reason="selection_changed")
            self.form.apply(selection, user_input)
            if "selected_units" in entry.options and selection == api.selection:
                return self.async_create_entry(title="", data=dict(entry.options))
            self.pending = selection
            self.affected = selection.obsolete_entities(
                self.hass, entry, self.network_id
            )
            if self.affected:
                return await self.async_step_confirm()
            return self.async_create_entry(
                title="", data=self.pending.options(self.original)
            )

        self.original = dict(entry.options)
        self.network_id = api.casa.networkId
        self.form = ImportForm(api.casa)
        return self.async_show_form(
            step_id="init", data_schema=self.form.schema(selection)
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
                entry.options != self.original
                or api.casa.networkId != self.network_id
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
