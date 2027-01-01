"""Tests for Vector integration setup/unload."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.exceptions import ConfigEntryNotReady

import custom_components.vector as vector_init


class FakeCoordinator:
    """Coordinator test double for setup flow tests."""

    def __init__(self, hass, entry) -> None:  # type: ignore[no-untyped-def]
        del hass
        self.expert_motor_control_enabled = entry.options.get(
            "expert_motor_control", False
        )
        self.photo_management_enabled = entry.options.get("photo_management", False)
        self.face_management_enabled = entry.options.get("face_management", False)
        self.audio_playback_enabled = entry.options.get("audio_playback", False)
        self.async_validate_connection = AsyncMock()
        self.async_shutdown = AsyncMock()
        self.async_cancel_motor_command = AsyncMock()
        self.async_cancel_face_command = AsyncMock()
        self.async_cancel_audio = AsyncMock()

    async def async_start_runtime(self) -> None:
        return None


class FakeServices:
    """Minimal services registry stub."""

    def __init__(self) -> None:
        self._services: dict[tuple[str, str], object] = {}

    def has_service(self, domain: str, service: str) -> bool:
        return (domain, service) in self._services

    def async_register(self, domain: str, service: str, handler, schema=None, **kwargs) -> None:
        del handler, schema, kwargs
        self._services[(domain, service)] = object()

    def async_remove(self, domain: str, service: str) -> None:
        self._services.pop((domain, service), None)


def _hass() -> SimpleNamespace:
    """Create minimal hass stub for setup/unload tests."""

    def _create_background_task(coro, name: str):  # type: ignore[no-untyped-def]
        del name
        coro.close()
        return object()

    return SimpleNamespace(
        data={},
        config_entries=SimpleNamespace(
            async_forward_entry_setups=AsyncMock(),
            async_unload_platforms=AsyncMock(return_value=True),
            async_reload=AsyncMock(return_value=True),
            async_update_entry=Mock(),
        ),
        services=FakeServices(),
        async_create_background_task=_create_background_task,
    )


def _entry(entry_id: str = "entry-1") -> SimpleNamespace:
    return SimpleNamespace(
        entry_id=entry_id,
        data={"robot_name": "Vector-ABCD"},
        runtime_data=None,
        options={},
        async_on_unload=Mock(),
        add_update_listener=Mock(),
    )


def test_async_setup_entry_success(monkeypatch: pytest.MonkeyPatch) -> None:
    hass = _hass()
    entry = _entry()
    monkeypatch.setattr(vector_init, "VectorCoordinator", FakeCoordinator)

    result = asyncio.run(vector_init.async_setup_entry(hass, entry))

    assert result is True
    assert entry.runtime_data is not None
    assert entry.runtime_data["coordinator"] is not None
    hass.config_entries.async_forward_entry_setups.assert_awaited_once()


def test_async_setup_entry_raises_not_ready_on_validation_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass = _hass()
    entry = _entry()

    class FailingCoordinator(FakeCoordinator):
        def __init__(self, hass, entry) -> None:  # type: ignore[no-untyped-def]
            super().__init__(hass, entry)
            self.async_validate_connection = AsyncMock(
                side_effect=RuntimeError("Authentication failed for robot RPC call")
            )

    monkeypatch.setattr(vector_init, "VectorCoordinator", FailingCoordinator)

    with pytest.raises(ConfigEntryNotReady):
        asyncio.run(vector_init.async_setup_entry(hass, entry))

    assert entry.runtime_data is None
    hass.config_entries.async_forward_entry_setups.assert_not_called()


def test_migration_preserves_effective_legacy_connection_and_features():
    hass = _hass()
    entry = _entry()
    entry.version = 1
    entry.minor_version = 1
    entry.data = {"robot_name": "Vector-ABCD", "host": "old.local", "serial": "00a1"}
    entry.options = {
        "host": "new.local",
        "email": "user@example.com",
        "password": "secret",
        "photo_management": True,
        "unknown": 1,
    }

    assert asyncio.run(vector_init.async_migrate_entry(hass, entry))
    hass.config_entries.async_update_entry.assert_called_once_with(
        entry,
        data={
            "robot_name": "Vector-ABCD",
            "host": "new.local",
            "serial": "00a1",
            "email": "user@example.com",
            "password": "secret",
        },
        options={"photo_management": True, "unknown": 1},
        minor_version=2,
    )


def test_connection_and_photo_change_reload_once(monkeypatch):
    hass = _hass()
    entry = _entry()
    monkeypatch.setattr(vector_init, "VectorCoordinator", FakeCoordinator)

    async def run():
        await vector_init.async_setup_entry(hass, entry)
        entry.data["host"] = "new.local"
        entry.runtime_data["coordinator"].photo_management_enabled = True
        await vector_init._async_config_entry_updated(hass, entry)

    asyncio.run(run())
    hass.config_entries.async_reload.assert_awaited_once_with(entry.entry_id)


def test_feature_only_change_does_not_reload(monkeypatch):
    hass = _hass()
    entry = _entry()
    monkeypatch.setattr(vector_init, "VectorCoordinator", FakeCoordinator)

    async def run():
        await vector_init.async_setup_entry(hass, entry)
        entry.runtime_data["coordinator"].face_management_enabled = True
        await vector_init._async_config_entry_updated(hass, entry)

    asyncio.run(run())
    hass.config_entries.async_reload.assert_not_awaited()
