"""Tests for the opt-in expert motor actions through the HA service registry."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components import vector as vector_integration
from custom_components.vector import _async_motor_options_updated, _sync_motor_services
from custom_components.vector.const import (
    CONF_EXPERT_MOTOR_CONTROL,
    DOMAIN,
    SERVICE_DRIVE_WHEELS,
    SERVICE_MOVE_HEAD,
    SERVICE_MOVE_LIFT,
    SERVICE_STOP_ALL_MOTORS,
)
from custom_components.vector.coordinator import VectorCoordinator


def _setup(tmp_path, monkeypatch, enabled: bool = True):
    hass = HomeAssistant(str(tmp_path))
    entry = SimpleNamespace(
        entry_id="robot-1",
        options={CONF_EXPERT_MOTOR_CONTROL: enabled},
        data={},
    )
    with patch("homeassistant.helpers.frame.report_usage"):
        coordinator = VectorCoordinator(hass, entry)
    client = SimpleNamespace(
        connected=True,
        motor_stop_unacknowledged=False,
        drive_wheels_for=AsyncMock(),
        move_head_for=AsyncMock(),
        move_lift_for=AsyncMock(),
        stop_motors=AsyncMock(),
        disconnect=AsyncMock(),
    )
    coordinator._client = client
    entry.runtime_data = {"coordinator": coordinator}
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
    _sync_motor_services(hass)
    return hass, entry, coordinator, client


def _wheels(**kwargs):
    return {
        "device_id": "device-1",
        "left_wheel_mmps": 25,
        "right_wheel_mmps": -25,
        "duration": 0.2,
    } | kwargs


def test_motor_services_hidden_by_default_and_enabled_per_robot(tmp_path, monkeypatch):
    async def run():
        hass, entry, coordinator, client = _setup(tmp_path, monkeypatch, enabled=False)
        assert not hass.services.has_service(DOMAIN, SERVICE_DRIVE_WHEELS)
        entry.options[CONF_EXPERT_MOTOR_CONTROL] = True
        await _async_motor_options_updated(hass, entry)
        for service in (
            SERVICE_DRIVE_WHEELS,
            SERVICE_MOVE_HEAD,
            SERVICE_MOVE_LIFT,
            SERVICE_STOP_ALL_MOTORS,
        ):
            assert hass.services.has_service(DOMAIN, service)

        # A registered service still rejects a target that has been disabled.
        entry.options[CONF_EXPERT_MOTOR_CONTROL] = False
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(
                DOMAIN, SERVICE_DRIVE_WHEELS, _wheels(), blocking=True
            )
        client.drive_wheels_for.assert_not_awaited()

        await _async_motor_options_updated(hass, entry)
        assert not hass.services.has_service(DOMAIN, SERVICE_DRIVE_WHEELS)
        await coordinator.async_shutdown()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("service", "parameters", "method"),
    [
        (
            SERVICE_DRIVE_WHEELS,
            {"left_wheel_mmps": 30, "right_wheel_mmps": -30},
            "drive_wheels_for",
        ),
        (SERVICE_MOVE_HEAD, {"speed_rad_per_sec": 0.5}, "move_head_for"),
        (SERVICE_MOVE_LIFT, {"speed_rad_per_sec": -0.5}, "move_lift_for"),
    ],
)
def test_motor_actions_call_bounded_module_helpers(
    tmp_path, monkeypatch, service, parameters, method
):
    async def run():
        hass, _, coordinator, client = _setup(tmp_path, monkeypatch)
        await hass.services.async_call(
            DOMAIN,
            service,
            {"device_id": "device-1", "duration": 0.25, **parameters},
            blocking=True,
        )
        getattr(client, method).assert_awaited_once_with(
            duration=0.25, timeout=1.0, **parameters
        )
        assert coordinator._motor_task is None
        await coordinator.async_shutdown()

    asyncio.run(run())


@pytest.mark.parametrize(
    "invalid",
    [
        {"duration": 0},
        {"duration": 1.1},
        {"duration": float("inf")},
        {"duration": float("nan")},
        {"duration": True},
        {"left_wheel_mmps": 51},
        {"right_wheel_mmps": -51},
        {"left_wheel_mmps": float("nan")},
        {"left_wheel_mmps": False},
        {"device_id": ""},
    ],
)
def test_invalid_motor_values_never_reach_robot(tmp_path, monkeypatch, invalid):
    async def run():
        hass, _, coordinator, client = _setup(tmp_path, monkeypatch)
        with pytest.raises((vector_integration.vol.Invalid, ServiceValidationError)):
            await hass.services.async_call(
                DOMAIN, SERVICE_DRIVE_WHEELS, _wheels(**invalid), blocking=True
            )
        client.drive_wheels_for.assert_not_awaited()
        await coordinator.async_shutdown()

    asyncio.run(run())


def test_stop_cancels_active_command_and_waits_for_cleanup(tmp_path, monkeypatch):
    async def run():
        hass, _, coordinator, client = _setup(tmp_path, monkeypatch)
        started = asyncio.Event()
        stopped = asyncio.Event()
        finish_cleanup = asyncio.Event()

        async def drive(**kwargs):
            started.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()
                await finish_cleanup.wait()

        client.drive_wheels_for.side_effect = drive
        first = asyncio.create_task(
            hass.services.async_call(
                DOMAIN, SERVICE_DRIVE_WHEELS, _wheels(), blocking=True
            )
        )
        await started.wait()
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(
                DOMAIN, SERVICE_DRIVE_WHEELS, _wheels(), blocking=True
            )
        stop = asyncio.create_task(
            hass.services.async_call(
                DOMAIN,
                SERVICE_STOP_ALL_MOTORS,
                {"device_id": "device-1"},
                blocking=True,
            )
        )
        await stopped.wait()
        assert not stop.done()
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(
                DOMAIN, SERVICE_DRIVE_WHEELS, _wheels(), blocking=True
            )
        finish_cleanup.set()
        await asyncio.gather(first, stop)
        assert client.drive_wheels_for.await_count == 1
        client.stop_motors.assert_not_awaited()
        assert coordinator._motor_task is None
        await coordinator.async_shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("reason", ["disabled", "unload", "reset"])
def test_active_command_is_cancelled_before_disconnect(tmp_path, monkeypatch, reason):
    async def run():
        hass, entry, coordinator, client = _setup(tmp_path, monkeypatch)
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def drive(**kwargs):
            started.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()

        async def disconnect():
            assert stopped.is_set()

        client.drive_wheels_for.side_effect = drive
        client.disconnect.side_effect = disconnect
        first = asyncio.create_task(
            hass.services.async_call(
                DOMAIN, SERVICE_DRIVE_WHEELS, _wheels(), blocking=True
            )
        )
        await started.wait()
        if reason == "disabled":
            entry.options[CONF_EXPERT_MOTOR_CONTROL] = False
            await _async_motor_options_updated(hass, entry)
            assert not hass.services.has_service(DOMAIN, SERVICE_DRIVE_WHEELS)
        elif reason == "reset":
            await coordinator._async_reset_client(clear_robot_config=False)
        else:
            await coordinator.async_shutdown()
        await first
        assert stopped.is_set()
        assert coordinator._motor_task is None
        await coordinator.async_shutdown()

    asyncio.run(run())


def test_disconnected_or_failed_robot_never_reconnects_or_retries(
    tmp_path, monkeypatch
):
    async def run():
        hass, _, coordinator, client = _setup(tmp_path, monkeypatch)
        coordinator._async_get_client = AsyncMock()
        client.connected = False
        with pytest.raises(HomeAssistantError, match="not connected"):
            await hass.services.async_call(
                DOMAIN, SERVICE_DRIVE_WHEELS, _wheels(), blocking=True
            )
        client.drive_wheels_for.assert_not_awaited()
        client.connected = True
        client.drive_wheels_for.side_effect = RuntimeError("UNAUTHENTICATED")
        with pytest.raises(HomeAssistantError, match="UNAUTHENTICATED"):
            await hass.services.async_call(
                DOMAIN, SERVICE_DRIVE_WHEELS, _wheels(), blocking=True
            )
        assert client.drive_wheels_for.await_count == 1
        coordinator._async_get_client.assert_not_awaited()
        await coordinator.async_shutdown()

    asyncio.run(run())


def test_idle_stop_uses_module_without_granting_motion(tmp_path, monkeypatch):
    async def run():
        hass, _, coordinator, client = _setup(tmp_path, monkeypatch)
        await hass.services.async_call(
            DOMAIN, SERVICE_STOP_ALL_MOTORS, {"device_id": "device-1"}, blocking=True
        )
        client.stop_motors.assert_awaited_once_with(timeout=1.0)
        client.drive_wheels_for.assert_not_awaited()
        await coordinator.async_shutdown()

    asyncio.run(run())


def test_unconfirmed_stop_interlock_survives_client_reset(tmp_path, monkeypatch):
    async def run():
        hass, _, coordinator, client = _setup(tmp_path, monkeypatch)

        async def unconfirmed(**kwargs):
            client.motor_stop_unacknowledged = True
            raise RuntimeError("Stop was not acknowledged")

        client.drive_wheels_for.side_effect = unconfirmed
        with pytest.raises(HomeAssistantError, match="not acknowledged"):
            await hass.services.async_call(
                DOMAIN, SERVICE_DRIVE_WHEELS, _wheels(), blocking=True
            )
        await coordinator._async_reset_client(clear_robot_config=False)
        replacement = SimpleNamespace(
            connected=True,
            motor_stop_unacknowledged=False,
            drive_wheels_for=AsyncMock(),
            move_head_for=AsyncMock(),
            move_lift_for=AsyncMock(),
            stop_motors=AsyncMock(),
            disconnect=AsyncMock(),
        )
        coordinator._client = replacement
        with pytest.raises(ServiceValidationError, match="stop"):
            await hass.services.async_call(
                DOMAIN, SERVICE_DRIVE_WHEELS, _wheels(), blocking=True
            )
        replacement.drive_wheels_for.assert_not_awaited()
        await hass.services.async_call(
            DOMAIN, SERVICE_STOP_ALL_MOTORS, {"device_id": "device-1"}, blocking=True
        )
        await hass.services.async_call(
            DOMAIN, SERVICE_DRIVE_WHEELS, _wheels(), blocking=True
        )
        replacement.drive_wheels_for.assert_awaited_once()
        await coordinator.async_shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("release_early", [False, True])
def test_service_runs_actual_module_with_mocked_robot(
    tmp_path, monkeypatch, release_early
):
    """Use the actual module protocol path without opening a socket."""
    from pyddlvector import RobotConfig, VectorClient
    from pyddlvector.messaging import protocol

    async def run():
        hass, _, coordinator, _ = _setup(tmp_path, monkeypatch)
        events = []
        command_sent = asyncio.Event()
        responses = asyncio.Queue()
        status = protocol.ResponseStatus(
            code=protocol.ResponseStatus.REQUEST_PROCESSING
        )

        class Stream:
            closed = False

            async def write(self, request):
                field = request.WhichOneof("request_type")
                events.append(field)
                if field == "control_request":
                    assert (
                        request.control_request.priority
                        == protocol.ControlRequest.DEFAULT
                    )
                    responses.put_nowait(
                        protocol.BehaviorControlResponse(
                            control_granted_response=protocol.ControlGrantedResponse()
                        )
                    )
                elif field == "control_release":
                    responses.put_nowait(
                        protocol.BehaviorControlResponse(
                            control_lost_event=protocol.ControlLostResponse()
                        )
                    )

            async def read(self):
                return await responses.get()

            def done(self):
                return self.closed

            async def done_writing(self):
                events.append("done_writing")

            def cancel(self):
                self.closed = True
                events.append("cancel")

        stream = Stream()

        async def drive(request, *, timeout):
            assert request.left_wheel_mmps == 25
            assert request.right_wheel_mmps == -25
            assert request.left_wheel_mmps2 == 200
            assert request.right_wheel_mmps2 == 200
            events.append("DriveWheels")
            command_sent.set()
            return protocol.DriveWheelsResponse(status=status)

        async def stop(request, *, timeout):
            assert isinstance(request, protocol.StopAllMotorsRequest)
            events.append("StopAllMotors")
            return protocol.StopAllMotorsResponse(status=status)

        stub = SimpleNamespace(
            BehaviorControl=lambda: stream, DriveWheels=drive, StopAllMotors=stop
        )
        client = VectorClient(
            RobotConfig(
                serial=None,
                name="Vector-TEST",
                ip="127.0.0.1",
                guid="mock",
                cert_pem=b"mock",
            ),
            stub_factory=lambda _channel: stub,
        )
        client._channel = SimpleNamespace(close=AsyncMock())
        client._stub = stub
        coordinator._client = client
        call = asyncio.create_task(
            hass.services.async_call(
                DOMAIN,
                SERVICE_DRIVE_WHEELS,
                _wheels(duration=1 if release_early else 0.05),
                blocking=True,
            )
        )
        await command_sent.wait()
        assert not call.done()
        if release_early:
            await hass.services.async_call(
                DOMAIN,
                SERVICE_STOP_ALL_MOTORS,
                {"device_id": "device-1"},
                blocking=True,
            )
        await call
        assert events == [
            "control_request",
            "DriveWheels",
            "StopAllMotors",
            "control_release",
            "done_writing",
            "cancel",
        ]
        assert not client.motor_stop_unacknowledged
        await coordinator.async_shutdown()

    asyncio.run(run())
