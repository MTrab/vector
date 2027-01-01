"""Tests for explicitly enabled face management actions."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import homeassistant  # noqa: F401
import pyddlvector
import pytest
from homeassistant.core import HomeAssistant, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components import vector as vector_integration
from custom_components.vector import _async_face_options_updated, _sync_face_services
from custom_components.vector.const import (
    CONF_FACE_MANAGEMENT,
    DOMAIN,
    SERVICE_ADD_FACE,
    SERVICE_DELETE_FACE,
    SERVICE_LIST_FACES,
    SERVICE_RENAME_FACE,
)
from custom_components.vector.coordinator import VectorCoordinator

_SERVICES = (
    SERVICE_LIST_FACES,
    SERVICE_ADD_FACE,
    SERVICE_RENAME_FACE,
    SERVICE_DELETE_FACE,
)


async def _setup(tmp_path, monkeypatch, enabled=False):
    hass = HomeAssistant(str(tmp_path))
    entry = SimpleNamespace(
        entry_id="robot-1", options={CONF_FACE_MANAGEMENT: enabled}, data={}
    )
    with patch("homeassistant.helpers.frame.report_usage"):
        coordinator = VectorCoordinator(hass, entry)
    module = SimpleNamespace(
        fetch_enrolled_faces=AsyncMock(return_value=()),
        enroll_face=AsyncMock(),
        rename_enrolled_face=AsyncMock(),
        delete_enrolled_face=AsyncMock(),
        VectorProtocolError=pyddlvector.VectorProtocolError,
    )
    client = SimpleNamespace(connected=True, disconnect=AsyncMock())
    coordinator._client = client
    coordinator._pyddlvector = module
    entry.runtime_data = {"coordinator": coordinator}
    hass.data[DOMAIN] = {"coordinators": {"robot-1": coordinator}}
    monkeypatch.setattr(
        "custom_components.vector.dr.async_get",
        lambda _: SimpleNamespace(
            async_get=lambda device_id: (
                SimpleNamespace(config_entries={"robot-1"})
                if device_id == "device-1"
                else None
            )
        ),
    )
    _sync_face_services(hass)
    return hass, entry, coordinator, module, client


def _call(hass, service, *, device_id="device-1", **fields):
    return hass.services.async_call(
        DOMAIN,
        service,
        {"device_id": device_id, **fields},
        blocking=True,
        return_response=service == SERVICE_LIST_FACES,
    )


def test_face_services_disabled_by_default(tmp_path, monkeypatch):
    async def run():
        hass, _, coordinator, module, _ = await _setup(tmp_path, monkeypatch)
        assert not any(
            hass.services.has_service(DOMAIN, service) for service in _SERVICES
        )
        with pytest.raises(ServiceValidationError, match="disabled"):
            await coordinator.async_run_face_command(SERVICE_LIST_FACES)
        module.fetch_enrolled_faces.assert_not_awaited()

    asyncio.run(run())


def test_face_list_is_explicit_response_only(tmp_path, monkeypatch):
    async def run():
        hass, _, _, module, client = await _setup(tmp_path, monkeypatch, True)
        module.fetch_enrolled_faces.assert_not_awaited()
        assert (
            hass.services.supports_response(DOMAIN, SERVICE_LIST_FACES)
            == SupportsResponse.ONLY
        )
        assert await _call(hass, SERVICE_LIST_FACES) == {"faces": []}
        module.fetch_enrolled_faces.return_value = (
            SimpleNamespace(face_id=17, name="Fixture-A"),
        )
        assert await _call(hass, SERVICE_LIST_FACES) == {
            "faces": [{"face_id": 17, "name": "Fixture-A"}]
        }
        module.fetch_enrolled_faces.assert_awaited_with(client, timeout=10.0)

    asyncio.run(run())


def test_face_mutations_forward_explicit_fields(tmp_path, monkeypatch):
    async def run():
        hass, _, _, module, client = await _setup(tmp_path, monkeypatch, True)
        assert (
            await _call(hass, SERVICE_ADD_FACE, name="Fixture-A", consent=True) is None
        )
        module.enroll_face.assert_awaited_once_with(client, "Fixture-A", timeout=60.0)
        await _call(hass, SERVICE_RENAME_FACE, face_id=17, new_name="Fixture-B")
        module.rename_enrolled_face.assert_awaited_once_with(
            client, 17, "Fixture-B", timeout=10.0
        )
        await _call(hass, SERVICE_DELETE_FACE, face_id=17)
        module.delete_enrolled_face.assert_awaited_once_with(client, 17, timeout=10.0)
        module.fetch_enrolled_faces.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("face_id", [False, 0, -1, 2147483648, 2.5, "17"])
def test_invalid_face_id_rejected(tmp_path, monkeypatch, face_id):
    async def run():
        hass, _, _, module, _ = await _setup(tmp_path, monkeypatch, True)
        with pytest.raises(vector_integration.vol.Invalid):
            await _call(hass, SERVICE_DELETE_FACE, face_id=face_id)
        module.delete_enrolled_face.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("name", ["", " ", " Fixture-A", "Fixture-A ", 12])
def test_invalid_name_rejected(tmp_path, monkeypatch, name):
    async def run():
        hass, _, _, module, _ = await _setup(tmp_path, monkeypatch, True)
        with pytest.raises(vector_integration.vol.Invalid):
            await _call(hass, SERVICE_ADD_FACE, name=name, consent=True)
        module.enroll_face.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize(
    "fields", [{}, {"consent": False}, {"consent": 1}, {"consent": "true"}]
)
def test_enrollment_requires_explicit_consent(tmp_path, monkeypatch, fields):
    async def run():
        hass, _, _, module, _ = await _setup(tmp_path, monkeypatch, True)
        with pytest.raises(vector_integration.vol.Invalid):
            await _call(hass, SERVICE_ADD_FACE, name="Fixture-A", **fields)
        module.enroll_face.assert_not_awaited()

    asyncio.run(run())


def test_targeting_does_not_fall_back_to_other_devices(tmp_path, monkeypatch):
    async def run():
        hass, _, _, module, _ = await _setup(tmp_path, monkeypatch, True)
        with pytest.raises(ServiceValidationError, match="Unknown device"):
            await _call(hass, SERVICE_LIST_FACES, device_id="other-device")
        module.fetch_enrolled_faces.assert_not_awaited()

    asyncio.run(run())


def test_disable_removes_services_and_prevents_later_actions(tmp_path, monkeypatch):
    async def run():
        hass, entry, coordinator, module, _ = await _setup(tmp_path, monkeypatch, True)
        entry.options[CONF_FACE_MANAGEMENT] = False
        with pytest.raises(ServiceValidationError, match="disabled"):
            await coordinator.async_run_face_command(SERVICE_LIST_FACES)
        await _async_face_options_updated(hass, entry)
        assert not any(
            hass.services.has_service(DOMAIN, service) for service in _SERVICES
        )
        module.fetch_enrolled_faces.assert_not_awaited()
        entry.options[CONF_FACE_MANAGEMENT] = True
        await _async_face_options_updated(hass, entry)
        assert all(hass.services.has_service(DOMAIN, service) for service in _SERVICES)
        module.fetch_enrolled_faces.assert_not_awaited()

    asyncio.run(run())


def test_robot_protocol_errors_and_transport_errors(tmp_path, monkeypatch):
    async def run():
        hass, _, _, module, _ = await _setup(tmp_path, monkeypatch, True)
        module.rename_enrolled_face.side_effect = pyddlvector.VectorProtocolError(
            "Name is already enrolled"
        )
        with pytest.raises(ServiceValidationError, match="Name is already enrolled"):
            await _call(hass, SERVICE_RENAME_FACE, face_id=17, new_name="Fixture-B")
        module.delete_enrolled_face.side_effect = RuntimeError("PRIVATE-DETAIL")
        with pytest.raises(HomeAssistantError, match="request failed") as info:
            await _call(hass, SERVICE_DELETE_FACE, face_id=17)
        assert "PRIVATE-DETAIL" not in str(info.value)
        assert module.rename_enrolled_face.await_count == 1
        assert module.delete_enrolled_face.await_count == 1

    asyncio.run(run())


def test_disconnect_blocks_command_without_reconnect(tmp_path, monkeypatch):
    async def run():
        hass, _, _, module, client = await _setup(tmp_path, monkeypatch, True)
        client.connected = False
        with pytest.raises(HomeAssistantError, match="not connected"):
            await _call(hass, SERVICE_LIST_FACES)
        module.fetch_enrolled_faces.assert_not_awaited()

    asyncio.run(run())


def test_enrollment_serialized_with_behavior_and_cancelled_on_disable(
    tmp_path, monkeypatch
):
    async def run():
        hass, entry, coordinator, module, _ = await _setup(tmp_path, monkeypatch, True)
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def pending(*args, **kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        module.enroll_face.side_effect = pending
        task = asyncio.create_task(
            _call(hass, SERVICE_ADD_FACE, name="Fixture-A", consent=True)
        )
        await started.wait()
        assert coordinator._motor_behavior_lock.locked()
        with pytest.raises(ServiceValidationError, match="already has"):
            await _call(hass, SERVICE_LIST_FACES)
        module.fetch_enrolled_faces.assert_not_awaited()
        entry.options[CONF_FACE_MANAGEMENT] = False
        await _async_face_options_updated(hass, entry)
        with pytest.raises(ServiceValidationError, match="cancelled"):
            await task
        assert cancelled.is_set()
        assert not coordinator._motor_behavior_lock.locked()
        assert not hass.services.has_service(DOMAIN, SERVICE_ADD_FACE)

    asyncio.run(run())


def test_existing_behavior_command_blocks_face_management(tmp_path, monkeypatch):
    async def run():
        hass, _, coordinator, module, _ = await _setup(tmp_path, monkeypatch, True)
        async with coordinator._motor_behavior_lock:
            with pytest.raises(ServiceValidationError, match="already has"):
                await _call(hass, SERVICE_ADD_FACE, name="Fixture-A", consent=True)
        module.enroll_face.assert_not_awaited()

    asyncio.run(run())


def test_client_reset_cancels_active_request_before_disconnect(tmp_path, monkeypatch):
    async def run():
        hass, _, coordinator, module, client = await _setup(tmp_path, monkeypatch, True)
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def pending(*args, **kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        async def disconnect():
            assert cancelled.is_set()

        module.enroll_face.side_effect = pending
        client.disconnect.side_effect = disconnect
        task = asyncio.create_task(
            _call(hass, SERVICE_ADD_FACE, name="Fixture-A", consent=True)
        )
        await started.wait()
        await coordinator._async_reset_client(clear_robot_config=False)
        with pytest.raises(ServiceValidationError, match="cancelled"):
            await task
        client.disconnect.assert_awaited_once()
        assert coordinator._client is None

    asyncio.run(run())


def test_disabled_robot_is_rejected_when_another_is_enabled(tmp_path, monkeypatch):
    async def run():
        hass, _, _, module, _ = await _setup(tmp_path, monkeypatch, True)
        entry = SimpleNamespace(
            entry_id="robot-2", options={CONF_FACE_MANAGEMENT: False}, data={}
        )
        with patch("homeassistant.helpers.frame.report_usage"):
            second = VectorCoordinator(hass, entry)
        second._client = SimpleNamespace(connected=True)
        second._pyddlvector = SimpleNamespace(enroll_face=AsyncMock())
        hass.data[DOMAIN]["coordinators"][entry.entry_id] = second
        monkeypatch.setattr(
            "custom_components.vector.dr.async_get",
            lambda _: SimpleNamespace(
                async_get=lambda device_id: SimpleNamespace(
                    config_entries={
                        {"device-1": "robot-1", "device-2": "robot-2"}[device_id]
                    }
                )
            ),
        )
        _sync_face_services(hass)
        with pytest.raises(ServiceValidationError, match="disabled"):
            await _call(
                hass,
                SERVICE_ADD_FACE,
                device_id="device-2",
                name="Fixture-A",
                consent=True,
            )
        module.enroll_face.assert_not_awaited()
        second._pyddlvector.enroll_face.assert_not_awaited()

    asyncio.run(run())


def test_real_sdk_face_actions_with_mocked_protobuf(tmp_path, monkeypatch):
    from pyddlvector.messaging import protocol

    async def run():
        hass, _, coordinator, _, client = await _setup(tmp_path, monkeypatch, True)
        coordinator._pyddlvector = pyddlvector
        client._face_management_lock = asyncio.Lock()
        records = {17: "Fixture-A"}
        status = protocol.ResponseStatus(code=protocol.ResponseStatus.OK)

        async def list_records(**kwargs):
            return protocol.RequestEnrolledNamesResponse(
                status=status,
                faces=[
                    protocol.LoadedKnownFace(face_id=face_id, name=name)
                    for face_id, name in records.items()
                ],
            )

        async def rename(**kwargs):
            assert records[kwargs["face_id"]] == kwargs["old_name"]
            records[kwargs["face_id"]] = kwargs["new_name"]
            return protocol.UpdateEnrolledFaceByIDResponse(status=status)

        async def delete(**kwargs):
            del records[kwargs["face_id"]]
            return protocol.EraseEnrolledFaceByIDResponse(status=status)

        pending_name = None

        async def prepare(**kwargs):
            nonlocal pending_name
            pending_name = kwargs["name"]
            assert kwargs["observed_id"] == 0
            return protocol.SetFaceToEnrollResponse(status=status)

        async def enroll(**kwargs):
            records[42] = pending_name
            return protocol.EnrollFaceResponse(
                status=status, result=protocol.BEHAVIOR_COMPLETE_STATE
            )

        client.api = SimpleNamespace(
            list_enrolled_faces=AsyncMock(side_effect=list_records),
            rename_enrolled_face=AsyncMock(side_effect=rename),
            erase_enrolled_face=AsyncMock(side_effect=delete),
            set_face_to_enroll=AsyncMock(side_effect=prepare),
            enroll_face=AsyncMock(side_effect=enroll),
        )
        assert await _call(hass, SERVICE_LIST_FACES) == {
            "faces": [{"face_id": 17, "name": "Fixture-A"}]
        }
        await _call(hass, SERVICE_ADD_FACE, name="Fixture-B", consent=True)
        with pytest.raises(ServiceValidationError, match="Name is already enrolled"):
            await _call(hass, SERVICE_RENAME_FACE, face_id=17, new_name="Fixture-B")
        client.api.rename_enrolled_face.assert_not_awaited()
        await _call(hass, SERVICE_RENAME_FACE, face_id=17, new_name="Fixture-C")
        await _call(hass, SERVICE_DELETE_FACE, face_id=42)
        assert await _call(hass, SERVICE_LIST_FACES) == {
            "faces": [{"face_id": 17, "name": "Fixture-C"}]
        }
        client.api.set_face_to_enroll.assert_awaited_once()
        client.api.enroll_face.assert_awaited_once()
        client.api.erase_enrolled_face.assert_awaited_once()

    asyncio.run(run())


def test_unconfirmed_motor_stop_blocks_enrollment(tmp_path, monkeypatch):
    async def run():
        hass, _, coordinator, module, _ = await _setup(tmp_path, monkeypatch, True)
        coordinator._motor_stop_unacknowledged = True
        with pytest.raises(ServiceValidationError, match="Previous motor stop"):
            await _call(hass, SERVICE_ADD_FACE, name="Fixture-A", consent=True)
        module.enroll_face.assert_not_awaited()

    asyncio.run(run())


def test_shutdown_cancels_pending_enrollment_before_disconnect(tmp_path, monkeypatch):
    async def run():
        hass, _, coordinator, module, client = await _setup(tmp_path, monkeypatch, True)
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def pending(*args, **kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        async def disconnect():
            assert cancelled.is_set()

        module.enroll_face.side_effect = pending
        client.disconnect.side_effect = disconnect
        task = asyncio.create_task(
            _call(hass, SERVICE_ADD_FACE, name="Fixture-A", consent=True)
        )
        await started.wait()
        await coordinator.async_shutdown()
        with pytest.raises(ServiceValidationError, match="cancelled"):
            await task
        client.disconnect.assert_awaited_once()
        with pytest.raises(ServiceValidationError, match="disabled"):
            await coordinator.async_run_face_command(SERVICE_LIST_FACES)

    asyncio.run(run())
