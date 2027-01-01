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

    def async_register(
        self, domain: str, service: str, handler, schema=None, **kwargs
    ) -> None:
        del handler, schema, kwargs
        self._services[(domain, service)] = object()

    def async_remove(self, domain: str, service: str) -> None:
        self._services.pop((domain, service), None)


def _hass() -> SimpleNamespace:
    """Create minimal hass stub for setup/unload tests."""

    def _create_background_task(coro, name: str):  # type: ignore[no-untyped-def]
        return asyncio.create_task(coro, name=name)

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


@pytest.mark.parametrize("cancel", [False, True])
def test_failed_forward_rolls_back_without_affecting_other_entries(monkeypatch, cancel):
    hass = _hass()
    active = _entry("active")
    active.options["audio_playback"] = True
    failed = _entry("failed")
    failed.options["photo_management"] = True
    monkeypatch.setattr(vector_init, "VectorCoordinator", FakeCoordinator)

    async def run():
        await vector_init.async_setup_entry(hass, active)
        active_coordinator = active.runtime_data["coordinator"]
        started = asyncio.Event()
        failed_coordinator = None

        async def forward(entry, platforms):
            nonlocal failed_coordinator
            assert entry is failed
            assert platforms == vector_init.PLATFORMS
            failed_coordinator = entry.runtime_data["coordinator"]
            assert not hass.services.has_service("vector", "delete_photo")
            started.set()
            if cancel:
                await asyncio.Event().wait()
            raise RuntimeError("platform error")

        hass.config_entries.async_forward_entry_setups.side_effect = forward
        task = asyncio.create_task(vector_init.async_setup_entry(hass, failed))
        await started.wait()
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(RuntimeError, match="platform error"):
                await task

        failed_coordinator.async_shutdown.assert_awaited_once()
        active_coordinator.async_shutdown.assert_not_awaited()
        assert failed.runtime_data is None
        assert hass.data["vector"]["coordinators"] == {"active": active_coordinator}
        hass.config_entries.async_unload_platforms.assert_awaited_once_with(
            failed, vector_init.PLATFORMS
        )
        assert hass.services.has_service("vector", "say_text")
        assert hass.services.has_service("vector", "play_audio")
        assert not hass.services.has_service("vector", "delete_photo")
        await vector_init.async_unload_entry(hass, active)

    asyncio.run(run())


def test_failed_first_entry_does_not_register_services(monkeypatch):
    hass = _hass()
    entry = _entry()
    monkeypatch.setattr(vector_init, "VectorCoordinator", FakeCoordinator)
    hass.config_entries.async_forward_entry_setups.side_effect = RuntimeError("failure")
    hass.config_entries.async_unload_platforms.side_effect = RuntimeError(
        "rollback failure"
    )
    with pytest.raises(RuntimeError, match="^failure$"):
        asyncio.run(vector_init.async_setup_entry(hass, entry))
    assert entry.runtime_data is None
    assert "vector" not in hass.data
    assert not hass.services._services


def test_validation_cancellation_shuts_down_coordinator(monkeypatch):
    hass = _hass()
    entry = _entry()

    async def run():
        started = asyncio.Event()
        coordinator = None

        class PendingCoordinator(FakeCoordinator):
            def __init__(self, hass, entry):
                nonlocal coordinator
                super().__init__(hass, entry)
                coordinator = self
                self.async_validate_connection = AsyncMock(side_effect=validate)

        async def validate():
            started.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(vector_init, "VectorCoordinator", PendingCoordinator)
        task = asyncio.create_task(vector_init.async_setup_entry(hass, entry))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        coordinator.async_shutdown.assert_awaited_once()
        assert entry.runtime_data is None

    asyncio.run(run())


def test_unload_awaits_start_task_before_shutting_down(monkeypatch):
    hass = _hass()
    entry = _entry()

    async def run():
        started = asyncio.Event()
        cancelled = asyncio.Event()

        class PendingCoordinator(FakeCoordinator):
            def __init__(self, hass, entry):
                super().__init__(hass, entry)
                self.async_shutdown = AsyncMock(side_effect=shutdown)

            async def async_start_runtime(self):
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    await asyncio.sleep(0)
                    cancelled.set()

        async def shutdown():
            assert cancelled.is_set()

        monkeypatch.setattr(vector_init, "VectorCoordinator", PendingCoordinator)
        assert await vector_init.async_setup_entry(hass, entry)
        await started.wait()
        coordinator = entry.runtime_data["coordinator"]
        assert await vector_init.async_unload_entry(hass, entry)
        coordinator.async_shutdown.assert_awaited_once()
        assert entry.runtime_data is None
        assert "vector" not in hass.data
        assert not hass.services._services

    asyncio.run(run())


def test_unsuccessful_platform_unload_preserves_entry(monkeypatch):
    hass = _hass()
    entry = _entry()
    monkeypatch.setattr(vector_init, "VectorCoordinator", FakeCoordinator)

    async def run():
        assert await vector_init.async_setup_entry(hass, entry)
        coordinator = entry.runtime_data["coordinator"]
        hass.config_entries.async_unload_platforms.return_value = False
        assert not await vector_init.async_unload_entry(hass, entry)
        coordinator.async_shutdown.assert_not_awaited()
        assert entry.runtime_data["coordinator"] is coordinator
        assert hass.services.has_service("vector", "say_text")
        hass.config_entries.async_unload_platforms.return_value = True
        assert await vector_init.async_unload_entry(hass, entry)

    asyncio.run(run())
