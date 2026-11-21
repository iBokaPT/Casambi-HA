"""Per-network import preferences keyed by stable Casambi IDs."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .const import CONF_IMPORT_GROUPS, DOMAIN


def _registered_objects(
    hass: HomeAssistant, entry: ConfigEntry, network_id: str
) -> Iterator[tuple[er.RegistryEntry, str, str]]:
    """Identify only registry entries owned by this integration and network."""
    prefix = f"{network_id}-"
    for row in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id):
        if row.platform != DOMAIN or not row.unique_id.startswith(prefix):
            continue
        key = row.unique_id.removeprefix(prefix)
        kind, _, object_id = key.partition("-")
        if (kind == "scene" and row.domain in {"light", "scene"}) or (
            kind == "group" and row.domain in {"light", "number"}
        ):
            yield row, kind, object_id
        elif kind == "unit" and row.domain in {"light", "number"}:
            uuid, _, feature = object_id.rpartition("-")
            if feature in {"light", "vertical"}:
                yield row, kind, uuid
        elif key == "status" and row.domain == "binary_sensor":
            yield row, "status", key


@dataclass
class ImportSelection:
    """Import only explicitly selected IDs, including when an object returns."""

    units: set[str] = field(default_factory=set)
    groups: set[str] = field(default_factory=set)
    scenes: set[str] = field(default_factory=set)
    scene_lights: set[str] = field(default_factory=set)

    @classmethod
    def from_options(cls, options: Mapping[str, Any]) -> ImportSelection:
        """Load the saved allowlists; missing and empty lists select nothing."""
        return cls(
            set(options.get("selected_units", ())),
            set(options.get("selected_groups", ())),
            set(options.get("selected_scenes", ())),
            set(options.get("scene_lights", ())),
        )

    @classmethod
    def from_entry(
        cls, hass: HomeAssistant, entry: ConfigEntry, network_id: str
    ) -> ImportSelection:
        """Keep previously registered objects on upgrade without admitting new IDs."""
        options = entry.options
        selection = cls.from_options(options)
        if "selected_units" in options:
            return selection

        import_groups = entry.data.get(CONF_IMPORT_GROUPS, True)
        group_exceptions = set(options.get("group_exceptions", ()))
        excluded_scenes = set(options.get("excluded_scenes", ()))
        excluded_units = set(options.get("excluded_units", ()))
        if not import_groups:
            selection.groups.update(group_exceptions)
        selection.scenes.update(selection.scene_lights - excluded_scenes)
        for _, kind, uid in _registered_objects(hass, entry, network_id):
            if kind == "unit" and uid not in excluded_units:
                selection.units.add(uid)
            elif kind == "group" and import_groups != (uid in group_exceptions):
                selection.groups.add(uid)
            elif kind == "scene" and uid not in excluded_scenes:
                selection.scenes.add(uid)
        return selection

    def options(self, original: Mapping[str, Any]) -> dict[str, Any]:
        """Persist explicit choices, replacing legacy exclusion lists."""
        legacy = {"excluded_units", "group_exceptions", "excluded_scenes"}
        return {
            **{k: v for k, v in original.items() if k not in legacy},
            "selected_units": sorted(self.units),
            "selected_groups": sorted(self.groups),
            "selected_scenes": sorted(self.scenes),
            "scene_lights": sorted(self.scene_lights),
        }

    def scene_domain(self, scene_id: str) -> str | None:
        """Return the single platform for an imported scene."""
        if scene_id not in self.scenes:
            return None
        return "light" if scene_id in self.scene_lights else "scene"

    def update(
        self,
        units: set[str],
        selected_units: set[str],
        groups: set[str],
        selected_groups: set[str],
        scene_choices: Mapping[str, list[str]],
    ) -> None:
        """Replace choices only for the IDs displayed in this form."""
        self.units = (self.units - units) | (selected_units & units)
        self.groups = (self.groups - groups) | (selected_groups & groups)
        self.scenes.difference_update(scene_choices)
        self.scene_lights.difference_update(scene_choices)
        for scene_id, flags in scene_choices.items():
            if "import" in flags:
                self.scenes.add(scene_id)
            if "as_light" in flags:
                self.scene_lights.add(scene_id)

    def obsolete_entities(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        network_id: str,
        *,
        keep_legacy_status: bool = False,
    ) -> list[str]:
        """Find registry rows superseded by this selection."""
        obsolete = []
        for row, kind, uid in _registered_objects(hass, entry, network_id):
            if kind == "scene":
                remove = row.domain != self.scene_domain(uid)
            elif kind == "group":
                remove = uid not in self.groups
            elif kind == "unit":
                remove = uid not in self.units
            else:
                remove = not keep_legacy_status
            if remove:
                obsolete.append(row.entity_id)
        return sorted(obsolete)
