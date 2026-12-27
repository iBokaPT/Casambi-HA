"""Exercise import options, the entity registry and scene commands without BLE."""

from datetime import UTC, datetime, timedelta
from io import BytesIO
import json
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiohttp.test_utils import make_mocked_request
from CasambiBt import (
    Casambi,
    Group,
    Scene,
    Unit,
    UnitControl,
    UnitControlType,
    UnitState,
    UnitType,
)
from CasambiBt._cache import Cache
from CasambiBt._network import Network
from httpx import AsyncClient, ConnectError, MockTransport, Response
from PIL import Image
import pytest

from custom_components import casambi_bt_select
from custom_components.casambi_bt_select import (
    CasambiApi,
    binary_sensor,
    config_flow,
    entities,
    light,
    number,
    scene,
)
from custom_components.casambi_bt_select.const import DOMAIN
from custom_components.casambi_bt_select.selection import ImportSelection
from homeassistant import config_entries, loader
from homeassistant.components import frontend
from homeassistant.components.brands import BrandsIntegrationView
from homeassistant.components.http import KEY_AUTHENTICATED, HomeAssistantHTTP
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.http import KEY_ALLOW_CONFIGURED_CORS
from homeassistant.helpers.translation import async_get_translations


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
    selection.groups.add("2")
    selection.units.add("b")
    selection.set_scene_mode("3", "light")
    selection.set_scene_mode("3", "skip")
    selection.set_scene_mode("4", "light")
    selection.set_scene_mode("5", "scene")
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
    loader.async_setup(hass)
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
            patch.object(casambi_bt_select, "CasambiConnection", return_value=network),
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
        assert list(first["menu_options"]) == [
            "units",
            "groups",
            "scenes",
            "refresh_catalog",
            "apply",
        ]
        defaults = {}
        for key in ("scenes", "groups", "units"):
            step = getattr(flow, f"async_step_{key}")
            schema = (await step())["data_schema"]
            if key == "scenes":
                values = schema({})
            else:
                values = {
                    str(k): k.description["suggested_value"] for k in schema.schema
                }
            defaults.update(values)
            values.update({k: v for k, v in input_data.items() if k in schema.schema})
            assert (await step(schema(values)))["type"] == "menu"
        result = await flow.async_step_apply()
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
        entry, {"Evening (1)": "light", "Evening (2)": "scene"}
    )
    assert defaults == {
        "units": [],
        "groups": [],
        "Evening (1)": "skip",
        "Evening (2)": "skip",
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

    flow, warning, defaults = await options(entry, {"Evening (1)": "scene"})
    assert defaults["Evening (1)"] == "light"
    assert warning["step_id"] == "confirm"
    saved = await flow.async_step_confirm({})
    entry = make_entry(options=saved["data"], entry_id=entry.entry_id)
    assert set(await load(entry)) == {
        ("scene", "net-scene-1"),
        ("scene", "net-scene-2"),
    }
    assert registry.async_get_entity_id("light", DOMAIN, "net-scene-1") is None

    # Hiding an imported scene in Casambi omits it from the form, and
    # dropping its existing registry row still needs an explicit confirmation.
    api = hass.data[DOMAIN][entry.entry_id]
    api.hidden_scenes = {"1"}
    hidden_flow, warning, defaults = await options(entry, {})
    assert "Evening (1)" not in defaults
    hidden_id = registry.async_get_entity_id("scene", DOMAIN, "net-scene-1")
    assert hidden_id in warning["description_placeholders"]["entities"]
    assert registry.async_get(hidden_id) is not None
    api.hidden_scenes = set()
    assert (await hidden_flow.async_step_confirm({}))["reason"] == "selection_changed"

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
    flow, warning, _ = await options(
        entry, {"Evening (1)": "skip", "Renamed (2)": "skip"}
    )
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
            assert lamp.is_on is False
            assert lamp.brightness is None
            assert not lamp.assumed_state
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
            with (
                patch.object(
                    lamp,
                    "async_get_last_state",
                    new_callable=AsyncMock,
                    return_value=SimpleNamespace(
                        state="on", attributes={"brightness": 84}
                    ),
                ),
                patch.object(entities, "async_dispatcher_connect"),
            ):
                lamp._api.connection_signal = "test_connection"  # noqa: SLF001
                await lamp.async_added_to_hass()
            assert lamp.is_on and lamp.brightness == 84
            assert len(client.send.await_args_list) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("discovered", [False, True])
@pytest.mark.parametrize("mode", ["skip", "scene", "light"])
async def test_standalone_loader_and_config_flow(tmp_path, discovered, mode):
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
    assert selection["type"] == "menu"
    assert list(selection["menu_options"]) == ["units", "groups", "scenes", "apply"]
    assert hass.config_entries.async_entries(DOMAIN) == []
    network.disconnect.assert_awaited_once()
    schema = (await flow.async_step_scenes())["data_schema"]
    assert schema({}) == {"Evening (1)": "skip", "Evening (2)": "skip"}
    assert (await flow.async_step_scenes(schema({"Evening (1)": mode})))[
        "type"
    ] == "menu"
    assert (await flow.async_step_scenes())["data_schema"]({})["Evening (1)"] == mode
    result = await flow.async_step_apply()
    assert result["type"] == "create_entry"
    assert result["handler"] == DOMAIN
    assert result["data"] == credentials
    assert result["options"] == {
        "selected_units": [],
        "selected_groups": [],
        "selected_scenes": ["1"] if mode != "skip" else [],
        "scene_lights": ["1"] if mode == "light" else [],
    }
    entry = make_entry(options=result["options"])
    with (
        patch.object(casambi_bt_select, "CasambiConnection", return_value=network),
        patch.object(casambi_bt_select, "get_async_client"),
    ):
        api = CasambiApi(hass, entry, address, "pw")
    api.selection = ImportSelection.from_entry(hass, entry, network.networkId)
    hass.data[DOMAIN] = {entry.entry_id: api}
    emitted = await setup_platforms(hass, entry)
    if mode != "skip":
        domain = "light" if mode == "light" else "scene"
        assert set(emitted) == {(domain, "net-scene-1")}
    else:
        assert emitted == {}


@pytest.mark.asyncio
async def test_visibility_from_library_cache(tmp_path):
    """Use only explicit visibility from the matching network cache and scene ID."""
    hass = HomeAssistant(str(tmp_path))
    cache = casambi_bt_select.get_cache_dir(hass) / "aabbccddeeff"
    cache.mkdir(parents=True)
    path = cache / "net.json"
    scenes = [
        {"name": "red", "sceneID": 1, "hidden": False},
        {"name": "red", "sceneID": 2, "hidden": True},
        {"name": "Neon", "sceneID": 3},
    ]
    path.write_text(json.dumps({"network": {"scenes": scenes}}))
    hidden = await casambi_bt_select.get_hidden_scenes(hass, "AA:BB:CC:DD:EE:FF", "net")
    assert hidden == {"2"}
    network = catalog()
    network.scenes = [Scene(s["sceneID"], s["name"]) for s in scenes]
    assert config_flow.ImportForm(network, hidden).scene_fields == {
        "red (1)": "1",
        "Neon (3)": "3",
    }
    with (
        patch.object(casambi_bt_select, "CasambiConnection", return_value=network),
        patch.object(casambi_bt_select, "get_async_client"),
    ):
        api = CasambiApi(hass, make_entry(), "addr", "pw")
    api.hidden_scenes = hidden
    api.selection = ImportSelection(scenes={"1", "2", "3"}, scene_lights={"2", "3"})
    assert [s.sceneId for s in api.get_scenes()] == [1]
    assert [s.sceneId for s in api.get_scenes("light")] == [3]
    path.write_text("{")
    assert (
        await casambi_bt_select.get_hidden_scenes(hass, "AA:BB:CC:DD:EE:FF", "net")
        == set()
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("renew_session", [False, True])
async def test_refresh_catalog_from_options(tmp_path, renew_session):
    """Reuse a cloud session or renew it with the saved password without a prompt."""
    hass = HomeAssistant(str(tmp_path))
    loader.async_setup(hass)
    hass.config_entries = config_entries.ConfigEntries(hass, {})
    await hass.config_entries.async_initialize()
    dr.async_setup(hass)
    await dr.async_load(hass, load_empty=True)
    await er.async_load(hass, load_empty=True)
    entry = make_entry(options={"selected_units": ["my-uuid"]})
    with patch.object(hass.config_entries, "async_setup", return_value=True):
        await hass.config_entries.async_add(entry)

    address = "AA:BB:CC:DD:EE:FF"
    uuid = "aabbccddeeff"
    (tmp_path / ".storage").mkdir(exist_ok=True)
    cache = Cache(casambi_bt_select.get_cache_dir(hass))
    await cache.setUuid(uuid)
    async with cache as folder:
        catalog_file = folder / "net.json"
        await catalog_file.write_text('{"network":{"revision":1}}')
    unit = {
        "type": 1,
        "deviceID": 1,
        "uuid": "my-uuid",
        "address": address,
        "name": "Desk",
        "firmware": 1,
    }
    fresh = {
        "status": "OK",
        "network": {
            "revision": 2,
            "name": "Test",
            "protocolVersion": 1,
            "units": [unit, {**unit, "deviceID": 2, "uuid": "new-uuid", "name": "New"}],
            "grid": {"cells": []},
            "scenes": [{"sceneID": 7, "name": "Hidden", "hidden": True}],
        },
    }
    offline = True
    catalog_current = False
    login_allowed = True
    session_rejected = False
    login_requests = []
    lookup_requests = []

    def cloud(request):
        if request.url.path == f"/network/uuid/{uuid}":
            lookup_requests.append(request.url.path)
            return Response(200, json={"id": "net"})
        if request.url.path == "/network/net/session":
            login_requests.append(json.loads(request.content)["password"])
            if not login_allowed:
                return Response(403)
            expiry = datetime.now(UTC) + timedelta(days=1)
            return Response(
                200,
                json={
                    "session": "original" if len(login_requests) == 1 else "renewed",
                    "network": "net",
                    "manager": True,
                    "keyID": 1,
                    "expires": expiry.timestamp() * 1000,
                },
            )
        if request.url.path == "/network/net/":
            assert json.loads(request.content)["revision"] == (
                2 if catalog_current else 1
            )
            if offline:
                raise ConnectError("Test cloud outage", request=request)
            if session_rejected and request.headers["X-Casambi-Session"] == "original":
                return Response(401)
            if catalog_current:
                return Response(200, json={"status": "UPTODATE"})
            return Response(200, json=fresh)
        assert request.url.path == "/fixture/1"
        return Response(
            200,
            json={
                "id": 1,
                "model": "Test dimmer",
                "vendor": "Test",
                "mode": "",
                "stateLength": 1,
                "controls": [
                    {
                        "type": "DIMMER",
                        "offset": 0,
                        "length": 8,
                        "default": 0,
                        "readonly": False,
                    }
                ],
            },
        )

    async with AsyncClient(transport=MockTransport(cloud)) as client:
        existing_network = Network(uuid, client, cache)
        await existing_network.load()
        await existing_network.logIn(entry.data["password"])
        login_allowed = False
        active = catalog()
        with (
            patch.object(casambi_bt_select, "get_async_client", return_value=client),
            patch.object(casambi_bt_select, "CasambiConnection", return_value=active),
        ):
            api = CasambiApi(hass, entry, address, entry.data["password"])
            hass.data[DOMAIN] = {entry.entry_id: api}
            manager = hass.config_entries.options
            with patch.object(
                config_entries,
                "_async_get_flow_handler",
                return_value=config_flow.ConfigFlow,
            ):
                first = await manager.async_init(entry.entry_id)
            flow_id = first["flow_id"]
            command = {"next_step_id": "refresh_catalog"}
            failed = await manager.async_configure(flow_id, command)
            assert failed["step_id"] == "refresh_catalog"
            assert failed["errors"] == {"base": "catalog_offline"}
            assert api.catalog == (active, set())
            assert (
                json.loads(await catalog_file.read_bytes())["network"]["revision"] == 1
            )
            assert (await manager.async_configure(flow_id, {}))["type"] == "menu"

            offline = False
            if renew_session:
                session_rejected = True
                failed = await manager.async_configure(flow_id, command)
                assert failed["step_id"] == "refresh_catalog"
                assert failed["errors"] == {"base": "catalog_auth"}
                assert not failed["data_schema"].schema
                assert api.casa is active and api.available
                assert (
                    json.loads(await catalog_file.read_bytes())["network"]["revision"]
                    == 1
                )
                assert (await manager.async_configure(flow_id, {}))["type"] == "menu"
                login_allowed = True
            refreshed = await manager.async_configure(flow_id, command)
            assert refreshed["step_id"] == "units"
            field, selector = next(iter(refreshed["data_schema"].schema.items()))
            assert field.description["suggested_value"] == ["my-uuid"]
            assert selector.config["options"] == [
                {"value": "my-uuid", "label": "Desk"},
                {"value": "new-uuid", "label": "New"},
            ]
            assert entry.options["selected_units"] == ["my-uuid"]
            assert api.casa is active and api.available
            assert api.catalog[1] == {"7"}
            assert json.loads(await catalog_file.read_bytes()) == fresh
            assert (
                await manager.async_configure(
                    flow_id, {"units": ["my-uuid", "new-uuid"]}
                )
            )["type"] == "menu"
            catalog_current = True
            login_allowed = False
            assert (await manager.async_configure(flow_id, command))[
                "step_id"
            ] == "units"
            assert (
                await manager.async_configure(
                    flow_id, {"units": ["my-uuid", "new-uuid"]}
                )
            )["type"] == "menu"
            assert lookup_requests == [f"/network/uuid/{uuid}"]
            assert login_requests == [entry.data["password"]] * (
                3 if renew_session else 1
            )
            with patch.object(hass.config_entries, "async_schedule_reload") as reload:
                await manager.async_configure(flow_id, {"next_step_id": "apply"})
            reload.assert_called_once_with(entry.entry_id)
            assert entry.options["selected_units"] == ["my-uuid", "new-uuid"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "pasted_id", ["AABBCCDDEEFF", "aa:bb:cc:dd:ee:ff", "  aabbccddeeff\n"]
)
async def test_menu_navigation_through_ha(tmp_path, pasted_id):
    """Use HA's real setup flow with copied network IDs and cancel the import."""
    hass = HomeAssistant(str(tmp_path))
    loader.async_setup(hass)
    hass.config_entries = config_entries.ConfigEntries(hass, {})
    await hass.config_entries.async_initialize()
    manager = hass.config_entries.flow
    form = config_flow.ImportForm(catalog(), set())
    with (
        patch.object(
            config_entries,
            "_async_get_flow_handler",
            return_value=config_flow.ConfigFlow,
        ),
        patch.object(config_flow, "async_scanner_count", return_value=1),
        patch.object(
            config_flow, "_validate_input", return_value=("Demo", form)
        ) as connect,
    ):
        first = await manager.async_init(DOMAIN, context={"source": "user"})
        flow_id = first["flow_id"]

        async def submit(data):
            return await manager.async_configure(flow_id, data)

        invalid = await submit({"address": "GG:BB:CC:DD:EE:FF", "password": "pw"})
        assert invalid["step_id"] == "user"
        assert invalid["errors"] == {"base": "invalid_address"}
        connect.assert_not_awaited()

        assert (await submit({"address": pasted_id, "password": "pw"}))[
            "type"
        ] == "menu"
        connect.assert_awaited_once_with(
            hass, {"address": "AA:BB:CC:DD:EE:FF", "password": "pw"}
        )
        await submit({"next_step_id": "scenes"})
        await submit({"Evening (1)": "light"})
        await submit({"next_step_id": "groups"})
        await submit({"groups": ["1"]})
        scenes = await submit({"next_step_id": "scenes"})
        assert scenes["data_schema"]({})["Evening (1)"] == "light"
        await submit({"Evening (1)": "skip"})
        groups = await submit({"next_step_id": "groups"})
        field = next(iter(groups["data_schema"].schema))
        assert field.description["suggested_value"] == ["1"]
        manager.async_abort(flow_id)
        assert hass.config_entries.async_entries(DOMAIN) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("language", "expected"),
    [
        (
            "en",
            [
                "Luminaires",
                "Groups",
                "Scenes",
                "Refresh device list",
                "Apply selection",
            ],
        ),
        (
            "ru",
            [
                "Светильники",
                "Группы",
                "Сцены",
                "Обновить список устройств",
                "Применить выбор",
            ],
        ),
    ],
)
async def test_settings_resources(tmp_path, language, expected):
    """Check client-facing menu values and descriptions loaded by HA."""
    hass = HomeAssistant(str(tmp_path))
    loader.async_setup(hass)
    hass.config.language = language
    entry = make_entry(options={"selected_units": []})
    hass.config_entries = Mock()
    hass.config_entries.async_get_known_entry.return_value = entry
    hass.config_entries.async_get_entry.return_value = entry
    network = catalog()
    hass.data[DOMAIN] = {
        entry.entry_id: SimpleNamespace(
            available=True, casa=network, catalog=(network, set())
        )
    }
    flow = config_flow.ConfigFlow.async_get_options_flow(entry)
    flow.hass = hass
    flow.handler = entry.entry_id
    menu = await flow.async_step_init()
    assert list(menu["menu_options"].values()) == expected
    form = await flow.async_step_units()
    [selector] = form["data_schema"].schema.values()
    assert selector.config["options"] == [{"value": "my-uuid", "label": "Desk"}]
    for category in ("config", "options"):
        resources = await async_get_translations(hass, language, category, {DOMAIN})
        for step in ("select_objects", "units", "groups", "scenes"):
            assert resources[
                f"component.{DOMAIN}.{category}.step.{step}.description"
            ].strip()


@pytest.mark.asyncio
async def test_brand_icon_for_both_themes(tmp_path):
    """Resolve local icon, logo and high-density requests through HA brands."""
    hass = HomeAssistant(str(tmp_path))
    loader.async_setup(hass)
    hass.data["brands"] = []
    view = BrandsIntegrationView(hass)
    request = make_mocked_request("GET", "/")
    request[KEY_AUTHENTICATED] = True
    for name, size in (
        ("icon.png", 256),
        ("dark_icon.png", 256),
        ("logo.png", 256),
        ("dark_icon@2x.png", 512),
    ):
        response = await view.get(request, DOMAIN, name)
        assert response is not None and response.content_type == "image/png"
        with Image.open(BytesIO(response.body)) as icon:
            assert icon.size == (size, size)
            icon.verify()


@pytest.mark.asyncio
async def test_network_device_associations(tmp_path):
    """Reparent 0.2.1 registry entries, including colliding scene/group IDs."""
    hass = HomeAssistant(str(tmp_path))
    loader.async_setup(hass)
    entry = make_entry(
        options={
            "selected_units": [],
            "selected_groups": ["1"],
            "selected_scenes": ["1", "2"],
            "scene_lights": ["1"],
        }
    )
    hass.config_entries = Mock()
    hass.config_entries.async_get_known_entry.return_value = entry
    hass.config_entries.async_get_entry.return_value = entry
    hass.config_entries.async_wait_initialized = AsyncMock()
    hass.config_entries.async_forward_entry_setups = AsyncMock()
    dr.async_setup(hass)
    await dr.async_load(hass, load_empty=True)
    await er.async_load(hass, load_empty=True)
    devices = dr.async_get(hass)
    entities = er.async_get(hass)
    hub = devices.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "net")}, name="Demo"
    )
    stale = devices.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "old-luminaire")},
        name="Stale luminaire",
        via_device_id=hub.id,
    )
    separate_scene = devices.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "net-scene-2")},
        name="Evening",
        via_device_id=hub.id,
    )
    devices.async_update_device(separate_scene.id, name_by_user="Custom device name")
    # Manually renamed before upgrading, while all four belonged to Demo.
    old_ids = {}
    for domain, uid in (
        ("light", "net-scene-1"),
        ("scene", "net-scene-2"),
        ("light", "net-group-1"),
        ("number", "net-group-1"),
    ):
        row = entities.async_get_or_create(
            domain,
            DOMAIN,
            uid,
            config_entry=entry,
            device_id=separate_scene.id if uid == "net-scene-2" else hub.id,
        )
        custom_id = f"{domain}.custom_{uid.replace('-', '_')}"
        old_ids[domain, uid] = entities.async_update_entity(
            row.entity_id, new_entity_id=custom_id
        ).entity_id
    network = catalog()
    for _ in range(2):
        with (
            patch.object(casambi_bt_select, "CasambiConnection", return_value=network),
            patch.object(casambi_bt_select, "get_async_client"),
            patch.object(CasambiApi, "connect", new_callable=AsyncMock),
        ):
            assert await casambi_bt_select.async_setup_entry(hass, entry)
        emitted = await setup_platforms(hass, entry)
        assert emitted.keys() == old_ids.keys()
        for (domain, uid), entity in emitted.items():
            device = devices.async_get_or_create_from_info(
                config_entry_id=entry.entry_id,
                config_subentry_id=None,
                device_info=entity.device_info,
            )
            assert device.via_device_id is None
            row = entities.async_get_or_create(
                domain, DOMAIN, uid, config_entry=entry, device_id=device.id
            )
            assert row.entity_id == old_ids[domain, uid]
            assert row.device_id == device.id
    assert devices.async_get(hub.id) is None
    assert devices.async_get(stale.id) is None
    kept_scene = entities.async_get(old_ids["scene", "net-scene-2"])
    assert kept_scene.device_id == separate_scene.id
    assert devices.async_get(separate_scene.id).name_by_user == "Custom device name"
    group = entities.async_get(old_ids["light", "net-group-1"]).device_id
    assert entities.async_get(old_ids["number", "net-group-1"]).device_id == group
    assert (
        len(
            {
                row.device_id
                for row in er.async_entries_for_config_entry(entities, entry.entry_id)
            }
        )
        == 3
    )
    assert len(dr.async_entries_for_config_entry(devices, entry.entry_id)) == 3

    # Change one scene's domain and deselect the group. Keep the scene's device
    # identity even during the interval before the new platform registers it.
    scene_device = entities.async_get(old_ids["light", "net-scene-1"]).device_id
    updated = make_entry(
        options={**entry.options, "selected_groups": [], "scene_lights": []},
        entry_id=entry.entry_id,
    )
    hass.config_entries.async_get_known_entry.return_value = updated
    hass.config_entries.async_get_entry.return_value = updated
    with (
        patch.object(casambi_bt_select, "CasambiConnection", return_value=network),
        patch.object(casambi_bt_select, "get_async_client"),
        patch.object(CasambiApi, "connect", new_callable=AsyncMock),
    ):
        await casambi_bt_select.async_setup_entry(hass, updated)
    assert devices.async_get(group) is None
    assert devices.async_get(scene_device).via_device_id is None
    assert (
        entities.async_get(old_ids["scene", "net-scene-2"]).entity_id
        == old_ids["scene", "net-scene-2"]
    )


def test_library_independent_dimmer_limit():
    """Two dimmer offsets in casambi-bt 0.3.2 share one writable and readable level."""
    unit = Unit(
        1,
        1,
        "two",
        "addr",
        "Two",
        "1",
        UnitType(
            1,
            "2CH",
            "maker",
            "",
            2,
            [
                UnitControl(UnitControlType.DIMMER, offset, 8, 0, False)
                for offset in (0, 8)
            ],
        ),
    )
    state = UnitState()
    state.dimmer = 73
    packed = unit.getStateAsBytes(state)
    assert packed[:2] == bytes([73, 73])
    unit.setStateFromBytes(bytes([25, 100]))
    assert unit.state.dimmer == 100


@pytest.mark.asyncio
async def test_bundled_help_and_settings_registration(tmp_path):
    """Resolve the manifest help link through HA's router before pairing a network."""
    hass = HomeAssistant(str(tmp_path))
    loader.async_setup(hass)
    http = HomeAssistantHTTP(hass, None, None, None, None, 0, [], "modern", None)
    http.app[KEY_ALLOW_CONFIGURED_CORS] = lambda _: None
    hass.http = http
    changes = Mock()
    hass.data[frontend.DATA_EXTRA_MODULE_URL] = frontend.UrlManager(changes, [])
    await casambi_bt_select.async_setup(hass, {})
    await casambi_bt_select.async_setup(hass, {})
    changes.assert_called_once()
    integration = await loader.async_get_integration(hass, DOMAIN)
    help_path = integration.manifest["documentation"]
    (module_url,) = hass.data[frontend.DATA_EXTRA_MODULE_URL].urls
    for url, filename in (
        (help_path, "help.html"),
        (module_url, "settings.js"),
        (f"/{DOMAIN}/translations/ru.json", "ru.json"),
    ):
        request = make_mocked_request("GET", url, app=http.app)
        match = await http.app.router.resolve(request)
        request._match_info = match  # noqa: SLF001
        response = await match.handler(request)
        assert response.status == 200
        assert response._path.name == filename  # noqa: SLF001
        assert response._path.is_file()  # noqa: SLF001
