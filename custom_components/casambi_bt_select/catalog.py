"""Refresh a configured network's catalog through its cloud session."""

from CasambiBt._cache import Cache
from CasambiBt._constants import DEVICE_NAME
from CasambiBt._network import Network
from CasambiBt.errors import NetworkUpdateError
from httpx import AsyncClient, Response, codes


class CatalogRefreshNetwork(Network):
    """Use the already verified network ID with casambi-bt 0.3.2."""

    def __init__(
        self, uuid: str, client: AsyncClient, cache: Cache, network_id: str
    ) -> None:
        """Set the configured network ID before loading the cached session."""
        super().__init__(uuid, client, cache)
        self._id = network_id

    async def getNetworkId(self, forceOffline: bool = False) -> None:
        """Keep the verified ID when the library logs in or parses the catalog."""

    async def _request_catalog(self, revision: int) -> Response:
        assert self._session is not None
        return await self._httpClient.put(
            f"https://api.casambi.com/network/{self._id}/",
            json={"formatVersion": 1, "deviceName": DEVICE_NAME, "revision": revision},
            headers={"X-Casambi-Session": self._session.session},
        )

    async def fetch_catalog(self, password: str, revision: int) -> bytes | None:
        """Fetch the current catalog, or confirm that its cached revision is current."""
        reused_session = self.authenticated()
        await self.logIn(password)
        response = await self._request_catalog(revision)
        if reused_session and response.status_code in (
            codes.UNAUTHORIZED,
            codes.FORBIDDEN,
            codes.GONE,
        ):
            self._session = None
            await self.logIn(password)
            response = await self._request_catalog(revision)
        response.raise_for_status()

        payload = response.json()
        if not isinstance(payload, dict):
            raise NetworkUpdateError("Cloud returned an invalid catalog")
        if payload.get("status") == "UPTODATE":
            if not revision:
                raise NetworkUpdateError("Cloud returned no catalog for revision zero")
            return None
        return response.content
