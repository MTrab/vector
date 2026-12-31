"""Select platform for Vector integration."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    EYE_COLOR_CUSTOM_OPTION,
    EYE_COLOR_PRESET_OPTIONS,
    MASTER_VOLUME_OPTIONS,
    ROBOT_PREFERENCE_OPTIONS,
)
from .coordinator import VectorCoordinator
from .entity import VectorEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Vector selects from a config entry."""
    coordinator: VectorCoordinator = entry.runtime_data["coordinator"]
    async_add_entities(
        [
            VectorMasterVolumeSelect(coordinator, entry),
            VectorEyeColorPresetSelect(coordinator, entry),
            *(
                VectorPreferenceSelect(coordinator, entry, key)
                for key in ROBOT_PREFERENCE_OPTIONS
            ),
        ]
    )


class VectorMasterVolumeSelect(VectorEntity, SelectEntity):
    """Master volume select for Vector."""

    _attr_has_entity_name = True
    _attr_translation_key = "master_volume"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: VectorCoordinator, entry: ConfigEntry) -> None:
        """Initialize master volume select."""
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_master_volume"
        self._attr_options = list(MASTER_VOLUME_OPTIONS)

    @property
    def current_option(self) -> str | None:
        """Return selected volume key."""
        return self.coordinator.master_volume

    async def async_select_option(self, option: str) -> None:
        """Set a new master volume option."""
        await self.coordinator.async_set_master_volume(option)


class VectorEyeColorPresetSelect(VectorEntity, SelectEntity):
    """Eye color preset select for Vector."""

    _attr_has_entity_name = True
    _attr_translation_key = "eye_color_preset"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: VectorCoordinator, entry: ConfigEntry) -> None:
        """Initialize eye color preset select."""
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_eye_color_preset"
        self._attr_options = [*EYE_COLOR_PRESET_OPTIONS, EYE_COLOR_CUSTOM_OPTION]

    @property
    def current_option(self) -> str | None:
        """Return current eye color preset option."""
        if self.coordinator.eye_color_custom_enabled:
            return EYE_COLOR_CUSTOM_OPTION
        return self.coordinator.eye_color_preset

    async def async_select_option(self, option: str) -> None:
        """Set a new eye color preset option."""
        if option == EYE_COLOR_CUSTOM_OPTION:
            raise ValueError(
                "Custom eye color must be set via the set_eye_color action/service."
            )
        await self.coordinator.async_set_eye_color_preset(option)


class VectorPreferenceSelect(VectorEntity, SelectEntity):
    """Select a robot preference."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_entity_registry_enabled_default = False

    def __init__(
        self, coordinator: VectorCoordinator, entry: ConfigEntry, key: str
    ) -> None:
        """Initialize a preference select."""
        super().__init__(coordinator, entry)
        self._key = key
        self._attr_translation_key = key
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_options = list(ROBOT_PREFERENCE_OPTIONS[key][1])

    @property
    def current_option(self) -> str | None:
        """Return the preference read from the robot."""
        return self.coordinator.robot_preferences.get(self._key)

    async def async_select_option(self, option: str) -> None:
        """Set a robot preference."""
        await self.coordinator.async_set_robot_preference(self._key, option)
