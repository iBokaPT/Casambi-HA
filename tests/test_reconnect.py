"""Exercise Casambi recovery with interrupted BLE sessions."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from bleak.backends.device import BLEDevice
from CasambiBt.errors import BluetoothError
import pytest

from custom_components import casambi_bt_select
from custom_components.casambi_bt_select import connection
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

PRIMARY = "AA:BB:CC:DD:EE:01"
SECONDARY = "AA:BB:CC:DD:EE:02"
UNRELATED = "AA:BB:CC:DD:EE:03"


def state(uuid, address, *, online=True):
    """Simulate a notification from a reachable light with its output off."""
    return SimpleNamespace(
        uuid=uuid, deviceId=uuid, address=address, online=online, is_on=False
    )


def recovery_setup(tmp_path, monkeypatch, connect):
    """Use HA's task lifecycle with controlled advertisements and unit callbacks."""
    hass = HomeAssistant(str(tmp_path))
    entry = Mock(spec=ConfigEntry, entry_id="casambi-test")
    tasks = []
    clients = []

    def create_background_task(hass, coro, name):
        task = hass.async_create_background_task(coro, name)
        tasks.append(task)
        return task

    def create_client():
        client = Mock(
            spec=connection.CasambiConnection, connected=False, networkId="test-network"
        )
        client.units = [state("a", PRIMARY), state("b", SECONDARY)]

        async def open_session(device, _network_address, _password):
            await connect(client, device)

        async def close_session():
            client.connected = False

        client.connect_node.side_effect = open_session
        client.disconnect.side_effect = close_session
        clients.append(client)
        return client

    entry.async_create_background_task.side_effect = create_background_task
    monkeypatch.setattr(
        casambi_bt_select.CasambiApi, "_new_client", lambda _api: create_client()
    )
    monkeypatch.setattr(
        casambi_bt_select, "get_hidden_scenes", AsyncMock(return_value=set())
    )
    monkeypatch.setattr(casambi_bt_select, "_RECONNECT_DELAY", 0)

    api = casambi_bt_select.CasambiApi(hass, entry, PRIMARY, "test-password")
    availability = []
    monkeypatch.setattr(
        casambi_bt_select,
        "async_dispatcher_send",
        lambda _hass, _signal: availability.append(api.available),
    )
    cancel_scanning = Mock()
    register = Mock(return_value=cancel_scanning)
    monkeypatch.setattr(
        casambi_bt_select.bluetooth, "async_register_callback", register
    )
    return SimpleNamespace(
        api=api,
        hass=hass,
        entry=entry,
        tasks=tasks,
        clients=clients,
        availability=availability,
        register=register,
        cancel_scanning=cancel_scanning,
    )


def emit_state(client, unit):
    """Send a state callback from the active Casambi session."""
    client.registerUnitChangedHandler.call_args.args[0](unit)


def lose_link(client):
    """Follow CasambiBt's callback order before clearing its connected flag."""
    client.registerDisconnectCallback.call_args.args[0]()
    client.connected = False


@pytest.mark.asyncio
async def test_reconnect_after_power_cycle(tmp_path, monkeypatch):
    """Keep retrying with fresh clients until a new connection succeeds."""
    accepted = []

    async def connect(client, device):
        accepted.append(device.address)
        if len(accepted) == 2:
            raise BluetoothError("Controller is still starting")
        client.connected = True

    setup = recovery_setup(tmp_path, monkeypatch, connect)
    device = BLEDevice(PRIMARY, "Casambi", {})
    find_device = Mock(side_effect=[device, None, None, device, device])
    monkeypatch.setattr(
        casambi_bt_select.bluetooth, "async_ble_device_from_address", find_device
    )
    monkeypatch.setattr(
        casambi_bt_select.bluetooth,
        "async_discovered_service_info",
        Mock(side_effect=[RuntimeError("Scanner is restarting"), [], [], [], []]),
    )

    await setup.api.connect()
    on_advertisement = setup.register.call_args.args[1]
    lose_link(setup.clients[0])
    await asyncio.sleep(0)
    for _ in range(2):
        on_advertisement(SimpleNamespace(address=PRIMARY, connectable=True), None)
    await asyncio.wait_for(setup.tasks[0], timeout=1)

    assert find_device.call_count == 5
    assert accepted == [PRIMARY, PRIMARY, PRIMARY]
    assert len(setup.clients) == 3
    assert len(setup.tasks) == 1
    assert setup.availability == [True, False, True]
    setup.clients[1].disconnect.assert_awaited()

    # An unload during a later outage must cancel the pending attempt.
    monkeypatch.setattr(casambi_bt_select, "_RECONNECT_DELAY", 30)
    lose_link(setup.clients[-1])
    await asyncio.sleep(0)
    retry = setup.tasks[-1]
    assert not retry.done()
    await setup.api.disconnect()
    on_advertisement(SimpleNamespace(address=PRIMARY, connectable=True), None)
    assert retry.cancelled()
    assert len(setup.tasks) == 2
    setup.cancel_scanning.assert_called_once()
    setup.clients[-1].unregisterDisconnectCallback.assert_called_once()
    await setup.hass.async_stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "recover_b_on_first_link",
        "secondary_visible",
        "recover_b_on_final_link",
        "expected_addresses",
    ),
    [
        (True, True, True, [PRIMARY, PRIMARY]),
        (False, True, True, [PRIMARY, PRIMARY, SECONDARY]),
        (False, False, False, [PRIMARY, PRIMARY, PRIMARY]),
    ],
)
async def test_verified_mesh_recovery(
    tmp_path,
    monkeypatch,
    *,
    recover_b_on_first_link,
    secondary_visible,
    recover_b_on_final_link,
    expected_addresses,
):
    """Validate fresh states and force at most one reconnect of an incomplete link."""
    accepted = []
    time = Mock(return_value=0)
    monkeypatch.setattr(casambi_bt_select, "monotonic", time)
    monkeypatch.setattr(casambi_bt_select, "_STATE_RECOVERY_TIMEOUT", 0.02)

    async def connect(client, device):
        accepted.append(device.address)
        client.connected = True
        emit_state(client, state("a", PRIMARY))
        if (len(accepted) == 2 and recover_b_on_first_link) or (
            len(accepted) == 3 and recover_b_on_final_link
        ):
            emit_state(client, state("b", SECONDARY))

    setup = recovery_setup(tmp_path, monkeypatch, connect)
    devices = {
        address: BLEDevice(address, "Casambi", {})
        for address in (PRIMARY, SECONDARY, UNRELATED)
    }
    monkeypatch.setattr(
        casambi_bt_select.bluetooth,
        "async_ble_device_from_address",
        lambda _hass, address, **_: devices.get(address),
    )
    advertisements = [UNRELATED, SECONDARY] if secondary_visible else [UNRELATED]
    monkeypatch.setattr(
        casambi_bt_select.bluetooth,
        "async_discovered_service_info",
        Mock(
            return_value=[
                SimpleNamespace(
                    address=address,
                    rssi=-20 + i,
                    manufacturer_data={963: b""},
                    service_uuids=[casambi_bt_select.CASA_UUID],
                )
                for i, address in enumerate(advertisements)
            ]
        ),
    )

    await setup.api.connect()
    initial = setup.clients[0]
    emit_state(initial, state("b", SECONDARY))
    emit_state(initial, state("already-offline", ""))
    emit_state(initial, state("already-offline", "", online=False))
    time.return_value = 10
    emit_state(initial, state("b", SECONDARY, online=False))
    time.return_value = 19
    lose_link(initial)
    await asyncio.sleep(0)
    await asyncio.wait_for(setup.tasks[0], timeout=1)

    assert accepted == expected_addresses
    assert len(setup.tasks) == 1
    assert setup.availability == [True, False, True]
    assert setup.api.unit_is_online(state("a", PRIMARY))
    assert setup.api.unit_is_online(state("b", SECONDARY)) == recover_b_on_final_link
    assert not setup.api.unit_is_online(state("already-offline", ""))
    setup.clients[-1].connect_node.assert_awaited_once_with(
        devices[expected_addresses[-1]], PRIMARY, "test-password"
    )
    emit_state(setup.clients[-1], state("b", SECONDARY))
    assert setup.api.unit_is_online(state("b", SECONDARY))
    assert accepted == expected_addresses
    await setup.api.disconnect()
    await setup.hass.async_stop()


@pytest.mark.asyncio
async def test_secondary_node_uses_configured_network(tmp_path, monkeypatch):
    """Keep the same catalog while the library opens a fresh BLE session."""
    http = Mock()
    network = Mock(spec=connection.Network)
    make_network = Mock(return_value=network)
    monkeypatch.setattr(connection, "Network", make_network)
    transport = Mock()
    transport.connect = AsyncMock()
    transport.exchangeKey = AsyncMock()
    transport.authenticate = AsyncMock()
    make_transport = Mock(return_value=transport)
    monkeypatch.setattr(connection, "CasambiClient", make_transport)
    client = connection.CasambiConnection(http, tmp_path)
    device = BLEDevice(SECONDARY, "Secondary", {})

    await client.connect_node(device, PRIMARY, "test-password")

    assert make_network.call_args.args[:2] == ("aabbccddee01", http)
    assert make_transport.call_args.args[0] is device
    assert make_transport.call_args.args[-1] is network
    network.load.assert_awaited_once()
    network.logIn.assert_awaited_once_with("test-password", forceOffline=True)
    network.update.assert_awaited_once_with(forceOffline=True)
    transport.connect.assert_awaited_once()
    transport.authenticate.assert_awaited_once()
