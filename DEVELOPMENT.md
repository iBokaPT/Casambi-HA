# Developing Casambi Bluetooth Select

The custom component lives in `custom_components/casambi_bt_select`. For a local HA development installation, link that directory into the development configuration’s `custom_components` directory.

## Import and scene regression tests

Run from the repository root in an isolated Home Assistant Core 2026.11.2 development environment with its Bluetooth, USB, frontend and Supervisor Python dependencies installed. Install `casambi-bt==0.3.2`, `pytest` and `pytest-asyncio` in that environment.

```sh
python -m pytest -q tests
python -m compileall -q custom_components tests
ruff check .
black --check .
```

The tests use temporary HA registries and Casambi model objects. They intercept the BLE transport and exercise scene addressing and brightness, registry cleanup, both type transitions, and persistence across catalog changes. Physical light output requires a separate hardware check.
