"""Connect a BLE node using the configured Casambi network's identity."""

import asyncio

from bleak.backends.device import BLEDevice
from CasambiBt import Casambi
from CasambiBt._client import CasambiClient
from CasambiBt._network import Network

_BLE_CONNECT_TIMEOUT = 60


class CasambiConnection(Casambi):
    """Keep the cloud/cache address independent of the BLE transport address."""

    async def connect_node(
        self, device: BLEDevice, network_address: str, password: str
    ) -> None:
        """Open a new authenticated session on the requested mesh node."""
        if device.address.upper() == network_address.upper():
            await self.connect(device, password)
            return

        # casambi-bt 0.3.2 uses the transport address as the cloud lookup key
        # in connect(). A secondary node must use the configured network cache.
        uuid = network_address.replace(":", "").lower()
        await self._cache.setUuid(uuid)
        network = Network(uuid, self._httpClient, self._cache)
        await network.load()
        await network.logIn(password, forceOffline=True)
        await network.update(forceOffline=True)

        self._casaNetwork = network
        self._casaClient = CasambiClient(
            device, self._dataCallback, self._disconnectCallback, network
        )
        await self._connectClient()

    async def _connectClient(self) -> None:
        # Bound GATT setup independently of the library's shared disk cache.
        async with asyncio.timeout(_BLE_CONNECT_TIMEOUT):
            await super()._connectClient()
