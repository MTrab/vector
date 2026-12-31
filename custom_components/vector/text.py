"""Text platform for Vector integration."""

from __future__ import annotations

from homeassistant.components.text import TextEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import ROBOT_PREFERENCE_TEXT_FIELDS
from .coordinator import VectorCoordinator
from .entity import VectorEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up robot preference text entities."""
    coordinator: VectorCoordinator = entry.runtime_data["coordinator"]
    async_add_entities(
        VectorPreferenceText(coordinator, entry, key)
        for key in ROBOT_PREFERENCE_TEXT_FIELDS
    )


class VectorPreferenceText(VectorEntity, TextEntity):
    """Text setting stored by the robot."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_entity_registry_enabled_default = False
    _attr_native_min = 1

    def __init__(
        self, coordinator: VectorCoordinator, entry: ConfigEntry, key: str
    ) -> None:
        """Initialize a preference text entity."""
        super().__init__(coordinator, entry)
        self._key = key
        self._attr_translation_key = key
        self._attr_unique_id = f"{entry.entry_id}_{key}"

    @property
    def native_value(self) -> str | None:
        """Return the preference read from the robot."""
        return self.coordinator.robot_preferences.get(self._key)

    async def async_set_value(self, value: str) -> None:
        """Set a robot preference."""
        await self.coordinator.async_set_robot_preference(self._key, value)
