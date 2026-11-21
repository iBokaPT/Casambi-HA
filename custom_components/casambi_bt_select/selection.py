"""Per-network import preferences, stored as exceptions to upstream defaults."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .const import CONF_IMPORT_GROUPS, DOMAIN


@dataclass
class ImportSelection:
    """Keep choices for missing objects and apply legacy defaults to new IDs."""

    excluded_units: set[str] = field(default_factory=set)
    group_exceptions: set[str] = field(default_factory=set)
    excluded_scenes: set[str] = field(default_factory=set)
    scene_lights: set[str] = field(default_factory=set)
    import_groups: bool = True

    @classmethod
    def from_entry(cls, entry: ConfigEntry) -> ImportSelection:
        """Read preferences, including entries created before the options flow."""
        options = entry.options
        return cls(
            set(options.get("excluded_units", ())),
            set(options.get("group_exceptions", ())),
            set(options.get("excluded_scenes", ())),
            set(options.get("scene_lights", ())),
            entry.data.get(CONF_IMPORT_GROUPS, True),
        )

    def options(self, original: Mapping[str, Any]) -> dict[str, Any]:
        """Serialize choices deterministically and preserve unrelated options."""
        return {
            **original,
            "excluded_units": sorted(self.excluded_units),
            "group_exceptions": sorted(self.group_exceptions),
            "excluded_scenes": sorted(self.excluded_scenes),
            "scene_lights": sorted(self.scene_lights),
        }

    def includes_group(self, group_id: str) -> bool:
        """Apply per-group exceptions to the original group policy."""
        return self.import_groups != (group_id in self.group_exceptions)

    def scene_domain(self, scene_id: str) -> str | None:
        """Return the single platform for an imported scene."""
        if scene_id in self.excluded_scenes:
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
        """Apply only the IDs shown in this form, leaving absent IDs untouched."""
        self.excluded_units.difference_update(selected_units)
        self.excluded_units.update(units - selected_units)
        self.group_exceptions.difference_update(groups)
        self.group_exceptions.update(
            groups - selected_groups if self.import_groups else selected_groups
        )
        for scene_id, flags in scene_choices.items():
            if "import" in flags:
                self.excluded_scenes.discard(scene_id)
            else:
                self.excluded_scenes.add(scene_id)
            if "as_light" in flags:
                self.scene_lights.add(scene_id)
            else:
                self.scene_lights.discard(scene_id)

    def obsolete_entities(
        self, hass: HomeAssistant, entry: ConfigEntry, network_id: str
    ) -> list[str]:
        """Find only registry rows superseded by the selection for this entry."""
        registry = er.async_get(hass)
        obsolete = []
        for row in er.async_entries_for_config_entry(registry, entry.entry_id):
            if row.platform != DOMAIN:
                continue
            key = row.unique_id.removeprefix(f"{network_id}-")
            if key == row.unique_id:
                continue
            kind, _, object_id = key.partition("-")
            if kind == "scene" and row.domain in {"light", "scene"}:
                remove = row.domain != self.scene_domain(object_id)
            elif kind == "group" and row.domain in {"light", "number"}:
                remove = not self.includes_group(object_id)
            elif kind == "unit" and row.domain in {"light", "number"}:
                uuid, _, feature = object_id.rpartition("-")
                remove = (
                    feature in {"light", "vertical"} and uuid in self.excluded_units
                )
            else:
                continue
            if remove:
                obsolete.append(row.entity_id)
        return sorted(obsolete)
