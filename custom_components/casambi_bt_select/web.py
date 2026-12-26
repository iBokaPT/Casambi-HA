"""Serve this integration's public documentation and scoped settings module."""

from pathlib import Path

from homeassistant.components import frontend
from homeassistant.components.http import StaticPathConfig
from homeassistant.core import HomeAssistant
from homeassistant.helpers.singleton import singleton
from homeassistant.loader import async_get_integration

from .const import DOMAIN

ROOT = Path(__file__).parent
BASE = f"/{DOMAIN}"


@singleton(f"{DOMAIN}_web_assets", async_=True)
async def _register_assets(hass: HomeAssistant) -> None:
    await hass.http.async_register_static_paths(
        [
            StaticPathConfig(f"{BASE}/help", str(ROOT / "web" / "help.html"), False),
            StaticPathConfig(
                f"{BASE}/settings.js", str(ROOT / "web" / "settings.js"), False
            ),
            StaticPathConfig(f"{BASE}/translations", str(ROOT / "translations"), False),
        ]
    )


async def async_register_ui(hass: HomeAssistant) -> None:
    """Register assets once, including when the first config flow precedes setup."""
    if hass.http is None:
        return
    await _register_assets(hass)
    modules = hass.data.get(frontend.DATA_EXTRA_MODULE_URL)
    integration = await async_get_integration(hass, DOMAIN)
    url = f"{BASE}/settings.js?v={integration.version}"
    if modules is not None and url not in modules.urls:
        frontend.add_extra_js_url(hass, url)
