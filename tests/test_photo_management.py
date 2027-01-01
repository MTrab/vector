"""Tests for opt-in Vector photo management."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import homeassistant  # noqa: F401
import pyddlvector
import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from pyddlvector.messaging import protocol

from custom_components import vector as vector_integration
from custom_components.vector import _async_photo_options_updated, _sync_photo_service
from custom_components.vector.const import (
    CONF_PHOTO_MANAGEMENT,
    DOMAIN,
    SERVICE_DELETE_PHOTO,
)
from custom_components.vector.coordinator import VectorCoordinator
from custom_components.vector.sensor import VectorPhotoCountSensor, async_setup_entry


async def _setup(tmp_path, monkeypatch, enabled=False):
    hass = HomeAssistant(str(tmp_path))
    entry = SimpleNamespace(
        entry_id="robot-1", options={CONF_PHOTO_MANAGEMENT: enabled}, data={}
    )
    with patch("homeassistant.helpers.frame.report_usage"):
        coordinator = VectorCoordinator(hass, entry)
    module = SimpleNamespace(fetch_photo_ids=AsyncMock(), delete_photo=AsyncMock())
    client = SimpleNamespace(connected=True, disconnect=AsyncMock())
    coordinator._client = client
    coordinator._pyddlvector = module
    coordinator._async_get_client = AsyncMock(return_value=(client, object()))
    coordinator._async_read_battery_state = AsyncMock(
        return_value=(3.9, "nominal", True)
    )
    coordinator._async_read_lifetime_stats = AsyncMock(return_value=None)
    coordinator._async_load_initial_settings = AsyncMock()
    coordinator.async_update_listeners = Mock()
    entry.runtime_data = {
        "coordinator": coordinator,
        "photo_management_at_setup": enabled,
    }
    hass.data[DOMAIN] = {"coordinators": {"robot-1": coordinator}}
    monkeypatch.setattr(
        "custom_components.vector.dr.async_get",
        lambda _hass: SimpleNamespace(
            async_get=lambda device_id: (
                SimpleNamespace(config_entries={"robot-1"})
                if device_id == "device-1"
                else None
            )
        ),
    )
    _sync_photo_service(hass)
    entities = []
    await async_setup_entry(hass, entry, entities.extend)
    sensor = next(
        (entity for entity in entities if isinstance(entity, VectorPhotoCountSensor)),
        None,
    )
    return hass, entry, coordinator, module, client, sensor


def _delete(hass, photo_id=7, device_id="device-1"):
    return hass.services.async_call(
        DOMAIN,
        SERVICE_DELETE_PHOTO,
        {"device_id": device_id, "photo_id": photo_id},
        blocking=True,
    )


def test_disabled_by_default_has_no_polling_sensor_or_service(tmp_path, monkeypatch):
    async def run():
        hass, _, coordinator, module, _, sensor = await _setup(tmp_path, monkeypatch)
        assert sensor is None
        assert not hass.services.has_service(DOMAIN, SERVICE_DELETE_PHOTO)
        await coordinator._async_update_data()
        module.fetch_photo_ids.assert_not_awaited()
        with pytest.raises(ServiceValidationError):
            await coordinator.async_delete_photo(7)
        module.delete_photo.assert_not_awaited()

    asyncio.run(run())


def test_options_reload_on_photo_toggle_and_remove_service(tmp_path, monkeypatch):
    async def run():
        hass, entry, _, module, _, _ = await _setup(tmp_path, monkeypatch)
        hass.config_entries = SimpleNamespace(async_reload=AsyncMock())
        entry.options[CONF_PHOTO_MANAGEMENT] = True
        await _async_photo_options_updated(hass, entry)
        hass.config_entries.async_reload.assert_awaited_once_with(entry.entry_id)

        # Simulate the reloaded entry; later disabling removes its service immediately.
        entry.runtime_data["photo_management_at_setup"] = True
        _sync_photo_service(hass)
        assert hass.services.has_service(DOMAIN, SERVICE_DELETE_PHOTO)
        entry.options[CONF_PHOTO_MANAGEMENT] = False
        with pytest.raises(ServiceValidationError):
            await _delete(hass)
        module.delete_photo.assert_not_awaited()
        await _async_photo_options_updated(hass, entry)
        assert not hass.services.has_service(DOMAIN, SERVICE_DELETE_PHOTO)
        assert hass.config_entries.async_reload.await_count == 2

    asyncio.run(run())


def test_photo_count_and_ids_refresh_on_telemetry_ticks(tmp_path, monkeypatch):
    async def run():
        _, _, coordinator, module, client, sensor = await _setup(
            tmp_path, monkeypatch, True
        )
        assert sensor is not None
        assert sensor.native_value is None
        assert not sensor.available
        module.fetch_photo_ids.side_effect = [(), (2, 7, 42), TimeoutError()]
        await coordinator._async_update_data()
        assert sensor.available
        assert sensor.native_value == 0
        assert sensor.extra_state_attributes == {"photo_ids": []}
        await coordinator._async_update_data()
        assert sensor.native_value == 3
        assert sensor.extra_state_attributes == {"photo_ids": [2, 7, 42]}
        await coordinator._async_update_data()
        assert sensor.native_value is None
        assert not sensor.available
        assert sensor.extra_state_attributes is None
        assert coordinator.battery_volts == 3.9
        assert module.fetch_photo_ids.await_count == 3
        module.fetch_photo_ids.assert_awaited_with(client, timeout=10.0)

    asyncio.run(run())


def test_delete_service_refreshes_count_and_requires_correct_device(
    tmp_path, monkeypatch
):
    async def run():
        hass, _, coordinator, module, client, sensor = await _setup(
            tmp_path, monkeypatch, True
        )
        module.fetch_photo_ids.side_effect = [(2, 7), (2,)]
        await coordinator._async_update_data()
        with pytest.raises(ServiceValidationError):
            await _delete(hass, device_id="other")
        module.delete_photo.assert_not_awaited()
        await _delete(hass)
        module.delete_photo.assert_awaited_once_with(client, 7, timeout=10.0)
        assert sensor.native_value == 1
        assert sensor.extra_state_attributes == {"photo_ids": [2]}
        coordinator.async_update_listeners.assert_called_once_with()

    asyncio.run(run())


@pytest.mark.parametrize("photo_id", [-1, 4294967296, True, 2.5, "7"])
def test_invalid_photo_id_is_rejected_without_rpc(tmp_path, monkeypatch, photo_id):
    async def run():
        hass, _, _, module, _, _ = await _setup(tmp_path, monkeypatch, True)
        with pytest.raises(vector_integration.vol.Invalid):
            await _delete(hass, photo_id=photo_id)
        module.delete_photo.assert_not_awaited()

    asyncio.run(run())


def test_delete_failure_is_reported_not_retried_and_invalidates_count(
    tmp_path, monkeypatch
):
    async def run():
        hass, _, coordinator, module, _, sensor = await _setup(
            tmp_path, monkeypatch, True
        )
        module.fetch_photo_ids.return_value = (7,)
        await coordinator._async_update_data()
        module.delete_photo.side_effect = TimeoutError("Robot did not respond")
        with pytest.raises(HomeAssistantError, match="photo deletion failed"):
            await _delete(hass)
        assert sensor.native_value is None
        assert module.delete_photo.await_count == 1
        assert module.fetch_photo_ids.await_count == 1

    asyncio.run(run())


def test_successful_deletion_with_failed_refresh_keeps_unknown_count(
    tmp_path, monkeypatch
):
    async def run():
        hass, _, coordinator, module, _, sensor = await _setup(
            tmp_path, monkeypatch, True
        )
        module.fetch_photo_ids.side_effect = [(7,), TimeoutError()]
        await coordinator._async_update_data()
        await _delete(hass)
        assert sensor.native_value is None
        assert not sensor.available
        assert module.delete_photo.await_count == 1

    asyncio.run(run())


def test_poll_and_delete_serialized_and_disable_discards_old_result(
    tmp_path, monkeypatch
):
    async def run():
        hass, entry, coordinator, module, _, sensor = await _setup(
            tmp_path, monkeypatch, True
        )
        polling = asyncio.Event()
        release_poll = asyncio.Event()

        async def fetch(*args, **kwargs):
            polling.set()
            await release_poll.wait()
            return (7,)

        module.fetch_photo_ids.side_effect = fetch
        poll = asyncio.create_task(coordinator._async_update_data())
        await polling.wait()
        deletion = asyncio.create_task(_delete(hass))
        await asyncio.sleep(0)
        module.delete_photo.assert_not_awaited()
        entry.options[CONF_PHOTO_MANAGEMENT] = False
        release_poll.set()
        await poll
        with pytest.raises(ServiceValidationError):
            await deletion
        module.delete_photo.assert_not_awaited()
        assert sensor.native_value is None

    asyncio.run(run())


def test_service_uses_actual_module_and_protobuf_responses(tmp_path, monkeypatch):
    async def run():
        hass, _, coordinator, _, client, sensor = await _setup(
            tmp_path, monkeypatch, True
        )
        coordinator._pyddlvector = pyddlvector

        def photos(*ids):
            return protocol.PhotosInfoResponse(
                status=protocol.ResponseStatus(code=protocol.ResponseStatus.OK),
                photo_infos=[protocol.PhotoInfo(photo_id=photo_id) for photo_id in ids],
            )

        client.api = SimpleNamespace(
            list_photos=AsyncMock(side_effect=[photos(0, 7), photos(0)]),
            delete_photo=AsyncMock(
                return_value=protocol.DeletePhotoResponse(
                    status=protocol.ResponseStatus(code=protocol.ResponseStatus.OK),
                    success=True,
                )
            ),
        )
        await coordinator._async_update_data()
        assert sensor.extra_state_attributes == {"photo_ids": [0, 7]}
        await _delete(hass)
        assert sensor.native_value == 1
        assert sensor.extra_state_attributes == {"photo_ids": [0]}
        client.api.delete_photo.assert_awaited_once_with(photo_id=7, timeout=10.0)
        client.api.delete_photo.return_value = protocol.DeletePhotoResponse(
            status=protocol.ResponseStatus(code=protocol.ResponseStatus.OK),
            success=False,
        )
        with pytest.raises(HomeAssistantError, match="could not delete photo"):
            await _delete(hass, 0)
        assert not sensor.available
        assert client.api.delete_photo.await_count == 2

    asyncio.run(run())


def test_cancelled_deletion_invalidates_count_and_is_not_retried(tmp_path, monkeypatch):
    async def run():
        _, _, coordinator, module, _, sensor = await _setup(tmp_path, monkeypatch, True)
        module.fetch_photo_ids.return_value = (7,)
        await coordinator._async_update_data()
        started = asyncio.Event()

        async def delete(*args, **kwargs):
            started.set()
            await asyncio.Future()

        module.delete_photo.side_effect = delete
        deletion = asyncio.create_task(coordinator.async_delete_photo(7))
        await started.wait()
        deletion.cancel()
        with pytest.raises(asyncio.CancelledError):
            await deletion
        assert sensor.native_value is None
        assert module.delete_photo.await_count == 1
        assert module.fetch_photo_ids.await_count == 1

    asyncio.run(run())


def test_service_never_deletes_photos_on_a_disabled_robot(tmp_path, monkeypatch):
    async def run():
        hass, _, _, module, _, _ = await _setup(tmp_path, monkeypatch, True)
        entry = SimpleNamespace(
            entry_id="robot-2", options={CONF_PHOTO_MANAGEMENT: False}, data={}
        )
        with patch("homeassistant.helpers.frame.report_usage"):
            second = VectorCoordinator(hass, entry)
        second._client = SimpleNamespace(connected=True)
        second._pyddlvector = SimpleNamespace(delete_photo=AsyncMock())
        hass.data[DOMAIN]["coordinators"][entry.entry_id] = second
        monkeypatch.setattr(
            "custom_components.vector.dr.async_get",
            lambda _hass: SimpleNamespace(
                async_get=lambda device_id: SimpleNamespace(
                    config_entries={
                        {"device-1": "robot-1", "device-2": "robot-2"}[device_id]
                    }
                )
            ),
        )
        assert hass.services.has_service(DOMAIN, SERVICE_DELETE_PHOTO)
        with pytest.raises(ServiceValidationError, match="disabled"):
            await _delete(hass, device_id="device-2")
        second._pyddlvector.delete_photo.assert_not_awaited()
        module.delete_photo.assert_not_awaited()

    asyncio.run(run())


def test_shutdown_waits_for_dispatched_delete_and_does_not_refresh(
    tmp_path, monkeypatch
):
    async def run():
        hass, _, coordinator, module, client, _ = await _setup(
            tmp_path, monkeypatch, True
        )
        started = asyncio.Event()
        release = asyncio.Event()

        async def delete(*args, **kwargs):
            started.set()
            await release.wait()

        module.delete_photo.side_effect = delete
        deletion = asyncio.create_task(_delete(hass))
        await started.wait()
        shutdown = asyncio.create_task(coordinator.async_shutdown())
        await asyncio.sleep(0)
        client.disconnect.assert_not_awaited()
        release.set()
        await deletion
        await shutdown
        client.disconnect.assert_awaited_once()
        module.delete_photo.assert_awaited_once()
        module.fetch_photo_ids.assert_not_awaited()
        assert coordinator.photo_ids is None

    asyncio.run(run())
