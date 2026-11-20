"""Config flow for Casambi Bluetooth integration."""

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
from .const import CASA_LIGHT_CTRL_TYPES, CONF_IMPORT_GROUPS, DOMAIN
from .selection import ImportSelection

_LOGGER = logging.getLogger(__name__)

USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_ADDRESS): cv.string,
        vol.Required(CONF_PASSWORD): cv.string,
        vol.Required(CONF_IMPORT_GROUPS, default=True): cv.boolean,
    }
)

REAUTH_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_PASSWORD): cv.string,
    }
)


async def _validate_input(hass: HomeAssistant, data: dict[str, Any]) -> dict[str, str]:
    """Validate the user input allows us to connect.

    Data has the keys from STEP_USER_DATA_SCHEMA with values provided by the user.
    """
    client = get_async_client(hass)
    casa = Casambi(client, get_cache_dir(hass))
    bt_device = async_ble_device_from_address(
        hass, data[CONF_ADDRESS], connectable=True
    )

    if not bt_device:
        raise NetworkNotFoundError

    await casa.invalidateCache(bt_device.address)
    await casa.connect(bt_device, data[CONF_PASSWORD])

    network_name = casa.networkName

    # We need to disconnect again because otherwise setup will fail
    await casa.disconnect()

    # Return info that you want to store in the config entry.
    return {"title": network_name, "id": data[CONF_ADDRESS]}


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Casambi Bluetooth."""

    discovery_info: BluetoothServiceInfoBleak | None = None

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(
        _config_entry: config_entries.ConfigEntry,
    ) -> CasambiOptionsFlow:
        """Open the object selection for an existing Casambi network."""
        return CasambiOptionsFlow()

    async def _async_create_casa_entry(
        self, title: str, id: str, data: dict[str, Any]
    ) -> FlowResult:
        existing_entry = await self.async_set_unique_id(id)

        if existing_entry:
            changed = self.hass.config_entries.async_update_entry(
                existing_entry, unique_id=id, title=title, data=data
            )

            if not changed:
                return self.async_abort(reason="already_configured")

            self.hass.async_create_task(
                self.hass.config_entries.async_reload(existing_entry.entry_id)
            )
            return self.async_abort(reason="reauth_successful")

        return self.async_create_entry(title=title, data=data)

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

        return self.async_show_form(step_id="user")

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
                try:
                    info = await _validate_input(self.hass, user_input)
                except NetworkNotFoundError:
                    errors["base"] = "cannot_connect"
                except AuthenticationError:
                    errors["base"] = "invalid_auth"
                except Exception:  # pylint: disable=broad-except
                    _LOGGER.exception("Unexpected exception")
                    errors["base"] = "unknown"
                else:
                    return await self._async_create_casa_entry(
                        info["title"], info["id"], user_input
                    )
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
                await _validate_input(self.hass, user_input)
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

        selection = ImportSelection.from_entry(entry)
        if user_input is not None:
            if api.casa.networkId != self.network_id or entry.options != self.original:
                return self.async_abort(reason="selection_changed")
            selection.update(
                self.unit_ids,
                set(user_input.get("units", [])),
                self.group_ids,
                set(user_input.get("groups", [])),
                {
                    scene_id: user_input.get(field, [])
                    for field, scene_id in self.scene_fields.items()
                },
            )
            if selection == ImportSelection.from_entry(entry):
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
        controls = {*CASA_LIGHT_CTRL_TYPES, UnitControlType.VERTICAL}
        units = {
            u.uuid: u.name
            for u in api.casa.units
            if any(c.type in controls for c in u.unitType.controls)
        }
        groups = {str(g.groudId): g.name for g in api.casa.groups}
        self.unit_ids = set(units)
        self.group_ids = set(groups)
        schema = {}
        for key, names, checked in (
            ("units", units, self.unit_ids - selection.excluded_units),
            ("groups", groups, {g for g in groups if selection.includes_group(g)}),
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

        self.scene_fields = {}
        for scene in sorted(
            api.casa.scenes, key=lambda s: (s.name.casefold(), s.sceneId)
        ):
            scene_id = str(scene.sceneId)
            field = f"{scene.name} ({scene_id})"
            self.scene_fields[field] = scene_id
            flags = []
            if scene_id not in selection.excluded_scenes:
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

        return self.async_show_form(step_id="init", data_schema=vol.Schema(schema))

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
