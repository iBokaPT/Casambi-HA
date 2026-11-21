"""Exercise import options, the entity registry and scene commands without BLE."""

from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from CasambiBt import (
    Casambi,
    Group,
    Scene,
    Unit,
    UnitControl,
    UnitControlType,
    UnitType,
)
import pytest

from custom_components import casambi_bt_select
from custom_components.casambi_bt_select import (
    CasambiApi,
    binary_sensor,
    config_flow,
    light,
    number,
    scene,
)
from custom_components.casambi_bt_select.const import DOMAIN
from custom_components.casambi_bt_select.selection import ImportSelection
from homeassistant import config_entries, loader
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er


def make_entry(groups=True, options=None, entry_id=None):
    """Build a legacy-format config entry with optional import preferences."""
    return ConfigEntry(
        domain=DOMAIN,
        entry_id=entry_id,
        data={"import_groups": groups, "address": "addr", "password": "pw"},
        options=options,
        unique_id="addr",
        title="Test network",
        source="user",
        version=1,
        minor_version=1,
        discovery_keys=MappingProxyType({}),
        subentries_data=None,
    )


def test_defaults_and_catalog_changes():
    """Keep absent choices and leave newly discovered objects unchecked."""
    selection = ImportSelection()
    assert "new" not in selection.groups
    assert selection.scene_domain("new") is None
    selection.update(
        {"a", "b"},
        {"b"},
        {"1", "2"},
        {"2"},
        {"3": ["as_light"], "4": ["import", "as_light"]},
    )
    selection.update({"b"}, {"b"}, {"1"}, set(), {"5": ["import"]})
    saved = selection.options({"other": 1})
    assert saved["other"] == 1
    restored = ImportSelection.from_options(saved)
    assert restored.groups == {"2"}
    assert restored.scene_domain("3") is None
    assert restored.scene_domain("4") == "light"
    assert restored.scene_domain("5") == "scene"
    assert restored.units == {"b"}


def catalog():
    """Provide real Casambi objects including identically named scenes."""
    controls = [
        UnitControl(kind, 0, 8, 0, False)
        for kind in (UnitControlType.DIMMER, UnitControlType.VERTICAL)
    ]
    lamp = Unit(
        1,
        1,
        "my-uuid",
        "addr",
        "Desk",
        "1",
        UnitType(1, "model", "maker", "", 2, controls),
    )
    return SimpleNamespace(
        units=[lamp],
        groups=[Group(1, "Office", [lamp])],
        scenes=[Scene(1, "Evening"), Scene(2, "Evening")],
        connected=True,
        networkId="net",
        networkName="Test",
    )


async def setup_platforms(hass, entry):
    """Collect exactly the entities HA receives from the actual platforms."""
    entities = {}
    for platform in (binary_sensor, light, number, scene):
        added = []
        await platform.async_setup_entry(hass, entry, added.extend)
        for entity in added:
            key = (platform.__name__.split(".")[-1], entity.unique_id)
            assert key not in entities
            entities[key] = entity
    return entities


@pytest.mark.asyncio
async def test_upgrade_options_reload_and_registry(tmp_path):
    """Round-trip both domains and preserve an unchanged custom entity ID."""
    hass = HomeAssistant(str(tmp_path))
    network = catalog()
    entry = make_entry()
    hass.config_entries = Mock()
    hass.config_entries.async_wait_initialized = AsyncMock()
    dr.async_setup(hass)
    await dr.async_load(hass, load_empty=True)
    await er.async_load(hass, load_empty=True)
    registry = er.async_get(hass)

    async def load(entry):
        hass.config_entries.async_get_known_entry.return_value = entry
        hass.config_entries.async_get_entry.return_value = entry
        hass.config_entries.async_forward_entry_setups = AsyncMock()
        with (
            patch.object(casambi_bt_select, "Casambi", return_value=network),
            patch.object(casambi_bt_select, "get_async_client"),
            patch.object(CasambiApi, "connect", new_callable=AsyncMock),
        ):
            assert await casambi_bt_select.async_setup_entry(hass, entry)
        current = await setup_platforms(hass, entry)
        for domain, uid in current:
            registry.async_get_or_create(domain, DOMAIN, uid, config_entry=entry)
        return current

    async def options(entry, input_data):
        flow = config_flow.ConfigFlow.async_get_options_flow(entry)
        flow.hass = hass
        flow.handler = entry.entry_id
        first = await flow.async_step_init()
        schema = first["data_schema"]
        defaults = {
            str(key): key.description["suggested_value"] for key in schema.schema
        }
        result = await flow.async_step_init(schema({**defaults, **input_data}))
        return flow, result, defaults

    # Simulate the registry left by 0.1.0 before installing the update.
    existing = {
        ("light", "net-unit-my-uuid-light"),
        ("number", "net-unit-my-uuid-vertical"),
        ("light", "net-group-1"),
        ("number", "net-group-1"),
        ("scene", "net-scene-1"),
        ("scene", "net-scene-2"),
        ("binary_sensor", "net-status"),
    }
    for domain, uid in existing:
        registry.async_get_or_create(domain, DOMAIN, uid, config_entry=entry)
    assert set(await load(entry)) == existing
    # A saved 0.1.1 selection uses exclusions. Recover its surviving registry
    # IDs and explicit scene type without opting into later catalog additions.
    legacy = make_entry(
        False,
        {
            "excluded_units": ["my-uuid"],
            "group_exceptions": ["1"],
            "excluded_scenes": ["1"],
            "scene_lights": ["2"],
        },
        entry.entry_id,
    )
    recovered = ImportSelection.from_entry(hass, legacy, network.networkId)
    assert recovered.units == set()
    assert recovered.groups == {"1"}
    assert recovered.scenes == {"2"}
    assert recovered.scene_domain("2") == "light"
    assert recovered.scene_domain("3") is None
    original_id = registry.async_get_entity_id("scene", DOMAIN, "net-scene-2")
    registry.async_update_entity(original_id, new_entity_id="scene.custom_evening")
    changed_id = registry.async_get_entity_id("scene", DOMAIN, "net-scene-1")
    # With no saved decisions the review starts blank, but the old rows
    # still work until the user submits the removal confirmation.
    _, clear_warning, _ = await options(entry, {})
    assert clear_warning["step_id"] == "confirm"
    assert len(er.async_entries_for_config_entry(registry, entry.entry_id)) == len(
        existing
    )

    foreign_entry = make_entry()
    foreign = registry.async_get_or_create(
        "scene", DOMAIN, "foreign-scene-1", config_entry=foreign_entry
    )
    status = registry.async_get_or_create(
        "binary_sensor", DOMAIN, "net-status", config_entry=entry
    )
    flow, warning, defaults = await options(
        entry, {"Evening (1)": ["import", "as_light"], "Evening (2)": ["import"]}
    )
    assert defaults == {
        "units": [],
        "groups": [],
        "Evening (1)": [],
        "Evening (2)": [],
    }
    assert warning["step_id"] == "confirm"
    assert changed_id in warning["description_placeholders"]["entities"]
    assert "scene.custom_evening" not in warning["description_placeholders"]["entities"]
    assert registry.async_get(changed_id) is not None
    network.connected = False
    assert (await flow.async_step_confirm({}))["reason"] == "network_unavailable"
    network.connected = True
    saved = await flow.async_step_confirm({})
    entry = make_entry(options=saved["data"], entry_id=entry.entry_id)
    expected = {("light", "net-scene-1"), ("scene", "net-scene-2")}
    assert set(await load(entry)) == expected
    assert set(await load(entry)) == expected
    assert registry.async_get(changed_id) is None
    assert len(er.async_entries_for_config_entry(registry, entry.entry_id)) == 2
    assert registry.async_get(status.entity_id) is None
    assert registry.async_get(foreign.entity_id) is foreign
    assert registry.async_get("scene.custom_evening").unique_id == "net-scene-2"

    flow, warning, defaults = await options(entry, {"Evening (1)": ["import"]})
    assert defaults["Evening (1)"] == ["import", "as_light"]
    assert warning["step_id"] == "confirm"
    saved = await flow.async_step_confirm({})
    entry = make_entry(options=saved["data"], entry_id=entry.entry_id)
    assert set(await load(entry)) == {
        ("scene", "net-scene-1"),
        ("scene", "net-scene-2"),
    }
    assert registry.async_get_entity_id("light", DOMAIN, "net-scene-1") is None

    network.scenes.pop()
    network.scenes.append(Scene(3, "New"))
    assert set(await load(entry)) == {
        ("scene", "net-scene-1"),
    }
    network.scenes.append(Scene(2, "Renamed"))
    await load(entry)
    assert (
        registry.async_get_entity_id("scene", DOMAIN, "net-scene-2")
        == "scene.custom_evening"
    )

    # Applying an empty selection must also remove the legacy diagnostic entity
    # and must not import anything on subsequent reloads.
    flow, warning, _ = await options(entry, {"Evening (1)": [], "Renamed (2)": []})
    assert warning["step_id"] == "confirm"
    saved = await flow.async_step_confirm({})
    entry = make_entry(options=saved["data"], entry_id=entry.entry_id)
    assert await load(entry) == {}
    assert await load(entry) == {}
    assert not er.async_entries_for_config_entry(registry, entry.entry_id)

    # Only a selected group (and its vertical control) appears, even when its
    # member luminaire is unchecked. Newly discovered IDs stay unselected.
    _, saved, _ = await options(entry, {"groups": ["1"]})
    entry = make_entry(options=saved["data"], entry_id=entry.entry_id)
    network.groups.append(Group(2, "New group", network.units))
    assert set(await load(entry)) == {
        ("light", "net-group-1"),
        ("number", "net-group-1"),
    }
    _, saved, defaults = await options(entry, {"units": ["my-uuid"]})
    assert defaults["groups"] == ["1"]
    entry = make_entry(options=saved["data"], entry_id=entry.entry_id)
    assert set(await load(entry)) == {
        ("light", "net-unit-my-uuid-light"),
        ("number", "net-unit-my-uuid-vertical"),
        ("light", "net-group-1"),
        ("number", "net-group-1"),
    }


@pytest.mark.asyncio
async def test_scene_light_commands_and_state():
    """Exercise the pinned BLE library down to the scene target and level byte."""
    casa = Casambi(Mock(), None)
    client = AsyncMock()
    with (
        patch.object(casa, "_casaClient", client),
        patch.object(casa, "_opContext") as context,
    ):
        context.prepareOperation.side_effect = lambda _opcode, address, payload: (
            address,
            payload,
        )
        lamp = light.CasambiSceneLight(SimpleNamespace(casa=casa), Scene(7, "Evening"))
        with patch.object(lamp, "async_write_ha_state"):
            assert lamp.is_on is None
            assert lamp.brightness is None
            assert lamp.assumed_state
            await lamp.async_turn_on()
            assert lamp.is_on
            assert lamp.brightness == 255
            await lamp.async_turn_on(brightness=73)
            assert lamp.brightness == 73
            client.send.side_effect = RuntimeError("BLE failed")
            with pytest.raises(RuntimeError, match="BLE failed"):
                await lamp.async_turn_off()
            assert lamp.brightness == 73
            client.send.side_effect = None
            await lamp.async_turn_off()
            assert lamp.is_on is False
            assert lamp.brightness == 0
            assert [call.args[0] for call in client.send.await_args_list] == [
                (0x0704, bytes([level])) for level in (255, 73, 0, 0)
            ]
            lamp._connection_changed()  # noqa: SLF001
            assert lamp.is_on is None
            assert lamp.brightness is None


@pytest.mark.asyncio
@pytest.mark.parametrize("discovered", [False, True])
@pytest.mark.parametrize(
    "flags", [[], ["as_light"], ["import"], ["import", "as_light"]]
)
async def test_standalone_loader_and_config_flow(tmp_path, discovered, flags):
    """Load Select by its own domain and create a fresh entry through its form."""
    hass = HomeAssistant(str(tmp_path))
    loader.async_setup(hass)
    integration = await loader.async_get_integration(hass, "casambi_bt_select")
    assert integration.name == "Casambi Bluetooth Select"
    assert integration.domain == DOMAIN
    assert integration.is_built_in is False
    assert (
        casambi_bt_select.get_cache_dir(hass)
        == tmp_path / ".storage" / integration.domain
    )
    flow_class = config_entries.HANDLERS[DOMAIN]
    flow = flow_class()
    flow.hass = hass
    flow.handler = DOMAIN
    flow.context = {"source": "user"}
    hass.config_entries = config_entries.ConfigEntries(hass, {})
    await hass.config_entries.async_initialize()
    address = "AA:BB:CC:DD:EE:FF"
    credentials = {"address": address, "password": "pw"}
    network = catalog()
    network.connect = AsyncMock()
    network.disconnect = AsyncMock()
    network.invalidateCache = AsyncMock()
    device = SimpleNamespace(
        address=address, name="Mock", source="test", connectable=True, advertisement={}
    )
    with (
        patch.object(config_flow, "async_scanner_count", return_value=1),
        patch.object(config_flow, "async_ble_device_from_address", return_value=device),
        patch.object(config_flow, "get_async_client"),
        patch.object(config_flow, "Casambi", return_value=network),
    ):
        form = (
            await flow.async_step_bluetooth(device)
            if discovered
            else await flow.async_step_user()
        )
        assert set(form["data_schema"].schema) == {"address", "password"}
        selection = await flow.async_step_user(form["data_schema"](credentials))
    assert selection["type"] == "form"
    assert selection["step_id"] == "select_objects"
    assert hass.config_entries.async_entries(DOMAIN) == []
    network.disconnect.assert_awaited_once()
    schema = selection["data_schema"]
    assert {str(key): key.description["suggested_value"] for key in schema.schema} == {
        "units": [],
        "groups": [],
        "Evening (1)": [],
        "Evening (2)": [],
    }
    result = await flow.async_step_select_objects(
        schema({"Evening (1)": flags} if flags else {})
    )
    assert result["type"] == "create_entry"
    assert result["handler"] == DOMAIN
    assert result["data"] == credentials
    assert result["options"] == {
        "selected_units": [],
        "selected_groups": [],
        "selected_scenes": ["1"] if "import" in flags else [],
        "scene_lights": ["1"] if "as_light" in flags else [],
    }
    entry = make_entry(options=result["options"])
    with (
        patch.object(casambi_bt_select, "Casambi", return_value=network),
        patch.object(casambi_bt_select, "get_async_client"),
    ):
        api = CasambiApi(hass, entry, address, "pw")
    api.selection = ImportSelection.from_entry(hass, entry, network.networkId)
    hass.data[DOMAIN] = {entry.entry_id: api}
    emitted = await setup_platforms(hass, entry)
    if "import" in flags:
        domain = "light" if "as_light" in flags else "scene"
        assert set(emitted) == {(domain, "net-scene-1")}
    else:
        assert emitted == {}
