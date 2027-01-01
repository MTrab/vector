"""Tests for Vector coordinator behavior."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.vector import coordinator
from custom_components.vector.coordinator import (
    VectorCoordinator,
    _battery_percentage_from_wirepod_curve,
    _derive_activity_from_robot_state,
    _extract_camera_frame_bytes,
    _extract_robot_telemetry_snapshot,
    _is_unauthenticated_error,
    _normalize_activity_state,
    _normalize_battery_level_name,
    _normalize_stimulation_snapshot,
    _resolve_provision_mode,
)


def _state(**kwargs):
    defaults = {
        "status": 0,
        "left_wheel_speed_mmps": 0.0,
        "right_wheel_speed_mmps": 0.0,
        "touch_data": SimpleNamespace(is_being_touched=False),
        "carrying_object_id": -1,
    }
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


def test_telemetry_refresh_keeps_newer_push_charging_state() -> None:
    """Keep charging changes received during a poll."""

    async def run() -> None:
        with patch("homeassistant.helpers.frame.report_usage"):
            vector = VectorCoordinator(Mock(), SimpleNamespace(entry_id="vector-entry", options={}))
        battery_started = asyncio.Event()
        finish_battery = asyncio.Event()
        vector._async_get_client = AsyncMock(return_value=(object(), object()))

        async def read_battery(*_args):
            battery_started.set()
            await finish_battery.wait()
            return 4.10, "nominal", False

        first_stats = SimpleNamespace(
            days_alive=1,
            reacted_to_trigger_word=2,
            utility_features_used=3,
            seconds_petted=4,
            distance_moved_cm=5,
        )
        vector._async_read_lifetime_stats = AsyncMock(
            side_effect=[
                first_stats,
                SimpleNamespace(**(vars(first_stats) | {"days_alive": 2})),
            ]
        )
        vector._async_read_firmware_version = AsyncMock(return_value="firmware")
        vector._async_read_master_volume = AsyncMock(return_value="medium")
        vector._async_read_eye_color = AsyncMock(return_value=None)
        vector._async_read_battery_state = AsyncMock(return_value=(3.70, "low", False))
        await vector._async_update_data()
        assert vector.battery_volts == 3.70
        assert vector.days_alive == 1

        vector._async_read_battery_state.side_effect = read_battery
        refresh = asyncio.create_task(vector._async_update_data())
        await battery_started.wait()
        vector._latest_robot_state = object()
        vector.is_charging = True
        finish_battery.set()
        await refresh

        assert vector.battery_percent == 100
        assert vector.is_charging is True
        assert vector.days_alive == 2
        vector._async_read_firmware_version.assert_awaited_once()
        vector._async_read_master_volume.assert_awaited_once()
        vector._async_read_eye_color.assert_awaited_once()

    asyncio.run(run())


def test_telemetry_poll_runs_independently_and_stops_on_shutdown(monkeypatch) -> None:
    """Polling runs alongside push updates and is cancelled on unload."""

    async def run() -> None:
        hass = Mock()
        hass.async_create_background_task.side_effect = asyncio.create_task
        entry = SimpleNamespace(entry_id="vector-entry", pref_disable_polling=False, options={})
        with patch("homeassistant.helpers.frame.report_usage"):
            vector = VectorCoordinator(hass, entry)
        vector.battery_percent = 50
        vector.firmware_version = "firmware"
        vector.async_refresh = AsyncMock()
        vector.async_start_event_listener = AsyncMock()
        tick = asyncio.Semaphore(0)
        timer_started = asyncio.Event()

        async def sleep(delay):
            assert delay == 300
            timer_started.set()
            await tick.acquire()

        monkeypatch.setattr(
            coordinator,
            "asyncio",
            SimpleNamespace(
                sleep=sleep,
                wait_for=asyncio.wait_for,
                CancelledError=asyncio.CancelledError,
            ),
        )
        await vector.async_start_runtime()
        task = vector._telemetry_poll_task
        await timer_started.wait()
        vector.async_set_updated_data(None)
        tick.release()
        await asyncio.sleep(0)
        assert vector.async_refresh.await_count == 2

        entry.pref_disable_polling = True
        tick.release()
        await asyncio.sleep(0)
        assert vector.async_refresh.await_count == 2

        await vector.async_shutdown()
        assert task.cancelled()
        assert vector._telemetry_poll_task is None

    asyncio.run(run())


def test_event_stream_publishes_and_throttles_sightings() -> None:
    """Publish eligible face and cube observations from one shared stream."""
    light_cube_type = 2
    charger_type = 6

    def event_response(event_type: str, **payload) -> SimpleNamespace:
        return SimpleNamespace(
            HasField=lambda field: field == "event",
            event=SimpleNamespace(WhichOneof=lambda _: event_type, **payload),
        )

    def observed_face(name: str, face_id: int) -> SimpleNamespace:
        return event_response(
            "robot_observed_face",
            robot_observed_face=SimpleNamespace(name=name, face_id=face_id),
        )

    def observed_object(object_type: int, object_id: int) -> SimpleNamespace:
        return event_response(
            "object_event",
            object_event=SimpleNamespace(
                WhichOneof=lambda _: "robot_observed_object",
                robot_observed_object=SimpleNamespace(
                    object_type=object_type, object_id=object_id
                ),
            ),
        )

    async def run() -> None:
        observations = iter(
            [
                (0, observed_face(" ", -1)),
                (0, observed_face(" Alex ", 1)),
                (0, observed_object(charger_type, 1)),
                (
                    0,
                    event_response(
                        "object_event",
                        object_event=SimpleNamespace(
                            WhichOneof=lambda _: "object_tapped"
                        ),
                    ),
                ),
                (0, observed_object(light_cube_type, 1)),
                (1, observed_face("Alex", 1)),
                (1, observed_object(light_cube_type, 1)),
                (1, observed_face("Sam", 2)),
                (1, observed_object(light_cube_type, 2)),
                (59, observed_face("Alex", 1)),
                (59, observed_object(light_cube_type, 1)),
                (60, observed_face("Alex", 1)),
                (60, observed_object(light_cube_type, 1)),
            ]
        )
        now = 0

        async def read():
            nonlocal now
            observation = next(observations, None)
            if observation is None:
                raise asyncio.CancelledError
            now, response = observation
            return response

        stream = Mock(read=read)
        hass = Mock()
        hass.async_create_background_task.side_effect = asyncio.create_task
        entry = SimpleNamespace(entry_id="vector-entry", options={})
        with patch("homeassistant.helpers.frame.report_usage"):
            vector = VectorCoordinator(hass, entry)
        client = SimpleNamespace(
            stub=SimpleNamespace(EventStream=Mock(return_value=stream))
        )
        messaging = SimpleNamespace(
            protocol=SimpleNamespace(
                EventRequest=Mock(), BLOCK_LIGHTCUBE1=light_cube_type
            )
        )
        vector._async_get_client = AsyncMock(return_value=(client, messaging))

        with (
            patch.object(
                coordinator,
                "time",
                SimpleNamespace(monotonic=lambda: now),
            ),
            pytest.raises(asyncio.CancelledError),
        ):
            await asyncio.gather(
                vector.async_start_event_listener(), vector.async_start_event_listener()
            )
            await vector._event_listener_task

        alex = call(
            "vector_face_seen",
            {"name": "Alex", "face_id": 1, "entry_id": entry.entry_id},
        )
        sam = call(
            "vector_face_seen",
            {"name": "Sam", "face_id": 2, "entry_id": entry.entry_id},
        )
        first_cube = call(
            "vector_cube_seen", {"object_id": 1, "entry_id": entry.entry_id}
        )
        second_cube = call(
            "vector_cube_seen", {"object_id": 2, "entry_id": entry.entry_id}
        )
        assert hass.bus.async_fire.call_args_list == [
            alex,
            first_cube,
            sam,
            second_cube,
            alex,
            first_cube,
        ]
        hass.async_create_background_task.assert_called_once()
        stream.cancel.assert_called_once_with()

    asyncio.run(run())


def test_event_listener_reopens_stream_after_read_timeout() -> None:
    """A quiet stream should be replaced instead of ending the listener."""

    class QuietStream:
        """Mimic a grpc.aio stream, where cancelling a read cancels the call."""

        def __init__(self) -> None:
            self.cancelled = False

        async def read(self):
            if self.cancelled:
                raise asyncio.CancelledError
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cancelled = True
                raise

        def cancel(self) -> None:
            self.cancelled = True

    async def run() -> None:
        face_seen = asyncio.Event()
        face = SimpleNamespace(name="Alex", face_id=1)
        event = SimpleNamespace(
            WhichOneof=lambda _: "robot_observed_face", robot_observed_face=face
        )
        response = SimpleNamespace(HasField=lambda _: True, event=event)

        async def read_active():
            if face_seen.is_set():
                await asyncio.Event().wait()
            return response

        quiet_stream = QuietStream()
        active_stream = Mock(read=read_active)
        event_stream = Mock(side_effect=[quiet_stream, active_stream])
        hass = Mock()
        hass.async_create_background_task.side_effect = asyncio.create_task
        with patch("homeassistant.helpers.frame.report_usage"):
            vector = VectorCoordinator(hass, SimpleNamespace(entry_id="vector-entry", options={}))
        vector._async_get_client = AsyncMock(
            return_value=(
                SimpleNamespace(stub=SimpleNamespace(EventStream=event_stream)),
                SimpleNamespace(
                    protocol=SimpleNamespace(EventRequest=Mock(), BLOCK_LIGHTCUBE1=1)
                ),
            )
        )
        vector._fire_face_seen = Mock(side_effect=lambda _: face_seen.set())

        with patch.object(coordinator, "_STREAM_READ_TIMEOUT_SECONDS", 0.05):
            await vector.async_start_event_listener()
            listener = vector._event_listener_task
            seen = asyncio.create_task(face_seen.wait())
            await asyncio.wait(
                {listener, seen}, timeout=5, return_when=asyncio.FIRST_COMPLETED
            )
            try:
                assert not listener.done()
                assert face_seen.is_set()
                assert quiet_stream.cancelled
                assert event_stream.call_count == 2
            finally:
                seen.cancel()
                listener.cancel()
                await asyncio.gather(seen, listener, return_exceptions=True)

        active_stream.cancel.assert_called_once_with()

    asyncio.run(run())


def test_derive_activity_sleeping_from_calm_power_mode() -> None:
    """Robot in calm power mode should map to sleeping."""
    robot_state = _state(status=0x400)

    assert _derive_activity_from_robot_state(robot_state) == "sleeping"


def test_derive_activity_moving_from_wheel_speed() -> None:
    """Wheel speed should map to moving."""
    robot_state = _state(left_wheel_speed_mmps=24.0, right_wheel_speed_mmps=18.0)

    assert _derive_activity_from_robot_state(robot_state) == "moving"


def test_derive_activity_charging() -> None:
    """Charging bit should map to charging."""
    robot_state = _state(status=0x2000)

    assert _derive_activity_from_robot_state(robot_state) == "charging"


def test_normalize_activity_state_new_labels() -> None:
    """New pyddlvector activity labels should map to sensor state keys."""
    assert _normalize_activity_state("Falling") == "falling"
    assert _normalize_activity_state("Cliff detected") == "cliff_detected"
    assert _normalize_activity_state("Being held") == "being_held"
    assert _normalize_activity_state("Picked up") == "picked_up"
    assert _normalize_activity_state("Exploring from charger") == "exploring_from_charger"
    assert _normalize_activity_state("Looking for faces") == "looking_for_faces"
    assert _normalize_activity_state("Looking for charger") == "looking_for_charger"
    assert _normalize_activity_state("Picking or placing object") == "picking_or_placing_object"
    assert _normalize_activity_state("Carrying an object") == "carrying_object"
    assert _normalize_activity_state("Button pressed") == "button_pressed"
    assert _normalize_activity_state("Ready") == "ready"
    assert _normalize_activity_state("Idle / standing still") == "idle"


def test_normalize_battery_level_name() -> None:
    """Battery enum names should normalize to simple lowercase values."""
    assert _normalize_battery_level_name("BATTERY_LEVEL_NOMINAL") == "nominal"


def test_battery_percentage_from_wirepod_curve() -> None:
    """Battery percentage should follow wire-pod voltage curve."""
    assert _battery_percentage_from_wirepod_curve(4.10) == 100
    assert _battery_percentage_from_wirepod_curve(3.85) == 80
    assert _battery_percentage_from_wirepod_curve(3.50) == 0
    assert _battery_percentage_from_wirepod_curve(0.0) == 70


def test_normalize_stimulation_snapshot() -> None:
    """Stimulation payload should normalize into immutable snapshot tuple."""
    payload = SimpleNamespace(
        value=0.42,
        velocity=0.11,
        accel=-0.03,
        value_before_event=0.39,
        min_value=0.0,
        max_value=1.0,
        emotion_events=[" Frustrated ", "", "Excited"],
    )

    snapshot = _normalize_stimulation_snapshot(payload)

    assert snapshot == (0.42, 0.11, -0.03, 0.39, 0.0, 1.0, ("Frustrated", "Excited"))


def test_extract_camera_frame_bytes_fallback_jpeg() -> None:
    """JPEG encodings should be extracted even without module helper."""
    response = SimpleNamespace(image_encoding=7, data=b"\xff\xd8\xff")
    assert _extract_camera_frame_bytes(None, response) == b"\xff\xd8\xff"


def test_extract_robot_telemetry_snapshot_from_pyddlvector_helper() -> None:
    """Telemetry helper should use pyddlvector extract_robot_telemetry when available."""
    telemetry = SimpleNamespace(
        roll_rad=0.11,
        pitch_rad=-0.22,
        yaw_rad=1.57,
        lift_height_mm=33.3,
    )
    pyddlvector = SimpleNamespace(extract_robot_telemetry=lambda _state: telemetry)

    assert _extract_robot_telemetry_snapshot(pyddlvector, None, object()) == (
        0.11,
        -0.22,
        1.57,
        33.3,
    )


def test_extract_robot_telemetry_snapshot_fallback_without_helper() -> None:
    """Fallback should still expose pitch/yaw/lift from robot_state payload."""
    robot_state = SimpleNamespace(
        pose_pitch_rad=0.3,
        pose_angle_rad=-0.4,
        lift_height_mm=55.0,
    )

    assert _extract_robot_telemetry_snapshot(None, None, robot_state) == (
        None,
        0.3,
        -0.4,
        55.0,
    )


def test_extract_robot_telemetry_snapshot_uses_filter_process() -> None:
    """Telemetry filter should be able to suppress noisy updates."""

    class FakeFilter:
        def __init__(self) -> None:
            self.calls = 0

        def process(self, telemetry):  # type: ignore[no-untyped-def]
            self.calls += 1
            if self.calls == 1:
                return telemetry
            return None

    telemetry = SimpleNamespace(
        roll_rad=0.2,
        pitch_rad=0.1,
        yaw_rad=-0.3,
        lift_height_mm=44.0,
    )
    pyddlvector = SimpleNamespace(extract_robot_telemetry=lambda _state: telemetry)
    telemetry_filter = FakeFilter()

    first = _extract_robot_telemetry_snapshot(pyddlvector, telemetry_filter, object())
    second = _extract_robot_telemetry_snapshot(pyddlvector, telemetry_filter, object())

    assert first == (0.2, 0.1, -0.3, 44.0)
    assert second == (None, None, None, None)


def test_validate_connection_sets_firmware_version() -> None:
    """Setup validation should preload firmware for device info registration."""
    import asyncio

    coordinator = object.__new__(VectorCoordinator)
    coordinator.firmware_version = None

    client = object()
    messaging = object()

    async def _fake_get_client(_attempt=None):
        return client, messaging

    async def _fake_read_battery_state(_client, _messaging):  # type: ignore[no-untyped-def]
        return 3.9, "nominal", False

    async def _fake_read_firmware_version(_client, _messaging):  # type: ignore[no-untyped-def]
        return "2.1.3"

    coordinator._async_get_client = _fake_get_client  # type: ignore[attr-defined]
    coordinator._async_read_battery_state = _fake_read_battery_state  # type: ignore[attr-defined]
    coordinator._async_read_firmware_version = _fake_read_firmware_version  # type: ignore[attr-defined]

    asyncio.run(coordinator.async_validate_connection())

    assert coordinator.firmware_version == "2.1.3"


def test_is_unauthenticated_error_from_string() -> None:
    """Authentication failures should be recognized from exception text."""
    err = RuntimeError(
        "status = StatusCode.UNAUTHENTICATED details = Received http2 header with status: 401"
    )
    assert _is_unauthenticated_error(err) is True


def test_is_unauthenticated_error_from_vector_auth_exception_name() -> None:
    """pyddlvector auth-mapped exceptions should be recognized directly."""

    class VectorAuthenticationError(Exception):
        pass

    err = VectorAuthenticationError("Authentication failed for robot RPC call")
    assert _is_unauthenticated_error(err) is True


def test_is_unauthenticated_error_from_nested_cause() -> None:
    """Wrapped errors should still be recognized via exception cause chain."""
    inner = RuntimeError("status = StatusCode.UNAUTHENTICATED")
    outer = RuntimeError("request failed")
    outer.__cause__ = inner
    assert _is_unauthenticated_error(outer) is True


def test_resolve_provision_mode_wirepod_by_default() -> None:
    """Without credentials, serial still produces wire-pod mode."""
    assert (
        _resolve_provision_mode(serial="00abc123", email=None, password=None)
        == "wirepod"
    )


def test_resolve_provision_mode_official_with_all_credentials() -> None:
    """When email/password/serial are present we should use official mode."""
    assert (
        _resolve_provision_mode(
            serial="00abc123",
            email="user@example.com",
            password="secret",
        )
        == "official"
    )


def test_resolve_provision_mode_rejects_partial_credentials() -> None:
    """Email/password must be supplied together."""
    try:
        _resolve_provision_mode(
            serial="00abc123",
            email="user@example.com",
            password=None,
        )
    except ValueError as err:
        assert "email and password" in str(err).lower()
    else:
        raise AssertionError("Expected ValueError for partial official credentials")


def test_resolve_provision_mode_rejects_missing_serial_in_official_mode() -> None:
    """Official mode requires serial when credentials are provided."""
    try:
        _resolve_provision_mode(
            serial=None,
            email="user@example.com",
            password="secret",
        )
    except ValueError as err:
        assert "serial" in str(err).lower()
    else:
        raise AssertionError("Expected ValueError when official mode misses serial")


def test_resolve_provision_mode_allows_missing_serial_in_wirepod_mode() -> None:
    """Wire-pod mode should work without serial when no credentials are provided."""
    assert _resolve_provision_mode(serial=None, email=None, password=None) == "wirepod"


def test_trigger_quick_action_rejects_unknown_action() -> None:
    coordinator = object.__new__(VectorCoordinator)

    try:
        import asyncio

        asyncio.run(coordinator.async_trigger_quick_action("unknown_action"))
    except ValueError as err:
        assert "unsupported quick action" in str(err).lower()
    else:
        raise AssertionError("Expected ValueError for unsupported quick action")


def test_trigger_quick_action_falls_back_to_unary_path_when_stub_lacks_rpc() -> None:
    import asyncio

    coordinator = object.__new__(VectorCoordinator)
    coordinator._client_generation = 0
    coordinator._motor_behavior_lock = asyncio.Lock()

    class FakeStub:
        pass

    class FakeClient:
        def __init__(self) -> None:
            self.stub = FakeStub()
            self.unary_calls: list[str] = []

        async def unary_unary(self, path: str, request, **kwargs):  # type: ignore[no-untyped-def]
            del kwargs
            self.unary_calls.append(path)
            assert request.intent == "intent_system_sleep"
            return object()

    class FakeProtocol:
        class AppIntentRequest:
            def __init__(self, *, intent: str) -> None:
                self.intent = intent

            @staticmethod
            def SerializeToString(_request):  # type: ignore[no-untyped-def]
                return b""

        class AppIntentResponse:
            @staticmethod
            def FromString(_payload: bytes):  # type: ignore[no-untyped-def]
                return object()

    client = FakeClient()
    messaging = SimpleNamespace(protocol=FakeProtocol)

    async def _fake_get_client(_attempt=None):
        return client, messaging

    coordinator._async_get_client = _fake_get_client  # type: ignore[attr-defined]

    asyncio.run(coordinator.async_trigger_quick_action("sleep"))
    assert client.unary_calls == [
        "/Anki.Vector.external_interface.ExternalInterface/AppIntent"
    ]


def test_trigger_quick_action_retries_once_on_unauthenticated_error() -> None:
    import asyncio

    coordinator = object.__new__(VectorCoordinator)
    coordinator._client_generation = 0
    coordinator._motor_behavior_lock = asyncio.Lock()

    class FakeStub:
        pass

    class FakeAuthError(Exception):
        def __init__(self) -> None:
            super().__init__("UNAUTHENTICATED")
            self.status_code = "StatusCode.UNAUTHENTICATED"

    class FakeClient:
        def __init__(self) -> None:
            self.stub = FakeStub()
            self.unary_calls = 0

        async def unary_unary(self, path: str, request, **kwargs):  # type: ignore[no-untyped-def]
            del kwargs
            assert path == "/Anki.Vector.external_interface.ExternalInterface/AppIntent"
            assert request.intent == "intent_system_sleep"
            self.unary_calls += 1
            if self.unary_calls == 1:
                raise FakeAuthError()
            return object()

    class FakeProtocol:
        class AppIntentRequest:
            def __init__(self, *, intent: str) -> None:
                self.intent = intent

            @staticmethod
            def SerializeToString(_request):  # type: ignore[no-untyped-def]
                return b""

        class AppIntentResponse:
            @staticmethod
            def FromString(_payload: bytes):  # type: ignore[no-untyped-def]
                return object()

    client = FakeClient()
    messaging = SimpleNamespace(protocol=FakeProtocol)
    auth_failures: list[str] = []

    async def _fake_get_client(_attempt=None):
        return client, messaging

    async def _fake_auth_failure(source: str, err: Exception, **_kwargs):  # type: ignore[no-untyped-def]
        assert _is_unauthenticated_error(err)
        auth_failures.append(source)

    coordinator._async_get_client = _fake_get_client  # type: ignore[attr-defined]
    coordinator._async_handle_auth_failure = _fake_auth_failure  # type: ignore[attr-defined]

    asyncio.run(coordinator.async_trigger_quick_action("sleep"))

    assert client.unary_calls == 2
    assert auth_failures == ["quick action"]


def test_say_text_uses_behavior_control_before_sending_request() -> None:
    import asyncio

    coordinator = object.__new__(VectorCoordinator)
    coordinator._client_generation = 0
    coordinator._motor_behavior_lock = asyncio.Lock()

    class FakeSayTextRequest:
        def __init__(self, **kwargs):  # type: ignore[no-untyped-def]
            self.kwargs = kwargs

    class FakeControlRequest:
        DEFAULT = 20
        OVERRIDE_BEHAVIORS = 10
        RESERVE_CONTROL = 30

        def __init__(self, *, priority: int) -> None:
            self.priority = priority

    class FakeBehaviorControlRequest:
        def __init__(
            self,
            *,
            control_request=None,  # type: ignore[no-untyped-def]
            control_release=None,  # type: ignore[no-untyped-def]
        ):
            self.control_request = control_request
            self.control_release = control_release

    class FakeControlRelease:
        pass

    class FakeResponse:
        def WhichOneof(self, _name: str) -> str:
            return "control_granted_response"

    class FakeStream:
        def __init__(self) -> None:
            self.write_calls = 0

        async def write(self, _request):  # type: ignore[no-untyped-def]
            self.write_calls += 1
            return None

        async def read(self):  # type: ignore[no-untyped-def]
            return FakeResponse()

        async def done_writing(self) -> None:
            return None

        def cancel(self) -> None:
            return None

    class FakeStub:
        def BehaviorControl(self, timeout):  # type: ignore[no-untyped-def]
            assert timeout == 10.0
            return FakeStream()

    class FakeClient:
        def __init__(self) -> None:
            self.stub = FakeStub()
            self.say_text_calls = 0
            self.last_request = None

        async def rpc(self, method_name: str, request, timeout):  # type: ignore[no-untyped-def]
            assert method_name == "SayText"
            assert timeout == 10.0
            assert isinstance(request, FakeSayTextRequest)
            self.say_text_calls += 1
            self.last_request = request
            return object()

    class FakeProtocol:
        SayTextRequest = FakeSayTextRequest
        ControlRequest = FakeControlRequest
        BehaviorControlRequest = FakeBehaviorControlRequest
        ControlRelease = FakeControlRelease

    client = FakeClient()
    messaging = SimpleNamespace(protocol=FakeProtocol)

    async def _fake_get_client(_attempt=None):
        return client, messaging

    coordinator._async_get_client = _fake_get_client  # type: ignore[attr-defined]

    asyncio.run(coordinator.async_say_text(text="Hej Vector", pitch_scalar=0.4))
    assert client.say_text_calls == 1
    assert client.last_request is not None
    assert client.last_request.kwargs.get("pitch_scalar") == 0.4


def test_say_text_retries_after_sleep_when_control_not_granted() -> None:
    import asyncio

    coordinator = object.__new__(VectorCoordinator)
    coordinator._client_generation = 0
    coordinator._motor_behavior_lock = asyncio.Lock()
    coordinator.current_activity = "sleeping"

    class FakeSayTextRequest:
        def __init__(self, **kwargs):  # type: ignore[no-untyped-def]
            self.kwargs = kwargs

    class FakeControlRequest:
        DEFAULT = 20

    class FakeProtocol:
        SayTextRequest = FakeSayTextRequest
        ControlRequest = FakeControlRequest

    class FakeStub:
        BehaviorControl = object()

    class FakeClient:
        def __init__(self) -> None:
            self.stub = FakeStub()

    client = FakeClient()
    messaging = SimpleNamespace(protocol=FakeProtocol)

    async def _fake_get_client(_attempt=None):
        return client, messaging

    calls = {"attempts": 0}

    async def _fake_say_text_with_control(*_args, **_kwargs):
        calls["attempts"] += 1
        if calls["attempts"] == 1:
            raise ValueError("Vector did not grant behavior control for SayText")
        return None

    async def _wake_then_ready(*, timeout: float):  # noqa: ARG001
        coordinator.current_activity = "idle"
        return True

    coordinator._async_get_client = _fake_get_client  # type: ignore[attr-defined]
    coordinator._async_say_text_with_behavior_control = (  # type: ignore[attr-defined]
        _fake_say_text_with_control
    )
    coordinator._async_wait_until_awake_for_say_text = _wake_then_ready  # type: ignore[attr-defined]

    asyncio.run(coordinator.async_say_text(text="Hej Vector"))
    assert calls["attempts"] == 2


def test_enable_image_streaming_skips_when_sleeping() -> None:
    coordinator = object.__new__(VectorCoordinator)
    coordinator.current_activity = "sleeping"
    client = SimpleNamespace(api=SimpleNamespace(enable_image_streaming=AsyncMock()))
    asyncio.run(coordinator._async_enable_image_streaming(client))
    client.api.enable_image_streaming.assert_not_awaited()


def test_active_camera_restart_and_removal() -> None:
    """Only a requested stream restarts on wake and removal releases it."""

    async def run() -> None:
        hass = Mock()
        hass.async_create_background_task.side_effect = asyncio.create_task
        with patch("homeassistant.helpers.frame.report_usage"):
            vector = VectorCoordinator(
                hass, SimpleNamespace(entry_id="entry", options={})
            )
        vector.current_activity = "idle"
        vector.async_register_camera()
        vector._async_schedule_camera_stream_restart_on_wake()
        hass.async_create_background_task.assert_not_called()

        read_started = asyncio.Semaphore(0)

        async def read():
            read_started.release()
            await asyncio.Future()

        first = Mock(read=read)
        second = Mock(read=read)
        client = SimpleNamespace(
            api=SimpleNamespace(enable_image_streaming=AsyncMock()),
            stub=SimpleNamespace(CameraFeed=Mock(side_effect=[first, second])),
        )
        messaging = SimpleNamespace(protocol=SimpleNamespace(CameraFeedRequest=Mock()))
        vector._client = client
        vector._async_get_client = AsyncMock(return_value=(client, messaging))
        await asyncio.gather(
            vector.async_start_camera_stream(), vector.async_start_camera_stream()
        )
        await asyncio.wait_for(read_started.acquire(), timeout=1)
        vector.camera_frame = b"stale"
        vector.camera_frame_updated_monotonic = 1.0
        vector._camera_frame_event.set()
        vector.current_activity = "sleeping"
        vector.current_activity = "idle"
        vector._async_schedule_camera_stream_restart_on_wake()
        vector._async_schedule_camera_stream_restart_on_wake()
        await asyncio.wait_for(read_started.acquire(), timeout=1)
        first.cancel.assert_called_once_with()
        assert vector.camera_frame is None
        assert not vector._camera_frame_event.is_set()
        assert client.stub.CameraFeed.call_count == 2
        assert [
            c.kwargs["enable"]
            for c in client.api.enable_image_streaming.await_args_list
        ] == [True, True]

        vector.camera_frame = b"another stale frame"
        vector._camera_frame_event.set()
        # Race a pending wake restart against entity removal. Removal must win.
        vector._async_schedule_camera_stream_restart_on_wake()
        await vector.async_stop_camera_stream()
        second.cancel.assert_called_once_with()
        assert vector._camera_stream_task is None
        assert vector._wake_camera_restart_task is None
        assert vector.camera_frame is None
        assert vector.camera_frame_updated_monotonic is None
        assert not vector._camera_frame_event.is_set()
        assert [
            c.kwargs["enable"]
            for c in client.api.enable_image_streaming.await_args_list
        ] == [True, True, False]
        # An outstanding image request and later wake cannot reopen the removed camera.
        assert await vector.async_get_latest_camera_frame() is None
        vector._async_schedule_camera_stream_restart_on_wake()
        await vector.async_stop_camera_stream()
        assert client.stub.CameraFeed.call_count == 2
        assert client.api.enable_image_streaming.await_count == 3

    asyncio.run(run())


def test_camera_removal_during_enable_rpc() -> None:
    """Release image streaming even if the enable RPC was still pending."""

    async def run() -> None:
        hass = Mock()
        hass.async_create_background_task.side_effect = asyncio.create_task
        with patch("homeassistant.helpers.frame.report_usage"):
            vector = VectorCoordinator(
                hass, SimpleNamespace(entry_id="entry", options={})
            )
        vector.current_activity = "idle"
        vector.async_register_camera()
        enabling = asyncio.Event()

        async def enable(*, enable, **_kwargs):
            if enable:
                enabling.set()
                await asyncio.Future()

        client = SimpleNamespace(
            api=SimpleNamespace(enable_image_streaming=AsyncMock(side_effect=enable)),
            stub=SimpleNamespace(CameraFeed=Mock()),
        )
        vector._client = client
        vector._async_get_client = AsyncMock(return_value=(client, object()))
        await vector.async_start_camera_stream()
        await asyncio.wait_for(enabling.wait(), timeout=1)
        await vector.async_stop_camera_stream()
        assert [
            c.kwargs["enable"]
            for c in client.api.enable_image_streaming.await_args_list
        ] == [True, False]
        client.stub.CameraFeed.assert_not_called()
        assert vector._camera_stream_task is None

    asyncio.run(run())


def test_wake_without_camera_does_not_enable_image_streaming() -> None:
    """An event from a sleeping robot must not start an unused camera."""

    async def run() -> None:
        hass = Mock()
        hass.async_create_background_task.side_effect = asyncio.create_task
        with patch("homeassistant.helpers.frame.report_usage"):
            vector = VectorCoordinator(
                hass, SimpleNamespace(entry_id="entry", options={})
            )
        vector.current_activity = "sleeping"
        event = SimpleNamespace(
            WhichOneof=lambda _: "robot_state", robot_state=_state()
        )
        response = SimpleNamespace(HasField=lambda _: True, event=event)
        stream = Mock(read=AsyncMock(side_effect=[response, asyncio.CancelledError]))
        client = SimpleNamespace(
            stub=SimpleNamespace(
                EventStream=Mock(return_value=stream), EnableImageStreaming=Mock()
            ),
            rpc=AsyncMock(),
            api=SimpleNamespace(enable_image_streaming=AsyncMock()),
        )
        messaging = SimpleNamespace(
            protocol=SimpleNamespace(
                EventRequest=Mock(),
                EnableImageStreamingRequest=Mock(
                    DESCRIPTOR=SimpleNamespace(fields_by_name={})
                ),
            )
        )
        vector._client = client
        vector._async_get_client = AsyncMock(return_value=(client, messaging))
        with (
            patch.object(
                coordinator, "_derive_activity_from_robot_state", return_value="idle"
            ),
            pytest.raises(asyncio.CancelledError),
        ):
            await vector._async_event_listener_loop()
        # Allow any incorrectly scheduled background tasks to complete.
        await asyncio.sleep(0)
        assert vector.current_activity == "idle"
        client.rpc.assert_not_awaited()
        client.api.enable_image_streaming.assert_not_awaited()
        hass.async_create_background_task.assert_not_called()

    asyncio.run(run())


def test_camera_removal_with_failed_disable_rpc() -> None:
    """An unavailable robot must not prevent camera teardown."""
    import pyddlvector

    async def run() -> None:
        hass = Mock()
        hass.async_create_background_task.side_effect = asyncio.create_task
        with patch("homeassistant.helpers.frame.report_usage"):
            vector = VectorCoordinator(
                hass, SimpleNamespace(entry_id="entry", options={})
            )
        vector._pyddlvector = pyddlvector
        vector.current_activity = "idle"
        vector.async_register_camera()
        started = asyncio.Event()

        async def enable(*, enable, **_kwargs):
            if enable:
                started.set()
                return
            raise pyddlvector.VectorConnectionError("offline")

        stream = Mock(read=AsyncMock(side_effect=asyncio.CancelledError))
        client = SimpleNamespace(
            api=SimpleNamespace(enable_image_streaming=AsyncMock(side_effect=enable)),
            stub=SimpleNamespace(CameraFeed=Mock(return_value=stream)),
        )
        messaging = SimpleNamespace(protocol=SimpleNamespace(CameraFeedRequest=Mock()))
        vector._client = client
        vector._async_get_client = AsyncMock(return_value=(client, messaging))
        await vector.async_start_camera_stream()
        await asyncio.wait_for(started.wait(), timeout=1)
        await vector.async_stop_camera_stream()
        assert vector._camera_stream_task is None
        assert not vector._image_stream_enable_requested
        assert client.api.enable_image_streaming.await_count == 2

    asyncio.run(run())


def test_camera_removal_during_wake_restart() -> None:
    """Removing the camera while the old feed closes prevents a replacement."""

    async def run() -> None:
        hass = Mock()
        hass.async_create_background_task.side_effect = asyncio.create_task
        with patch("homeassistant.helpers.frame.report_usage"):
            vector = VectorCoordinator(
                hass, SimpleNamespace(entry_id="entry", options={})
            )
        vector.current_activity = "idle"
        vector.async_register_camera()
        reading = asyncio.Event()
        closing = asyncio.Event()
        finish_close = asyncio.Event()

        async def read():
            reading.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                closing.set()
                await finish_close.wait()
                raise

        stream = Mock(read=read)
        client = SimpleNamespace(
            api=SimpleNamespace(enable_image_streaming=AsyncMock()),
            stub=SimpleNamespace(CameraFeed=Mock(return_value=stream)),
        )
        messaging = SimpleNamespace(protocol=SimpleNamespace(CameraFeedRequest=Mock()))
        vector._client = client
        vector._async_get_client = AsyncMock(return_value=(client, messaging))
        await vector.async_start_camera_stream()
        await asyncio.wait_for(reading.wait(), timeout=1)
        vector._async_schedule_camera_stream_restart_on_wake()
        await asyncio.wait_for(closing.wait(), timeout=1)
        removing = asyncio.create_task(vector.async_stop_camera_stream())
        await asyncio.sleep(0)
        assert not vector._camera_entity_added
        finish_close.set()
        await asyncio.wait_for(removing, timeout=1)
        stream.cancel.assert_called_once_with()
        client.stub.CameraFeed.assert_called_once()
        assert [
            c.kwargs["enable"]
            for c in client.api.enable_image_streaming.await_args_list
        ] == [True, False]
        assert vector._camera_stream_task is None
        assert vector._wake_camera_restart_task is None

    asyncio.run(run())


def test_camera_shutdown_releases_stream_before_client_disconnect() -> None:
    """The shutdown lock must not block camera cancellation or release."""

    async def run() -> None:
        hass = Mock()
        hass.async_create_background_task.side_effect = asyncio.create_task
        with patch("homeassistant.helpers.frame.report_usage"):
            vector = VectorCoordinator(
                hass, SimpleNamespace(entry_id="entry", options={})
            )
        vector.current_activity = "idle"
        vector.async_register_camera()
        started = asyncio.Event()
        operations = []

        async def enable(*, enable, **_kwargs):
            operations.append(enable)
            if enable:
                started.set()
                await asyncio.Future()

        async def disconnect():
            operations.append("disconnect")

        client = SimpleNamespace(
            api=SimpleNamespace(enable_image_streaming=AsyncMock(side_effect=enable)),
            stub=SimpleNamespace(CameraFeed=Mock()),
            disconnect=AsyncMock(side_effect=disconnect),
        )
        vector._client = client
        vector._async_get_client = AsyncMock(return_value=(client, object()))
        await vector.async_start_camera_stream()
        await asyncio.wait_for(started.wait(), timeout=1)
        await asyncio.wait_for(vector.async_shutdown(), timeout=1)
        assert operations == [True, False, "disconnect"]
        assert vector._client is None
        assert vector._camera_stream_task is None
        vector.async_register_camera()
        assert await vector.async_get_latest_camera_frame() is None
        vector._async_schedule_camera_stream_restart_on_wake()
        client.stub.CameraFeed.assert_not_called()
        vector._async_get_client.assert_awaited_once()

    asyncio.run(run())


def test_camera_removal_waits_for_client_replacement() -> None:
    """Cancel the feed before taking the client lock, then disable on the current client."""

    async def run() -> None:
        hass = Mock()
        hass.async_create_background_task.side_effect = asyncio.create_task
        with patch("homeassistant.helpers.frame.report_usage"):
            vector = VectorCoordinator(
                hass, SimpleNamespace(entry_id="entry", options={})
            )
        vector.current_activity = "idle"
        vector.async_register_camera()
        started = asyncio.Event()
        closed = asyncio.Event()

        async def read():
            started.set()
            await asyncio.Future()

        stream = Mock(read=read, cancel=Mock(side_effect=closed.set))
        old = SimpleNamespace(
            api=SimpleNamespace(enable_image_streaming=AsyncMock()),
            stub=SimpleNamespace(CameraFeed=Mock(return_value=stream)),
        )
        replacement = SimpleNamespace(
            api=SimpleNamespace(enable_image_streaming=AsyncMock())
        )
        messaging = SimpleNamespace(protocol=SimpleNamespace(CameraFeedRequest=Mock()))
        vector._client = old
        vector._async_get_client = AsyncMock(return_value=(old, messaging))
        await vector.async_start_camera_stream()
        await asyncio.wait_for(started.wait(), timeout=1)
        # A concurrent reset is holding the client lock. Cancellation must not
        # wait on that lock; release can wait for the surviving connection.
        async with vector._client_lock:
            removing = asyncio.create_task(vector.async_stop_camera_stream())
            await asyncio.wait_for(closed.wait(), timeout=1)
            assert not removing.done()
            vector._client = replacement
        await asyncio.wait_for(removing, timeout=1)
        old.api.enable_image_streaming.assert_awaited_once()
        replacement.api.enable_image_streaming.assert_awaited_once_with(
            enable=False, timeout=coordinator._DEFAULT_TIMEOUT_SECONDS
        )
        assert vector._camera_stream_task is None
        vector._async_get_client.assert_awaited_once()

    asyncio.run(run())


def test_camera_auth_failure_uses_connection_attempt_generation() -> None:
    """A camera error must not reset a replacement client opened since the feed started."""
    import pyddlvector

    async def run() -> None:
        hass = Mock()
        hass.async_create_background_task.side_effect = asyncio.create_task
        with patch("homeassistant.helpers.frame.report_usage"):
            vector = VectorCoordinator(
                hass, SimpleNamespace(entry_id="entry", options={})
            )
        vector.current_activity = "idle"
        vector._pyddlvector = pyddlvector
        vector.async_register_camera()
        auth_error = pyddlvector.VectorAuthenticationError("UNAUTHENTICATED")

        async def read():
            vector._client_generation = 3
            raise auth_error

        stream = Mock(read=read)
        client = SimpleNamespace(
            api=SimpleNamespace(enable_image_streaming=AsyncMock()),
            stub=SimpleNamespace(CameraFeed=Mock(return_value=stream)),
        )
        messaging = SimpleNamespace(protocol=SimpleNamespace(CameraFeedRequest=Mock()))

        async def get_client(attempt):
            # Connection acquisition waited behind a reset; record the actual
            # acquired generation, not the one before entering the lock.
            vector._client_generation = 2
            attempt.generation = 2
            return client, messaging

        vector._async_get_client = AsyncMock(side_effect=get_client)
        vector._async_handle_auth_failure = AsyncMock(
            side_effect=asyncio.CancelledError
        )
        with pytest.raises(asyncio.CancelledError):
            await vector._async_camera_stream_loop()
        vector._async_handle_auth_failure.assert_awaited_once_with(
            "camera stream", auth_error, generation=2
        )
        stream.cancel.assert_called_once_with()

    asyncio.run(run())


def _connection_test_coordinator(clients):
    with patch("homeassistant.helpers.frame.report_usage"):
        vector = VectorCoordinator(
            Mock(), SimpleNamespace(entry_id="vector-entry", options={})
        )
    module = SimpleNamespace(VectorClient=Mock(side_effect=clients))
    messaging = object()
    vector._messaging = messaging
    vector._pyddlvector = module
    vector._async_get_runtime_robot_config = AsyncMock(return_value=object())
    return vector, module, messaging


def test_get_client_single_flight():
    async def run():
        started = asyncio.Event()
        release = asyncio.Event()

        async def connect(**_kwargs):
            started.set()
            await release.wait()

        client = SimpleNamespace(
            connect=AsyncMock(side_effect=connect), disconnect=AsyncMock()
        )
        vector, module, messaging = _connection_test_coordinator([client])
        first = asyncio.create_task(vector._async_get_client())
        await started.wait()
        second = asyncio.create_task(vector._async_get_client())
        await asyncio.sleep(0)
        assert module.VectorClient.call_count == 1
        release.set()
        assert await asyncio.gather(first, second) == [(client, messaging)] * 2
        client.connect.assert_awaited_once()
        vector._async_get_runtime_robot_config.assert_awaited_once()
        await vector.async_shutdown()

    asyncio.run(run())


def test_cancelled_connection_is_closed_before_next_attempt():
    async def run():
        started = asyncio.Event()

        async def connect(**_kwargs):
            started.set()
            await asyncio.Event().wait()

        first = SimpleNamespace(
            connect=AsyncMock(side_effect=connect), disconnect=AsyncMock()
        )
        second = SimpleNamespace(connect=AsyncMock(), disconnect=AsyncMock())
        vector, module, messaging = _connection_test_coordinator([first, second])
        pending = asyncio.create_task(vector._async_get_client())
        await started.wait()
        waiter = asyncio.create_task(vector._async_get_client())
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert await waiter == (second, messaging)
        first.disconnect.assert_awaited_once()
        assert module.VectorClient.call_count == 2
        await vector.async_shutdown()

    asyncio.run(run())


def test_reset_serializes_disconnect_and_ignores_stale_generation():
    async def run():
        started = asyncio.Event()
        release = asyncio.Event()

        async def disconnect():
            started.set()
            await release.wait()

        first = SimpleNamespace(
            connect=AsyncMock(), disconnect=AsyncMock(side_effect=disconnect)
        )
        second = SimpleNamespace(connect=AsyncMock(), disconnect=AsyncMock())
        vector, module, _ = _connection_test_coordinator([first, second])
        await vector._async_get_client()
        previous_generation = vector._client_generation
        reset = asyncio.create_task(vector._async_reset_client(clear_robot_config=True))
        await started.wait()
        connect = asyncio.create_task(vector._async_get_client())
        await asyncio.sleep(0)
        assert module.VectorClient.call_count == 1
        release.set()
        await reset
        assert (await connect)[0] is second
        assert not await vector._async_reset_client(
            clear_robot_config=True, generation=previous_generation
        )
        second.disconnect.assert_not_awaited()
        await vector.async_shutdown()

    asyncio.run(run())


def test_shutdown_during_connection_cannot_publish_new_client():
    async def run():
        started = asyncio.Event()
        release = asyncio.Event()

        async def connect(**_kwargs):
            started.set()
            await release.wait()

        client = SimpleNamespace(
            connect=AsyncMock(side_effect=connect), disconnect=AsyncMock()
        )
        vector, module, _ = _connection_test_coordinator([client])
        pending = asyncio.create_task(vector._async_get_client())
        await started.wait()
        shutdown = asyncio.create_task(vector.async_shutdown())
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(HomeAssistantError, match="shutting down"):
            await pending
        await shutdown
        with pytest.raises(HomeAssistantError, match="shutting down"):
            await vector._async_get_client()
        assert vector._client is None
        client.disconnect.assert_awaited_once()
        assert module.VectorClient.call_count == 1

    asyncio.run(run())


def test_lifetime_stats_uses_captured_client():
    async def run():
        vector, module, _ = _connection_test_coordinator([])
        old_client = object()
        vector._client = object()
        module.fetch_lifetime_statistics = AsyncMock(return_value=object())
        await vector._async_read_lifetime_stats(old_client)
        module.fetch_lifetime_statistics.assert_awaited_once_with(
            old_client, timeout=10.0
        )

    asyncio.run(run())


def test_cancelled_reset_finishes_disconnect_before_reconnect():
    async def run():
        started = asyncio.Event()
        release = asyncio.Event()

        async def disconnect():
            started.set()
            await release.wait()

        first = SimpleNamespace(
            connect=AsyncMock(), disconnect=AsyncMock(side_effect=disconnect)
        )
        second = SimpleNamespace(connect=AsyncMock(), disconnect=AsyncMock())
        vector, module, _ = _connection_test_coordinator([first, second])
        await vector._async_get_client()
        reset = asyncio.create_task(vector._async_reset_client(clear_robot_config=True))
        await started.wait()
        reset.cancel()
        connect = asyncio.create_task(vector._async_get_client())
        await asyncio.sleep(0)
        assert module.VectorClient.call_count == 1
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await reset
        assert (await connect)[0] is second
        first.disconnect.assert_awaited_once()
        await vector.async_shutdown()

    asyncio.run(run())


def test_settings_retry_resets_client_acquired_after_waiting_for_settings_lock():
    async def run():
        first = SimpleNamespace(connect=AsyncMock(), disconnect=AsyncMock())
        second = SimpleNamespace(connect=AsyncMock(), disconnect=AsyncMock())
        third = SimpleNamespace(connect=AsyncMock(), disconnect=AsyncMock())
        vector, module, _ = _connection_test_coordinator([first, second, third])

        async def update(client, value, **_kwargs):
            if client is second:
                raise RuntimeError("UNAUTHENTICATED")
            assert client is third
            return value

        module.update_master_volume = AsyncMock(side_effect=update)
        await vector._async_get_client()
        async with vector._settings_lock:
            task = asyncio.create_task(vector.async_set_master_volume("medium"))
            await asyncio.sleep(0)
            await vector._async_reset_client(clear_robot_config=True)
        await task
        assert vector.master_volume == "medium"
        assert module.VectorClient.call_count == 3
        second.disconnect.assert_awaited_once()
        await vector.async_shutdown()

    asyncio.run(run())


def test_auth_retry_resets_generation_that_fails_connect_after_waiting_for_client_lock():
    async def run():
        started = asyncio.Event()
        release = asyncio.Event()

        async def disconnect():
            started.set()
            await release.wait()

        first = SimpleNamespace(
            connect=AsyncMock(), disconnect=AsyncMock(side_effect=disconnect)
        )
        second = SimpleNamespace(
            connect=AsyncMock(side_effect=RuntimeError("UNAUTHENTICATED")),
            disconnect=AsyncMock(),
        )
        third = SimpleNamespace(connect=AsyncMock(), disconnect=AsyncMock())
        vector, module, _ = _connection_test_coordinator([first, second, third])
        module.update_master_volume = AsyncMock(return_value="medium")
        await vector._async_get_client()
        reset = asyncio.create_task(vector._async_reset_client(clear_robot_config=True))
        await started.wait()
        task = asyncio.create_task(vector.async_set_master_volume("medium"))
        await asyncio.sleep(0)
        release.set()
        await reset
        await task
        assert vector._client_generation == 2
        second.disconnect.assert_awaited_once()
        assert vector.master_volume == "medium"
        assert module.VectorClient.call_count == 3
        await vector.async_shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["battery", "lifetime"])
def test_failed_telemetry_authentication_recovers_on_next_refresh(failure):
    async def run():
        first = SimpleNamespace(connect=AsyncMock(), disconnect=AsyncMock())
        second = SimpleNamespace(connect=AsyncMock(), disconnect=AsyncMock())
        vector, module, _ = _connection_test_coordinator([first, second])
        vector._initial_refresh_complete = True

        async def battery(client, _messaging):
            if failure == "battery" and client is first:
                raise RuntimeError("UNAUTHENTICATED")
            return 4.1, "nominal", False

        async def lifetime(client, **_kwargs):
            if failure == "lifetime" and client is first:
                raise RuntimeError("UNAUTHENTICATED")
            return SimpleNamespace(
                days_alive=1,
                reacted_to_trigger_word=2,
                utility_features_used=3,
                seconds_petted=4,
                distance_moved_cm=5,
            )

        vector._async_read_battery_state = AsyncMock(side_effect=battery)
        module.fetch_lifetime_statistics = AsyncMock(side_effect=lifetime)
        # Exercise HA's actual refresh path: HA catches and records UpdateFailed.
        await vector.async_refresh()
        assert not vector.last_update_success
        assert vector._client is None
        first.disconnect.assert_awaited_once()

        await vector.async_refresh()
        assert vector.last_update_success
        assert vector._client is second
        assert vector.battery_percent == 100
        assert vector.days_alive == 1
        assert module.VectorClient.call_count == 2
        await vector.async_shutdown()

    asyncio.run(run())


def test_non_auth_lifetime_failure_does_not_reset_client_or_battery():
    async def run():
        client = SimpleNamespace(connect=AsyncMock(), disconnect=AsyncMock())
        vector, module, _ = _connection_test_coordinator([client])
        vector._initial_refresh_complete = True
        vector._async_read_battery_state = AsyncMock(
            return_value=(4.1, "nominal", False)
        )
        module.fetch_lifetime_statistics = AsyncMock(
            side_effect=RuntimeError("unavailable")
        )
        vector.days_alive = 12

        await vector.async_refresh()
        assert vector.last_update_success
        assert vector._client is client
        assert vector.battery_percent == 100
        assert vector.days_alive == 12
        client.disconnect.assert_not_awaited()
        await vector.async_shutdown()

    asyncio.run(run())
