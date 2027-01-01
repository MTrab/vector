"""Data coordinator for Vector integration."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, MAX_LENGTH_STATE_STATE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    AUDIO_PLAYBACK_TIMEOUT_SECONDS,
    CONF_AUDIO_PLAYBACK,
    CONF_EMAIL,
    CONF_EXPERT_MOTOR_CONTROL,
    CONF_FACE_MANAGEMENT,
    CONF_HOST,
    CONF_PHOTO_MANAGEMENT,
    CONF_ROBOT_NAME,
    CONF_SERIAL,
    EXCLUDED_ACTIVITY_STATUS_FLAGS,
    EYE_COLOR_PRESET_OPTIONS,
    FACE_ENROLLMENT_TIMEOUT_SECONDS,
    MASTER_VOLUME_OPTIONS,
    MOTOR_RPC_TIMEOUT_SECONDS,
    QUICK_ACTION_INTENTS,
    ROBOT_PREFERENCE_OPTIONS,
    ROBOT_PREFERENCE_TEXT_FIELDS,
    SERVICE_ADD_FACE,
    SERVICE_DELETE_FACE,
    SERVICE_DRIVE_WHEELS,
    SERVICE_LIST_FACES,
    SERVICE_MOVE_HEAD,
    SERVICE_MOVE_LIFT,
    SERVICE_RENAME_FACE,
)
from .local_audio import read_local_wav

_LOGGER = logging.getLogger(__name__)
_DEFAULT_TIMEOUT_SECONDS = 10.0
_MAX_EVENT_READS = 10
_STREAM_READ_TIMEOUT_SECONDS = 120.0
_STREAM_RECONNECT_DELAY_SECONDS = 3.0
_TELEMETRY_POLL_INTERVAL_SECONDS = 300
_SIGHTING_INTERVAL_SECONDS = 60
_INITIAL_REFRESH_TIMEOUT_SECONDS = 20.0
_INITIAL_REFRESH_RETRY_ATTEMPTS = 5
_INITIAL_REFRESH_RETRY_DELAY_SECONDS = 3.0
_INITIAL_REFRESH_MAX_RETRY_DELAY_SECONDS = 60.0
_CAMERA_STREAM_READ_TIMEOUT_SECONDS = 30.0
_CAMERA_RECONNECT_DELAY_SECONDS = 2.0
_NAV_MAP_WAIT_TIMEOUT_SECONDS = 1.0
_NAV_MAP_RECONNECT_DELAY_SECONDS = 0.25
_NAV_MAP_FEED_FREQUENCY_HZ = 10.0
_NAV_MAP_MAX_SIDE_PIXELS = 256
_NAV_MAP_MIN_COVERAGE_RATIO = 0.0
_AUTH_BACKOFF_BASE_DELAY_SECONDS = 15.0
_AUTH_BACKOFF_MAX_DELAY_SECONDS = 300.0
_APP_INTENT_RPC_PATH = "/Anki.Vector.external_interface.ExternalInterface/AppIntent"
_SAY_TEXT_WAKE_WAIT_TIMEOUT_SECONDS = 120.0
_SAY_TEXT_WAKE_POLL_INTERVAL_SECONDS = 2.0

_STATUS_IS_MOVING = 0x1
_STATUS_IS_CARRYING_BLOCK = 0x2
_STATUS_IS_PICKING_OR_PLACING = 0x4
_STATUS_IS_PATHING = 0x80
_STATUS_CALM_POWER_MODE = 0x400
_STATUS_IS_ON_CHARGER = 0x1000
_STATUS_IS_CHARGING = 0x2000
_EXCLUDED_ACTIVITY_STATUS_MASK = 0
for _flag in EXCLUDED_ACTIVITY_STATUS_FLAGS:
    _EXCLUDED_ACTIVITY_STATUS_MASK |= _flag


@dataclass(slots=True)
class _ClientAttempt:
    """Track the connection generation used by a single request."""

    generation: int


class VectorCoordinator(DataUpdateCoordinator[None]):
    """Coordinate Vector data updates."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize coordinator."""
        super().__init__(
            hass=hass,
            logger=_LOGGER,
            name=f"vector_{entry.entry_id}",
        )
        self.entry = entry
        self.current_activity: str = STATE_UNKNOWN
        self.battery_percent: int | None = None
        self.battery_volts: float | None = None
        self.battery_level: str = STATE_UNKNOWN
        self.is_charging: bool | None = None
        self.firmware_version: str | None = None
        self.robot_serial: str | None = None
        self.days_alive: int | None = None
        self.reacted_to_trigger_word: int | None = None
        self.utility_features_used: int | None = None
        self.seconds_petted: int | None = None
        self.distance_moved_cm: int | None = None
        self.photo_ids: tuple[int, ...] | None = None
        self.master_volume: str | None = None
        self.robot_preferences: dict[str, str | None] = {}
        self.eye_color_preset: str | None = None
        self.eye_color_custom_enabled: bool = False
        self.eye_color_custom_hue: float | None = None
        self.eye_color_custom_saturation: float | None = None
        self.stimulation_value: float | None = None
        self.stimulation_velocity: float | None = None
        self.stimulation_accel: float | None = None
        self.stimulation_value_before_event: float | None = None
        self.stimulation_min_value: float | None = None
        self.stimulation_max_value: float | None = None
        self.stimulation_emotion_events: tuple[str, ...] = ()
        self.orientation_roll_rad: float | None = None
        self.orientation_pitch_rad: float | None = None
        self.orientation_yaw_rad: float | None = None
        self.lift_height_mm: float | None = None
        self.camera_frame: bytes | None = None
        self.camera_frame_updated_monotonic: float | None = None
        self.nav_map_frame: bytes | None = None
        self.nav_map_frame_updated_monotonic: float | None = None
        self._client: Any | None = None
        self._client_lock = asyncio.Lock()
        self._client_generation = 0
        self._shutting_down = False
        self._robot_config: Any | None = None
        self._pyddlvector: Any | None = None
        self._messaging: Any | None = None
        self._latest_robot_state: Any | None = None
        self._activity_tracker: Any | None = None
        self._telemetry_filter: Any | None = None
        self._event_listener_task: asyncio.Task[None] | None = None
        self._telemetry_poll_task: asyncio.Task[None] | None = None
        self._initial_refresh_complete = False
        self._face_seen_last: dict[str, float] = {}
        self._cube_seen_last: dict[int, float] = {}
        self._camera_stream_task: asyncio.Task[None] | None = None
        self._nav_map_stream_task: asyncio.Task[None] | None = None
        self._camera_entity_added = False
        self._image_stream_enable_requested = False
        self._wake_camera_restart_task: asyncio.Task[None] | None = None
        self._camera_stream_lock = asyncio.Lock()
        self._nav_map_stream_lock = asyncio.Lock()
        self._camera_frame_event = asyncio.Event()
        self._nav_map_frame_event = asyncio.Event()
        self._nav_map_listeners: set[Callable[[], None]] = set()
        self._settings_lock = asyncio.Lock()
        self._photo_lock = asyncio.Lock()
        self._photo_shutdown = False
        self._audio_shutdown = False
        self._audio_task: asyncio.Task[None] | None = None
        self._face_shutdown = False
        self._face_task: asyncio.Task[Any] | None = None
        self._motor_behavior_lock = asyncio.Lock()
        self._motor_stop_lock = asyncio.Lock()
        self._motor_task: asyncio.Task[None] | None = None
        self._motor_shutdown = False
        self._motor_stop_unacknowledged = False
        self._auth_backoff_delay_seconds = _AUTH_BACKOFF_BASE_DELAY_SECONDS
        self._auth_backoff_lock = asyncio.Lock()

    async def _async_update_data(self) -> None:
        """Refresh battery and lifetime stats, and load settings at startup."""
        attempt = _ClientAttempt(self._client_generation)
        try:
            client, messaging = await self._async_get_client(attempt)
            previous_robot_state = self._latest_robot_state
            (
                battery_volts,
                battery_level,
                is_charging,
            ) = await self._async_read_battery_state(
                client,
                messaging,
            )
            lifetime_stats = await self._async_read_lifetime_stats(client)
            if not self._initial_refresh_complete:
                await self._async_load_initial_settings(client, messaging)
        except Exception as err:
            if _is_unauthenticated_error(err):
                # HA catches UpdateFailed; invalidate this connection before returning
                # so the next refresh can authenticate instead of reusing it.
                await self._async_reset_client(
                    clear_robot_config=True, generation=attempt.generation
                )
            raise UpdateFailed(
                "Failed to refresh Vector battery and lifetime stats"
            ) from err

        self.battery_percent = _battery_percentage_from_wirepod_curve(battery_volts)
        self.battery_volts = battery_volts
        self.battery_level = battery_level
        if self._latest_robot_state is previous_robot_state:
            self.is_charging = is_charging
        if lifetime_stats is not None:
            self.days_alive = lifetime_stats.days_alive
            self.reacted_to_trigger_word = lifetime_stats.reacted_to_trigger_word
            self.utility_features_used = lifetime_stats.utility_features_used
            self.seconds_petted = lifetime_stats.seconds_petted
            self.distance_moved_cm = lifetime_stats.distance_moved_cm
        self._auth_backoff_delay_seconds = _AUTH_BACKOFF_BASE_DELAY_SECONDS
        await self._async_refresh_photo_ids(client)

    async def _async_load_initial_settings(self, client: Any, messaging: Any) -> None:
        """Read firmware and settings during the first successful refresh."""
        self.firmware_version = await self._async_read_firmware_version(
            client, messaging
        )
        self.master_volume = await self._async_read_master_volume(client)
        eye_color = await self._async_read_eye_color(client)
        if eye_color is not None:
            preset = str(getattr(eye_color, "preset", "")).strip().lower()
            self.eye_color_preset = preset or None
            self.eye_color_custom_enabled = bool(
                getattr(eye_color, "custom_enabled", False)
            )
            custom_hue = getattr(eye_color, "custom_hue", None)
            custom_saturation = getattr(eye_color, "custom_saturation", None)
            self.eye_color_custom_hue = (
                float(custom_hue) if isinstance(custom_hue, (int, float)) else None
            )
            self.eye_color_custom_saturation = (
                float(custom_saturation)
                if isinstance(custom_saturation, (int, float))
                else None
            )
        await self._async_read_robot_preferences(client)
        self._initial_refresh_complete = True

    async def async_validate_connection(self) -> None:
        """Validate robot connectivity/auth for config entry setup."""
        client, messaging = await self._async_get_client()
        await self._async_read_battery_state(client, messaging)
        self.firmware_version = await self._async_read_firmware_version(
            client, messaging
        )

    async def async_start_event_listener(self) -> None:
        """Start persistent push listener from robot event stream."""
        if (
            self._event_listener_task is not None
            and not self._event_listener_task.done()
        ):
            return
        self._event_listener_task = self.hass.async_create_background_task(
            self._async_event_listener_loop(),
            name=f"vector_event_listener_{self.entry.entry_id}",
        )

    async def async_start_runtime(self) -> None:
        """Initialize runtime data and start push listener without blocking HA startup."""
        retry_delay = _INITIAL_REFRESH_RETRY_DELAY_SECONDS
        for attempt in range(1, _INITIAL_REFRESH_RETRY_ATTEMPTS + 1):
            try:
                await asyncio.wait_for(
                    self.async_refresh(),
                    timeout=_INITIAL_REFRESH_TIMEOUT_SECONDS,
                )
            except TimeoutError:
                _LOGGER.warning(
                    "Initial Vector refresh timed out after %.1fs (attempt %s/%s)",
                    _INITIAL_REFRESH_TIMEOUT_SECONDS,
                    attempt,
                    _INITIAL_REFRESH_RETRY_ATTEMPTS,
                )
            except Exception as err:
                _LOGGER.warning(
                    "Initial Vector refresh failed (attempt %s/%s): %s",
                    attempt,
                    _INITIAL_REFRESH_RETRY_ATTEMPTS,
                    err,
                )
            else:
                if (
                    self.battery_percent is not None
                    and self.firmware_version is not None
                ):
                    break
                _LOGGER.debug(
                    "Initial refresh incomplete (battery/firmware missing), retrying (%s/%s)",
                    attempt,
                    _INITIAL_REFRESH_RETRY_ATTEMPTS,
                )

            if attempt < _INITIAL_REFRESH_RETRY_ATTEMPTS:
                await asyncio.sleep(retry_delay)
                retry_delay = min(
                    retry_delay * 2,
                    _INITIAL_REFRESH_MAX_RETRY_DELAY_SECONDS,
                )

        await self.async_start_event_listener()
        if self._telemetry_poll_task is None:
            self._telemetry_poll_task = self.hass.async_create_background_task(
                self._async_poll_telemetry(),
                name=f"vector_telemetry_poll_{self.entry.entry_id}",
            )

    async def _async_poll_telemetry(self) -> None:
        """Refresh telemetry independently of event stream notifications."""
        while True:
            await asyncio.sleep(_TELEMETRY_POLL_INTERVAL_SECONDS)
            if not self.entry.pref_disable_polling:
                await self.async_refresh()

    async def async_shutdown(self) -> None:
        """Disconnect active client resources."""
        self._shutting_down = True
        self._motor_shutdown = True
        self._photo_shutdown = True
        self._face_shutdown = True
        self._audio_shutdown = True
        await self.async_cancel_audio()
        await self.async_cancel_face_command()
        await self.async_cancel_motor_command()
        # Wait for an already-dispatched photo request before disconnecting.
        async with self._photo_lock:
            self.photo_ids = None
        await super().async_shutdown()
        if self._telemetry_poll_task is not None:
            self._telemetry_poll_task.cancel()
            try:
                await self._telemetry_poll_task
            except asyncio.CancelledError:
                pass
            self._telemetry_poll_task = None

        if self._event_listener_task is not None:
            self._event_listener_task.cancel()
            try:
                await self._event_listener_task
            except asyncio.CancelledError:
                pass
            finally:
                self._event_listener_task = None

        await self.async_stop_camera_stream()

        if self._nav_map_stream_task is not None:
            self._nav_map_stream_task.cancel()
            try:
                await self._nav_map_stream_task
            except asyncio.CancelledError:
                pass
            finally:
                self._nav_map_stream_task = None

        async with self._client_lock:
            client = self._client
            self._client = None
            if client is not None:
                await client.disconnect()

    async def _async_get_client(
        self, attempt: _ClientAttempt | None = None
    ) -> tuple[Any, Any]:
        """Get or establish the single connection for this config entry."""
        async with self._client_lock:
            if attempt is not None:
                attempt.generation = self._client_generation
            if self._shutting_down:
                raise HomeAssistantError("Vector is shutting down")
            if self._client is not None:
                if self._messaging is None:
                    raise ValueError("Messaging module was not initialized")
                return self._client, self._messaging

            pyddlvector, messaging = await self._async_get_modules()
            robot_config = await self._async_get_runtime_robot_config(
                pyddlvector, messaging
            )
            client = pyddlvector.VectorClient(
                robot_config,
                stub_factory=lambda channel: messaging.client.ExternalInterfaceStub(
                    channel
                ),
                default_timeout=_DEFAULT_TIMEOUT_SECONDS,
            )
            try:
                await client.connect(timeout=_DEFAULT_TIMEOUT_SECONDS)
                if self._shutting_down:
                    raise HomeAssistantError("Vector is shutting down")
            except (Exception, asyncio.CancelledError):
                try:
                    await client.disconnect()
                except Exception:
                    _LOGGER.debug(
                        "Could not close failed Vector connection", exc_info=True
                    )
                raise
            self._client = client
            return client, messaging

    async def _async_get_modules(self) -> tuple[Any, Any]:
        if self._pyddlvector is not None and self._messaging is not None:
            return self._pyddlvector, self._messaging

        pyddlvector, messaging = await self.hass.async_add_executor_job(
            _load_pyddlvector_modules
        )
        self._pyddlvector = pyddlvector
        self._messaging = messaging
        if self._activity_tracker is None and hasattr(
            pyddlvector, "RobotActivityTracker"
        ):
            self._activity_tracker = pyddlvector.RobotActivityTracker()
        if self._telemetry_filter is None and hasattr(pyddlvector, "TelemetryFilter"):
            self._telemetry_filter = pyddlvector.TelemetryFilter()
        return pyddlvector, messaging

    async def _async_read_current_activity(self, client: Any, messaging: Any) -> str:
        stream = client.stub.EventStream(
            messaging.protocol.EventRequest(),
            timeout=_DEFAULT_TIMEOUT_SECONDS,
        )
        try:
            for _ in range(_MAX_EVENT_READS):
                event_response = await asyncio.wait_for(
                    stream.read(),
                    timeout=_DEFAULT_TIMEOUT_SECONDS,
                )
                if event_response is None or not event_response.HasField("event"):
                    continue
                event = event_response.event
                if self._activity_tracker is not None:
                    self._activity_tracker.observe_event(event)

                event_type = event.WhichOneof("event_type")
                if event_type != "robot_state":
                    continue

                if self._activity_tracker is not None:
                    activity = self._activity_tracker.activity_from_robot_state(
                        event.robot_state
                    )
                    return _normalize_activity_state(activity)

                return _derive_activity_from_robot_state(event.robot_state)
        finally:
            stream.cancel()

        return STATE_UNKNOWN

    def _fire_face_seen(self, face: Any) -> None:
        """Publish a named face observation at most once per minute."""
        name = face.name.strip()
        if not name:
            return

        now = time.monotonic()
        last_seen = self._face_seen_last.get(name)
        if last_seen is not None and now - last_seen < _SIGHTING_INTERVAL_SECONDS:
            return

        self._face_seen_last[name] = now
        self.hass.bus.async_fire(
            "vector_face_seen",
            {"name": name, "face_id": face.face_id, "entry_id": self.entry.entry_id},
        )

    def _fire_cube_seen(self, object_event: Any, light_cube_type: int) -> None:
        """Publish a Light Cube observation at most once per minute."""
        if object_event.WhichOneof("object_event_type") != "robot_observed_object":
            return
        observed_object = object_event.robot_observed_object
        if observed_object.object_type != light_cube_type:
            return

        object_id = observed_object.object_id
        now = time.monotonic()
        last_seen = self._cube_seen_last.get(object_id)
        if last_seen is not None and now - last_seen < _SIGHTING_INTERVAL_SECONDS:
            return

        self._cube_seen_last[object_id] = now
        self.hass.bus.async_fire(
            "vector_cube_seen",
            {"object_id": object_id, "entry_id": self.entry.entry_id},
        )

    async def _async_event_listener_loop(self) -> None:
        """Keep a persistent event stream open and push updates to entities."""
        while True:
            attempt = _ClientAttempt(self._client_generation)
            stream = None
            try:
                client, messaging = await self._async_get_client(attempt)
                stream = client.stub.EventStream(
                    messaging.protocol.EventRequest(),
                )

                while True:
                    try:
                        event_response = await asyncio.wait_for(
                            stream.read(),
                            timeout=_STREAM_READ_TIMEOUT_SECONDS,
                        )
                    except TimeoutError:
                        # Cancelling a pending read also cancels the gRPC call,
                        # so open a new stream instead of reading this one again.
                        break
                    if event_response is None or not event_response.HasField("event"):
                        continue

                    event = event_response.event
                    if self._activity_tracker is not None:
                        self._activity_tracker.observe_event(event)
                    event_type = event.WhichOneof("event_type")

                    has_changes = False
                    if event_type == "robot_state":
                        robot_state = event.robot_state
                        self._latest_robot_state = robot_state
                        previous_activity = self.current_activity
                        if self._activity_tracker is not None:
                            next_activity = _normalize_activity_state(
                                self._activity_tracker.activity_from_robot_state(
                                    robot_state
                                )
                            )
                        else:
                            next_activity = _derive_activity_from_robot_state(
                                robot_state
                            )
                        next_charging = _charging_from_robot_state(robot_state)
                        (
                            next_roll,
                            next_pitch,
                            next_yaw,
                            next_lift_height,
                        ) = _extract_robot_telemetry_snapshot(
                            self._pyddlvector,
                            self._telemetry_filter,
                            robot_state,
                        )

                        if next_activity != self.current_activity:
                            self.current_activity = next_activity
                            has_changes = True
                            if (
                                previous_activity == "sleeping"
                                and next_activity != "sleeping"
                            ):
                                self._async_schedule_camera_stream_restart_on_wake()
                        if next_charging != self.is_charging:
                            self.is_charging = next_charging
                            has_changes = True
                        if next_roll is not None and next_roll != self.orientation_roll_rad:
                            self.orientation_roll_rad = next_roll
                            has_changes = True
                        if next_pitch is not None and next_pitch != self.orientation_pitch_rad:
                            self.orientation_pitch_rad = next_pitch
                            has_changes = True
                        if next_yaw is not None and next_yaw != self.orientation_yaw_rad:
                            self.orientation_yaw_rad = next_yaw
                            has_changes = True
                        if (
                            next_lift_height is not None
                            and next_lift_height != self.lift_height_mm
                        ):
                            self.lift_height_mm = next_lift_height
                            has_changes = True
                    elif event_type == "stimulation_info":
                        has_changes = self._update_stimulation_from_event(
                            event_response.event.stimulation_info
                        )
                    elif event_type == "robot_observed_face":
                        self._fire_face_seen(event.robot_observed_face)
                        continue
                    elif event_type == "object_event":
                        self._fire_cube_seen(
                            event.object_event, messaging.protocol.BLOCK_LIGHTCUBE1
                        )
                        continue
                    else:
                        continue

                    if has_changes:
                        self.async_set_updated_data(None)
            except asyncio.CancelledError:
                raise
            except Exception as err:
                if _is_unauthenticated_error(err):
                    await self._async_handle_auth_failure(
                        "event stream", err, generation=attempt.generation
                    )
                    continue
                _LOGGER.warning(
                    "Vector event stream interrupted: %s",
                    err,
                )
                await asyncio.sleep(_STREAM_RECONNECT_DELAY_SECONDS)
            finally:
                if stream is not None:
                    stream.cancel()

    async def _async_read_battery_state(
        self, client: Any, messaging: Any
    ) -> tuple[float, str, bool]:
        response = await client.rpc(
            "BatteryState",
            messaging.protocol.BatteryStateRequest(),
            timeout=_DEFAULT_TIMEOUT_SECONDS,
        )

        level_value = int(getattr(response, "battery_level", 0))
        level_name = _normalize_battery_level_name(
            _enum_name(messaging.protocol.BatteryLevel, level_value),
        )
        battery_volts = float(getattr(response, "battery_volts", 0.0))
        is_charging = bool(getattr(response, "is_charging", False))
        return battery_volts, level_name, is_charging

    async def _async_read_firmware_version(
        self, client: Any, messaging: Any
    ) -> str | None:
        response = await client.rpc(
            "VersionState",
            messaging.protocol.VersionStateRequest(),
            timeout=_DEFAULT_TIMEOUT_SECONDS,
        )
        os_version = str(getattr(response, "os_version", "")).strip()
        engine_build_id = str(getattr(response, "engine_build_id", "")).strip()
        return os_version or engine_build_id or None

    async def _async_read_lifetime_stats(self, client: Any) -> Any | None:
        if self._pyddlvector is None:
            return None

        try:
            return await self._pyddlvector.fetch_lifetime_statistics(
                client,
                timeout=_DEFAULT_TIMEOUT_SECONDS,
            )
        except Exception as err:
            if _is_unauthenticated_error(err):
                raise
            _LOGGER.debug("Failed to read lifetime stats: %s", err)
            return None

    @property
    def photo_management_enabled(self) -> bool:
        """Return whether photo management is enabled for this robot."""
        return self.entry.options.get(CONF_PHOTO_MANAGEMENT) is True

    async def _async_read_photo_ids_locked(self, client: Any) -> None:
        """Refresh IDs while holding the photo lock, without affecting telemetry."""
        if (
            not self.photo_management_enabled
            or self._photo_shutdown
            or client is not self._client
            or self._pyddlvector is None
        ):
            self.photo_ids = None
            return
        try:
            photo_ids = await self._pyddlvector.fetch_photo_ids(
                client, timeout=_DEFAULT_TIMEOUT_SECONDS
            )
        except Exception as err:  # noqa: BLE001 - optional photo errors must not fail telemetry.
            self.photo_ids = None
            _LOGGER.debug("Failed to refresh Vector photos: %s", type(err).__name__)
            return
        if (
            self.photo_management_enabled
            and not self._photo_shutdown
            and client is self._client
        ):
            self.photo_ids = photo_ids
        else:
            self.photo_ids = None

    async def _async_refresh_photo_ids(self, client: Any) -> None:
        """Serialize photo polling with deletions."""
        if not self.photo_management_enabled or self._photo_shutdown:
            self.photo_ids = None
            return
        async with self._photo_lock:
            await self._async_read_photo_ids_locked(client)

    async def async_delete_photo(self, photo_id: int) -> None:
        """Delete a single photo once, then refresh the IDs."""
        async with self._photo_lock:
            if not self.photo_management_enabled or self._photo_shutdown:
                raise ServiceValidationError(
                    "Photo management is disabled for this Vector"
                )
            client = self._client
            if client is None or self._pyddlvector is None or not client.connected:
                raise HomeAssistantError("Vector is not connected")
            try:
                await self._pyddlvector.delete_photo(
                    client, photo_id, timeout=_DEFAULT_TIMEOUT_SECONDS
                )
            except (Exception, asyncio.CancelledError):
                # A failed or cancelled response may not mean that no deletion occurred.
                self.photo_ids = None
                self.async_update_listeners()
                raise
            self.photo_ids = None
            try:
                await self._async_read_photo_ids_locked(client)
            finally:
                self.async_update_listeners()

    @property
    def face_management_enabled(self) -> bool:
        """Return whether explicit face management is enabled for this robot."""
        return self.entry.options.get(CONF_FACE_MANAGEMENT) is True

    async def async_run_face_command(
        self, service: str, *, face_id: int | None = None, name: str | None = None
    ) -> dict[str, Any] | None:
        """Run one face request without queueing, retrying or retaining enrollment data."""
        if not self.face_management_enabled or self._face_shutdown:
            raise ServiceValidationError("Face management is disabled for this Vector")
        if service == SERVICE_ADD_FACE and self._motor_stop_unacknowledged:
            raise ServiceValidationError(
                "Previous motor stop was not acknowledged. Check Vector before enrollment."
            )
        if (
            self._motor_behavior_lock.locked()
            or self._motor_stop_lock.locked()
            or self._face_task is not None
        ):
            raise ServiceValidationError(
                "Vector already has a face or behavior command"
            )
        client = self._client
        module = self._pyddlvector
        if client is None or module is None or not client.connected:
            raise HomeAssistantError("Vector is not connected")

        async with self._motor_behavior_lock:
            if service == SERVICE_LIST_FACES:
                request = module.fetch_enrolled_faces(
                    client, timeout=_DEFAULT_TIMEOUT_SECONDS
                )
            elif service == SERVICE_ADD_FACE:
                request = module.enroll_face(
                    client, name, timeout=FACE_ENROLLMENT_TIMEOUT_SECONDS
                )
            elif service == SERVICE_RENAME_FACE:
                request = module.rename_enrolled_face(
                    client, face_id, name, timeout=_DEFAULT_TIMEOUT_SECONDS
                )
            elif service == SERVICE_DELETE_FACE:
                request = module.delete_enrolled_face(
                    client, face_id, timeout=_DEFAULT_TIMEOUT_SECONDS
                )
            else:
                raise ServiceValidationError("Unsupported face management action")

            task = asyncio.create_task(request)
            self._face_task = task
            try:
                result = await task
                if (
                    not self.face_management_enabled
                    or self._face_shutdown
                    or client is not self._client
                ):
                    raise ServiceValidationError(
                        "Face management request was cancelled"
                    )
                if service == SERVICE_LIST_FACES:
                    return {
                        "faces": [
                            {"face_id": face.face_id, "name": face.name}
                            for face in result
                        ]
                    }
                return None
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
                raise ServiceValidationError(
                    "Face management request was cancelled"
                ) from None
            except HomeAssistantError:
                raise
            except module.VectorProtocolError as err:
                raise ServiceValidationError(str(err)) from None
            except Exception:  # noqa: BLE001 - avoid leaking SDK failure details.
                # A transport error may contain sensitive robot or enrollment data.
                raise HomeAssistantError(
                    "Vector face management request failed. Check the robot connection and enrollment state."
                ) from None
            finally:
                self._face_task = None

    async def async_cancel_face_command(self) -> None:
        """Cancel an active face request and await SDK enrollment cleanup."""
        task = self._face_task
        if task is None or task.done():
            return
        if not task.cancelling():
            task.cancel()
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
        except Exception:  # noqa: BLE001 - keep shutdown safe without leaking SDK details.
            _LOGGER.warning(
                "Vector face management cancellation could not be confirmed"
            )

    @property
    def audio_playback_enabled(self) -> bool:
        """Return whether local audio playback is enabled."""
        return self.entry.options.get(CONF_AUDIO_PLAYBACK) is True

    async def async_play_audio(self, media_id: str, volume: int) -> None:
        """Read a local WAV and play it once without queuing."""
        if not self.audio_playback_enabled or self._audio_shutdown:
            raise ServiceValidationError("Audio playback is disabled for this Vector")
        if self._motor_stop_unacknowledged:
            raise ServiceValidationError(
                "Previous motor stop was not acknowledged. Check Vector before playback."
            )
        if (
            self._motor_behavior_lock.locked()
            or self._motor_stop_lock.locked()
            or self._audio_task is not None
        ):
            raise ServiceValidationError("Vector already has a motor or behavior command")
        client = self._client
        module = self._pyddlvector
        if client is None or module is None or not client.connected:
            raise HomeAssistantError("Vector is not connected")

        async def play() -> None:
            try:
                async with asyncio.timeout(_DEFAULT_TIMEOUT_SECONDS):
                    audio = await self.hass.async_add_executor_job(
                        read_local_wav,
                        dict(self.hass.config.media_dirs),
                        media_id,
                        module.MAX_AUDIO_BYTES,
                    )
            except TimeoutError:
                raise HomeAssistantError("Timed out reading local WAV file") from None
            if (
                not self.audio_playback_enabled
                or self._audio_shutdown
                or client is not self._client
                or not client.connected
            ):
                raise ServiceValidationError("Audio playback was cancelled")
            await module.play_audio(
                client, audio, volume=volume, timeout=AUDIO_PLAYBACK_TIMEOUT_SECONDS
            )

        async with self._motor_behavior_lock:
            task = asyncio.create_task(play())
            self._audio_task = task
            try:
                await task
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
                raise ServiceValidationError("Audio playback was cancelled") from None
            except HomeAssistantError:
                raise
            except module.VectorProtocolError as err:
                raise ServiceValidationError(str(err)) from None
            except Exception:  # noqa: BLE001 - avoid leaking SDK failure details.
                raise HomeAssistantError(
                    "Vector audio playback failed. Check the robot connection and WAV format."
                ) from None
            finally:
                self._audio_task = None

    async def async_cancel_audio(self) -> None:
        """Cancel pending playback and await the SDK's bounded cleanup."""
        task = self._audio_task
        if task is None or task.done():
            return
        if not task.cancelling():
            task.cancel()
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
        except Exception:  # noqa: BLE001 - keep shutdown safe.
            _LOGGER.warning("Vector audio cancellation could not be confirmed")

    async def _async_read_master_volume(self, client: Any) -> str | None:
        if self._pyddlvector is None:
            return None

        try:
            value = await self._pyddlvector.fetch_master_volume(
                client,
                timeout=_DEFAULT_TIMEOUT_SECONDS,
            )
        except Exception as err:
            if _is_unauthenticated_error(err):
                raise
            _LOGGER.debug("Failed to read master volume: %s", err)
            return None

        normalized = str(value).strip().lower()
        if normalized not in MASTER_VOLUME_OPTIONS:
            _LOGGER.debug(
                "Ignoring unsupported master volume value from robot: %s", value
            )
            return None
        return normalized

    async def _async_read_eye_color(self, client: Any) -> Any | None:
        if self._pyddlvector is None:
            return None

        try:
            return await self._pyddlvector.fetch_eye_color(
                client,
                timeout=_DEFAULT_TIMEOUT_SECONDS,
            )
        except Exception as err:
            if _is_unauthenticated_error(err):
                raise
            _LOGGER.debug("Failed to read eye color: %s", err)
            return None

    async def _async_read_robot_preferences(self, client: Any) -> None:
        if self._pyddlvector is None:
            return

        async with self._settings_lock:
            try:
                preferences = await self._pyddlvector.fetch_robot_preferences(
                    client, timeout=_DEFAULT_TIMEOUT_SECONDS
                )
            except self._pyddlvector.VectorError as err:
                if _is_unauthenticated_error(err):
                    raise
                _LOGGER.debug("Failed to read robot preferences: %s", err)
                return

            for key, (field, options) in ROBOT_PREFERENCE_OPTIONS.items():
                value = getattr(preferences, field)
                self.robot_preferences[key] = next(
                    (option for option, raw in options.items() if raw == value), None
                )

            for field in ROBOT_PREFERENCE_TEXT_FIELDS:
                value = getattr(preferences, field)
                self.robot_preferences[field] = (
                    value
                    if value is not None and len(value) <= MAX_LENGTH_STATE_STATE
                    else None
                )

    async def async_set_robot_preference(self, key: str, value: str) -> None:
        """Write one robot preference and publish it after acceptance."""
        if key in ROBOT_PREFERENCE_OPTIONS:
            field, options = ROBOT_PREFERENCE_OPTIONS[key]
            if value not in options:
                raise ValueError(f"Unsupported {key} option: {value}")
            raw_value = options[value]
        elif key in ROBOT_PREFERENCE_TEXT_FIELDS:
            field = key
            value = value.strip()
            if not value or len(value) > MAX_LENGTH_STATE_STATE:
                raise ValueError(f"{key} must contain 1–{MAX_LENGTH_STATE_STATE} characters")
            raw_value = value
        else:
            raise ValueError(f"Unsupported robot preference: {key}")

        async def _apply(attempt: _ClientAttempt) -> None:
            async with self._settings_lock:
                client, _ = await self._async_get_client(attempt)
                pyddlvector, _ = await self._async_get_modules()
                await pyddlvector.update_robot_preferences(
                    client,
                    timeout=_DEFAULT_TIMEOUT_SECONDS,
                    **{field: raw_value},
                )
                self.robot_preferences[key] = value
                self.async_set_updated_data(None)

        await self._async_execute_with_auth_retry(f"set {key}", _apply)

    async def async_set_master_volume(self, value: str) -> None:
        """Update robot master volume and push state update."""
        normalized = value.strip().lower()
        if normalized not in MASTER_VOLUME_OPTIONS:
            raise ValueError(f"Unsupported master volume option: {value}")

        async def _apply(attempt: _ClientAttempt) -> None:
            async with self._settings_lock:
                client, _ = await self._async_get_client(attempt)
                pyddlvector, _ = await self._async_get_modules()
                selected = await pyddlvector.update_master_volume(
                    client,
                    normalized,
                    timeout=_DEFAULT_TIMEOUT_SECONDS,
                )
                self.master_volume = str(selected).strip().lower()
                self.async_set_updated_data(None)

        await self._async_execute_with_auth_retry("set master volume", _apply)

    async def async_say_text(
        self,
        *,
        text: str,
        use_vector_voice: bool = True,
        duration_scalar: float = 1.0,
        pitch_scalar: float = 0.0,
    ) -> None:
        """Speak text using the robot TTS engine."""
        normalized_text = text.strip()
        if not normalized_text:
            raise ValueError("Text must not be empty")

        if not (0.05 <= duration_scalar <= 20.0):
            raise ValueError("duration_scalar must be between 0.05 and 20.0")
        if not (-1.0 <= pitch_scalar <= 1.0):
            raise ValueError("pitch_scalar must be between -1.0 and 1.0")

        async def _apply(attempt: _ClientAttempt) -> None:
            client, messaging = await self._async_get_client(attempt)
            request_kwargs: dict[str, Any] = {
                "text": normalized_text,
                "use_vector_voice": bool(use_vector_voice),
                "duration_scalar": float(duration_scalar),
            }
            if pitch_scalar != 0.0:
                request_kwargs["pitch_scalar"] = float(pitch_scalar)
            request = messaging.protocol.SayTextRequest(**request_kwargs)

            if hasattr(client.stub, "BehaviorControl"):
                try:
                    await self._async_say_text_with_behavior_control(
                        client,
                        messaging,
                        request,
                        priority=messaging.protocol.ControlRequest.DEFAULT,
                    )
                except ValueError as err:
                    if (
                        "did not grant behavior control" not in str(err).lower()
                        or not await self._async_wait_until_awake_for_say_text(
                            timeout=_SAY_TEXT_WAKE_WAIT_TIMEOUT_SECONDS
                        )
                    ):
                        raise
                    await self._async_say_text_with_behavior_control(
                        client,
                        messaging,
                        request,
                        priority=messaging.protocol.ControlRequest.DEFAULT,
                    )
                return

            await client.rpc("SayText", request, timeout=_DEFAULT_TIMEOUT_SECONDS)

        async with self._motor_behavior_lock:
            await self._async_execute_with_auth_retry("say text", _apply)

    async def _async_wait_until_awake_for_say_text(self, *, timeout: float) -> bool:
        """Wait until robot is no longer in sleeping activity state."""
        elapsed = 0.0
        while elapsed < timeout:
            if self.current_activity != "sleeping":
                return True
            await asyncio.sleep(_SAY_TEXT_WAKE_POLL_INTERVAL_SECONDS)
            elapsed += _SAY_TEXT_WAKE_POLL_INTERVAL_SECONDS
        return self.current_activity != "sleeping"

    async def _async_say_text_with_behavior_control(
        self,
        client: Any,
        messaging: Any,
        say_text_request: Any,
        *,
        priority: int,
    ) -> None:
        """Run one SayText call while holding a live behavior-control stream."""
        if not hasattr(client.stub, "BehaviorControl"):
            raise ValueError("BehaviorControl not supported by robot stub")

        stream = None
        granted = False
        try:
            stream = client.stub.BehaviorControl(
                timeout=_DEFAULT_TIMEOUT_SECONDS,
            )
            await stream.write(
                messaging.protocol.BehaviorControlRequest(
                    control_request=messaging.protocol.ControlRequest(
                        priority=priority,
                    )
                )
            )

            for _ in range(5):
                response = await asyncio.wait_for(
                    stream.read(),
                    timeout=_DEFAULT_TIMEOUT_SECONDS,
                )
                if response is None:
                    continue

                response_type = response.WhichOneof("response_type")
                if response_type == "control_granted_response":
                    granted = True
                    break
                if response_type in {
                    "control_lost_event",
                    "reserved_control_lost_event",
                }:
                    break

            if not granted:
                raise ValueError("Vector did not grant behavior control for SayText")

            await client.rpc(
                "SayText",
                say_text_request,
                timeout=_DEFAULT_TIMEOUT_SECONDS,
            )
        finally:
            if stream is not None:
                try:
                    await stream.write(
                        messaging.protocol.BehaviorControlRequest(
                            control_release=messaging.protocol.ControlRelease(),
                        )
                    )
                except Exception:
                    _LOGGER.debug(
                        "Failed sending behavior control release after SayText",
                        exc_info=True,
                    )

                try:
                    await stream.done_writing()
                except Exception:
                    pass

                stream.cancel()

    async def async_trigger_quick_action(self, action_key: str) -> None:
        """Trigger one supported quick action intent."""
        intent = QUICK_ACTION_INTENTS.get(action_key)
        if intent is None:
            raise ValueError(f"Unsupported quick action: {action_key}")

        async def _apply(attempt: _ClientAttempt) -> None:
            client, messaging = await self._async_get_client(attempt)
            request = messaging.protocol.AppIntentRequest(intent=intent)
            if hasattr(client.stub, "AppIntent"):
                await client.rpc(
                    "AppIntent",
                    request,
                    timeout=_DEFAULT_TIMEOUT_SECONDS,
                )
                return

            await client.unary_unary(
                _APP_INTENT_RPC_PATH,
                request,
                request_serializer=messaging.protocol.AppIntentRequest.SerializeToString,
                response_deserializer=messaging.protocol.AppIntentResponse.FromString,
                timeout=_DEFAULT_TIMEOUT_SECONDS,
            )

        async with self._motor_behavior_lock:
            await self._async_execute_with_auth_retry("quick action", _apply)

    @property
    def expert_motor_control_enabled(self) -> bool:
        """Return whether direct motor control is enabled for this robot."""
        return self.entry.options.get(CONF_EXPERT_MOTOR_CONTROL) is True

    def _motor_client(self) -> Any:
        """Require an existing connection; never reconnect to execute stale input."""
        if self._client is None or not self._client.connected:
            raise HomeAssistantError("Vector is not connected")
        return self._client

    async def async_run_motor_command(
        self, service: str, duration: float, parameters: dict[str, float]
    ) -> None:
        """Run one bounded motor command without queuing or retrying."""
        if not self.expert_motor_control_enabled or self._motor_shutdown:
            raise ServiceValidationError("Expert motor control is disabled for this Vector")
        if self._motor_stop_unacknowledged:
            raise ServiceValidationError(
                "Previous motor stop was not acknowledged. Check Vector and call stop before moving again."
            )
        if (
            self._motor_behavior_lock.locked()
            or self._motor_stop_lock.locked()
            or self._motor_task is not None
        ):
            raise ServiceValidationError("Vector already has a motor or behavior command")

        client = self._motor_client()
        methods = {
            SERVICE_DRIVE_WHEELS: client.drive_wheels_for,
            SERVICE_MOVE_HEAD: client.move_head_for,
            SERVICE_MOVE_LIFT: client.move_lift_for,
        }
        if service not in methods:
            raise ServiceValidationError("Unsupported motor command")

        async with self._motor_behavior_lock:
            task = asyncio.create_task(
                methods[service](
                    duration=duration, timeout=MOTOR_RPC_TIMEOUT_SECONDS, **parameters
                )
            )
            self._motor_task = task
            try:
                await task
            except asyncio.CancelledError:
                # The stop action cancels the motor task, not the service caller.
                if asyncio.current_task().cancelling():
                    raise
            finally:
                if client.motor_stop_unacknowledged:
                    self._motor_stop_unacknowledged = True
                self._motor_task = None

    async def _async_cancel_active_motor_command(self) -> bool:
        """Cancel an active motor command and wait for its stop/release cleanup."""
        task = self._motor_task
        if task is None or task.done():
            return False
        if not task.cancelling():
            task.cancel()
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
        return True

    async def async_cancel_motor_command(self) -> None:
        """Cancel active movement when disabling, unloading or resetting the client."""
        async with self._motor_stop_lock:
            try:
                await self._async_cancel_active_motor_command()
            except Exception:
                _LOGGER.warning("Vector motor stop could not be confirmed", exc_info=True)

    async def async_stop_motors(self) -> None:
        """Stop the current motor command, or explicitly stop an idle robot."""
        if not self.expert_motor_control_enabled or self._motor_shutdown:
            raise ServiceValidationError("Expert motor control is disabled for this Vector")
        async with self._motor_stop_lock:
            if await self._async_cancel_active_motor_command():
                return
            self._motor_stop_unacknowledged = True
            client = self._motor_client()
            await client.stop_motors(timeout=MOTOR_RPC_TIMEOUT_SECONDS)
            self._motor_stop_unacknowledged = False

    async def async_set_eye_color_preset(self, value: str) -> None:
        """Update robot eye color preset and push state update."""
        normalized = value.strip().lower()
        if normalized not in EYE_COLOR_PRESET_OPTIONS:
            raise ValueError(f"Unsupported eye color preset: {value}")

        async def _apply(attempt: _ClientAttempt) -> None:
            async with self._settings_lock:
                client, _ = await self._async_get_client(attempt)
                pyddlvector, _ = await self._async_get_modules()
                selected = await pyddlvector.update_eye_color_preset(
                    client,
                    normalized,
                    timeout=_DEFAULT_TIMEOUT_SECONDS,
                )
                self.eye_color_preset = str(selected).strip().lower()
                self.eye_color_custom_enabled = False
                self.async_set_updated_data(None)

        await self._async_execute_with_auth_retry("set eye color preset", _apply)

    async def async_set_custom_eye_color(
        self,
        *,
        hue: float,
        saturation: float,
    ) -> None:
        """Update robot custom eye color and push state update."""
        async def _apply(attempt: _ClientAttempt) -> None:
            async with self._settings_lock:
                client, _ = await self._async_get_client(attempt)
                pyddlvector, _ = await self._async_get_modules()
                normalized_hue, normalized_saturation = (
                    await pyddlvector.update_custom_eye_color(
                        client,
                        hue=float(hue),
                        saturation=float(saturation),
                        timeout=_DEFAULT_TIMEOUT_SECONDS,
                    )
                )
                self.eye_color_custom_enabled = True
                self.eye_color_custom_hue = float(normalized_hue)
                self.eye_color_custom_saturation = float(normalized_saturation)
                self.async_set_updated_data(None)

        await self._async_execute_with_auth_retry("set custom eye color", _apply)

    def async_register_camera(self) -> None:
        """Allow the enabled vision entity to request frames."""
        self._camera_entity_added = not self._shutting_down

    async def async_start_camera_stream(self) -> None:
        """Ensure persistent camera stream task is running when requested."""
        async with self._camera_stream_lock:
            if (
                self._shutting_down
                or not self._camera_entity_added
                or self._camera_stream_running()
            ):
                return
            self._start_camera_stream_task()

    def _camera_stream_running(self) -> bool:
        return (
            self._camera_stream_task is not None and not self._camera_stream_task.done()
        )

    def _start_camera_stream_task(self) -> None:
        self._camera_stream_task = self.hass.async_create_background_task(
            self._async_camera_stream_loop(),
            name=f"vector_camera_stream_{self.entry.entry_id}",
        )

    async def _async_cancel_camera_stream_task(self) -> None:
        if self._camera_stream_task is not None:
            self._camera_stream_task.cancel()
            try:
                await self._camera_stream_task
            except asyncio.CancelledError:
                pass
            finally:
                self._camera_stream_task = None
        self.camera_frame = None
        self.camera_frame_updated_monotonic = None
        self._camera_frame_event.clear()

    async def async_stop_camera_stream(self) -> None:
        """Stop the removed vision entity's stream and clear cached images."""
        self._camera_entity_added = False
        async with self._camera_stream_lock:
            await self._async_cancel_camera_stream_task()
            if self._image_stream_enable_requested:
                self._image_stream_enable_requested = False
                # The feed is cancelled before taking the client lock, since it
                # may be waiting for a connection or authentication reset itself.
                async with self._client_lock:
                    client = self._client
                    if client is not None:
                        try:
                            await client.api.enable_image_streaming(
                                enable=False, timeout=_DEFAULT_TIMEOUT_SECONDS
                            )
                        except asyncio.CancelledError:
                            raise
                        except self._pyddlvector.VectorError as err:
                            _LOGGER.debug("Failed to disable image streaming: %s", err)
        if self._wake_camera_restart_task is not None:
            await self._wake_camera_restart_task

    async def async_get_latest_camera_frame(
        self,
        *,
        wait_timeout: float = 1.0,
    ) -> bytes | None:
        """Return latest JPEG frame, optionally waiting for first frame."""
        await self.async_start_camera_stream()
        if self._shutting_down or not self._camera_entity_added:
            return None

        if self.camera_frame is not None:
            return self.camera_frame

        try:
            await asyncio.wait_for(
                self._camera_frame_event.wait(), timeout=wait_timeout
            )
        except TimeoutError:
            return None

        return self.camera_frame

    async def async_start_nav_map_stream(self) -> None:
        """Ensure persistent nav map stream task is running."""
        async with self._nav_map_stream_lock:
            if (
                self._nav_map_stream_task is not None
                and not self._nav_map_stream_task.done()
            ):
                return
            self._nav_map_stream_task = self.hass.async_create_background_task(
                self._async_nav_map_stream_loop(),
                name=f"vector_nav_map_stream_{self.entry.entry_id}",
            )

    async def async_get_latest_nav_map_frame(
        self,
        *,
        wait_timeout: float | None = _NAV_MAP_WAIT_TIMEOUT_SECONDS,
    ) -> bytes | None:
        """Return latest nav map PNG frame, optionally waiting for first frame."""
        await self.async_start_nav_map_stream()

        if self.nav_map_frame is not None:
            return self.nav_map_frame

        try:
            if wait_timeout is None:
                await self._nav_map_frame_event.wait()
            else:
                await asyncio.wait_for(
                    self._nav_map_frame_event.wait(), timeout=wait_timeout
                )
        except TimeoutError:
            return None

        return self.nav_map_frame

    def async_add_nav_map_listener(self, update_callback: Callable[[], None]) -> Callable[[], None]:
        """Register callback for nav-map frame updates."""
        self._nav_map_listeners.add(update_callback)

        def _remove_listener() -> None:
            self._nav_map_listeners.discard(update_callback)

        return _remove_listener

    def _async_notify_nav_map_listeners(self) -> None:
        """Notify registered nav-map listeners about a new frame."""
        for update_callback in tuple(self._nav_map_listeners):
            update_callback()

    def _nav_map_robot_pose_provider(self) -> Any | None:
        """Return current robot pose in nav-map coordinates when available."""
        if self._pyddlvector is None:
            return None
        if not hasattr(self._pyddlvector, "nav_map_robot_pose_from_state"):
            return None
        robot_state = self._latest_robot_state
        if robot_state is None:
            return None
        return self._pyddlvector.nav_map_robot_pose_from_state(robot_state)

    async def _async_nav_map_stream_loop(self) -> None:
        """Keep nav-map feed stream and cache latest rendered PNG frame."""
        while True:
            attempt = _ClientAttempt(self._client_generation)
            try:
                client, _ = await self._async_get_client(attempt)
                pyddlvector, _ = await self._async_get_modules()
                if not hasattr(pyddlvector, "iter_nav_map_frames"):
                    _LOGGER.debug(
                        "pyddlvector does not provide iter_nav_map_frames; nav map camera disabled"
                    )
                    return

                async for frame in pyddlvector.iter_nav_map_frames(
                    client,
                    frequency=_NAV_MAP_FEED_FREQUENCY_HZ,
                    max_side=_NAV_MAP_MAX_SIDE_PIXELS,
                    read_timeout=_CAMERA_STREAM_READ_TIMEOUT_SECONDS,
                    reconnect_delay=_NAV_MAP_RECONNECT_DELAY_SECONDS,
                    min_coverage_ratio=_NAV_MAP_MIN_COVERAGE_RATIO,
                    robot_pose_provider=self._nav_map_robot_pose_provider,
                ):
                    frame_bytes = bytes(getattr(frame, "data", b""))
                    if not frame_bytes:
                        continue
                    if frame_bytes == self.nav_map_frame:
                        continue
                    self.nav_map_frame = frame_bytes
                    self.nav_map_frame_updated_monotonic = time.monotonic()
                    self._nav_map_frame_event.set()
                    self._async_notify_nav_map_listeners()
            except asyncio.CancelledError:
                raise
            except Exception as err:
                if _is_unauthenticated_error(err):
                    await self._async_handle_auth_failure(
                        "nav map stream", err, generation=attempt.generation
                    )
                    continue
                details = str(err).strip()
                if details:
                    _LOGGER.debug("Vector nav map stream interrupted: %s", details)
                else:
                    _LOGGER.debug(
                        "Vector nav map stream interrupted (%s)",
                        err.__class__.__name__,
                        exc_info=True,
                    )
                await asyncio.sleep(_NAV_MAP_RECONNECT_DELAY_SECONDS)
                continue

            await asyncio.sleep(_NAV_MAP_RECONNECT_DELAY_SECONDS)

    async def _async_camera_stream_loop(self) -> None:
        """Keep persistent camera feed stream and cache latest frame."""
        while True:
            attempt = _ClientAttempt(self._client_generation)
            stream = None
            try:
                client, messaging = await self._async_get_client(attempt)
                await self._async_enable_image_streaming(client)
                stream = client.stub.CameraFeed(messaging.protocol.CameraFeedRequest())

                while True:
                    response = await asyncio.wait_for(
                        stream.read(),
                        timeout=_CAMERA_STREAM_READ_TIMEOUT_SECONDS,
                    )
                    if response is None:
                        continue

                    frame = _extract_camera_frame_bytes(self._pyddlvector, response)
                    if frame is None:
                        continue

                    # Keep only newest frame to prevent queue/latency buildup.
                    self.camera_frame = frame
                    self.camera_frame_updated_monotonic = time.monotonic()
                    self._camera_frame_event.set()
            except asyncio.CancelledError:
                raise
            except Exception as err:
                if _is_unauthenticated_error(err):
                    await self._async_handle_auth_failure(
                        "camera stream", err, generation=attempt.generation
                    )
                    continue
                if isinstance(err, TimeoutError):
                    _LOGGER.debug(
                        "Vector camera stream timed out waiting for frames; reconnecting"
                    )
                    await asyncio.sleep(_CAMERA_RECONNECT_DELAY_SECONDS)
                    continue
                details = str(err).strip()
                if details:
                    _LOGGER.debug("Vector camera stream interrupted: %s", details)
                else:
                    _LOGGER.debug(
                        "Vector camera stream interrupted (%s)",
                        err.__class__.__name__,
                        exc_info=True,
                    )
                await asyncio.sleep(_CAMERA_RECONNECT_DELAY_SECONDS)
            finally:
                if stream is not None:
                    stream.cancel()

    async def _async_enable_image_streaming(self, client: Any) -> None:
        """Enable image streaming for an active vision camera."""
        if self.current_activity == "sleeping":
            return

        try:
            # Record the attempt before awaiting the RPC, so cancellation still
            # triggers a best-effort disable when the entity is removed.
            self._image_stream_enable_requested = True
            await client.api.enable_image_streaming(
                enable=True,
                enable_high_resolution=False,
                timeout=_DEFAULT_TIMEOUT_SECONDS,
            )
        except asyncio.CancelledError:
            raise
        except self._pyddlvector.VectorError as err:
            _LOGGER.debug("Failed to enable image streaming: %s", err)

    def _async_schedule_camera_stream_restart_on_wake(self) -> None:
        """Restart an active camera stream after waking up."""
        if (
            self._shutting_down
            or not self._camera_entity_added
            or not self._camera_stream_running()
        ):
            return
        if (
            self._wake_camera_restart_task is not None
            and not self._wake_camera_restart_task.done()
        ):
            return
        self._wake_camera_restart_task = self.hass.async_create_background_task(
            self._async_restart_camera_stream_on_wake(),
            name=f"vector_wake_restart_camera_stream_{self.entry.entry_id}",
        )

    async def _async_restart_camera_stream_on_wake(self) -> None:
        """Restart running camera stream task to reduce wake-to-frame latency."""
        try:
            async with self._camera_stream_lock:
                if (
                    self._shutting_down
                    or not self._camera_entity_added
                    or not self._camera_stream_running()
                ):
                    return
                await self._async_cancel_camera_stream_task()
                if self._camera_entity_added and not self._shutting_down:
                    self._start_camera_stream_task()
        finally:
            self._wake_camera_restart_task = None

    def _update_stimulation_from_event(self, stimulation_info: Any) -> bool:
        pyddlvector = self._pyddlvector
        if pyddlvector is not None and hasattr(pyddlvector, "parse_stimulation_info"):
            parsed = pyddlvector.parse_stimulation_info(stimulation_info)
            next_snapshot = (
                float(parsed.value),
                float(parsed.velocity),
                float(parsed.accel),
                float(parsed.value_before_event),
                float(parsed.min_value),
                float(parsed.max_value),
                tuple(str(event) for event in parsed.emotion_events),
            )
        else:
            next_snapshot = _normalize_stimulation_snapshot(stimulation_info)

        current_snapshot = (
            self.stimulation_value,
            self.stimulation_velocity,
            self.stimulation_accel,
            self.stimulation_value_before_event,
            self.stimulation_min_value,
            self.stimulation_max_value,
            self.stimulation_emotion_events,
        )
        if current_snapshot == next_snapshot:
            return False

        (
            self.stimulation_value,
            self.stimulation_velocity,
            self.stimulation_accel,
            self.stimulation_value_before_event,
            self.stimulation_min_value,
            self.stimulation_max_value,
            self.stimulation_emotion_events,
        ) = next_snapshot
        return True

    async def _async_execute_with_auth_retry(self, source: str, operation) -> Any:
        """Execute one operation, retrying once after auth reset on 401/UNAUTHENTICATED."""
        attempt = _ClientAttempt(self._client_generation)
        try:
            return await operation(attempt)
        except Exception as err:
            if not _is_unauthenticated_error(err):
                raise
            await self._async_handle_auth_failure(
                source, err, apply_backoff=False, generation=attempt.generation
            )
            return await operation(_ClientAttempt(self._client_generation))

    async def _async_handle_auth_failure(
        self,
        source: str,
        err: Exception,
        *,
        apply_backoff: bool = True,
        generation: int | None = None,
    ) -> None:
        if not await self._async_reset_client(
            clear_robot_config=True, generation=generation
        ):
            return
        delay = 0.0
        if apply_backoff:
            async with self._auth_backoff_lock:
                delay = self._auth_backoff_delay_seconds
                self._auth_backoff_delay_seconds = min(
                    self._auth_backoff_delay_seconds * 2,
                    _AUTH_BACKOFF_MAX_DELAY_SECONDS,
                )

            _LOGGER.warning(
                "Vector %s authentication failed; backing off for %.0fs: %s",
                source,
                delay,
                err,
            )
        else:
            _LOGGER.warning(
                "Vector %s authentication failed; resetting client and retrying once: %s",
                source,
                err,
            )
        if delay > 0:
            await asyncio.sleep(delay)

    async def _async_reset_client(
        self, *, clear_robot_config: bool, generation: int | None = None
    ) -> bool:
        """Invalidate one connection without racing a new connection."""
        async with self._client_lock:
            if self._shutting_down or (
                generation is not None and generation != self._client_generation
            ):
                return False
            self._client_generation += 1
            client = self._client
            self._client = None
            if clear_robot_config:
                self._robot_config = None
            if self.photo_ids is not None:
                self.photo_ids = None
                self.async_update_listeners()
            if self._telemetry_filter is not None and hasattr(
                self._telemetry_filter, "reset"
            ):
                self._telemetry_filter.reset()

            async def cleanup() -> None:
                try:
                    await self.async_cancel_audio()
                    await self.async_cancel_face_command()
                    await self.async_cancel_motor_command()
                finally:
                    if client is not None:
                        try:
                            await client.disconnect()
                        except Exception:
                            _LOGGER.debug(
                                "Vector client disconnect during reset failed",
                                exc_info=True,
                            )

            # Keep reset cleanup and the client lock alive if its caller is cancelled.
            task = asyncio.create_task(cleanup())
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                await task
                raise
            return True

    async def _async_get_runtime_robot_config(
        self, pyddlvector: Any, messaging: Any
    ) -> Any:
        if self._robot_config is not None:
            return self._robot_config

        entry_data = self.entry.data

        host = (entry_data.get(CONF_HOST) or "").strip()
        robot_name = (entry_data.get(CONF_ROBOT_NAME) or "").strip()
        serial = (entry_data.get(CONF_SERIAL) or "").strip() or None
        email = (entry_data.get(CONF_EMAIL) or "").strip() or None
        password = (entry_data.get(CONF_PASSWORD) or "").strip() or None

        if not host or not robot_name:
            raise ValueError("Missing required robot identity values in config entry")
        mode = _resolve_provision_mode(serial=serial, email=email, password=password)
        robot_config = await pyddlvector.provision_runtime_robot(
            mode=mode,
            name=robot_name,
            ip=host,
            serial=serial,
            username=email,
            password=password,
            stub_factory=lambda channel: messaging.client.ExternalInterfaceStub(
                channel
            ),
            request_factory=_auth_request_factory(messaging),
            timeout=_DEFAULT_TIMEOUT_SECONDS,
        )
        serial_value = getattr(robot_config, "serial", None)
        if isinstance(serial_value, str):
            normalized = serial_value.strip().lower()
            self.robot_serial = normalized or None
        else:
            self.robot_serial = None
        self._robot_config = robot_config
        return robot_config

    def set_current_activity(self, activity: str | None) -> None:
        """Set current activity and notify entities."""
        self.current_activity = _normalize_activity_state(activity)
        self.async_set_updated_data(None)


def _derive_activity_from_robot_state(robot_state: Any) -> str:
    """Derive normalized activity string from robot state payload."""
    status = int(getattr(robot_state, "status", 0))
    status &= ~_EXCLUDED_ACTIVITY_STATUS_MASK

    if status & _STATUS_CALM_POWER_MODE:
        return "sleeping"

    left_speed = abs(float(getattr(robot_state, "left_wheel_speed_mmps", 0.0)))
    right_speed = abs(float(getattr(robot_state, "right_wheel_speed_mmps", 0.0)))
    if left_speed + right_speed > 1.0:
        return "moving"

    if status & (
        _STATUS_IS_MOVING | _STATUS_IS_PICKING_OR_PLACING | _STATUS_IS_PATHING
    ):
        return "moving"

    touch_data = getattr(robot_state, "touch_data", None)
    if bool(getattr(touch_data, "is_being_touched", False)):
        return "being_touched"

    carrying_object_id = int(getattr(robot_state, "carrying_object_id", -1))
    if status & _STATUS_IS_CARRYING_BLOCK or carrying_object_id >= 0:
        return "carrying_object"

    if status & _STATUS_IS_CHARGING:
        return "charging"

    if status & _STATUS_IS_ON_CHARGER:
        return "on_charger"

    return "idle"


def _normalize_activity_state(activity: str | None) -> str:
    normalized = (activity or "").strip().lower().replace("-", "_")
    if not normalized:
        return STATE_UNKNOWN

    aliases: dict[str, str] = {
        "falling": "falling",
        "cliff detected": "cliff_detected",
        "being held": "being_held",
        "picked up": "picked_up",
        "exploring from charger": "exploring_from_charger",
        "looking for faces": "looking_for_faces",
        "looking for charger": "looking_for_charger",
        "looking for cubes": "looking_for_cubes",
        "looking for objects": "looking_for_objects",
        "picking or placing object": "picking_or_placing_object",
        "carrying an object": "carrying_object",
        "exploring": "exploring",
        "button pressed": "button_pressed",
        "idle / standing still": "idle",
        "ready": "ready",
        "standing still while carrying an object": "carrying_object",
        "being touched": "being_touched",
        "on charger": "on_charger",
    }
    return aliases.get(normalized, normalized)


def _charging_from_robot_state(robot_state: Any) -> bool:
    status = int(getattr(robot_state, "status", 0))
    return bool(status & _STATUS_IS_CHARGING)


def _enum_name(enum_cls: Any, value: int) -> str:
    try:
        return str(enum_cls.Name(value))
    except ValueError:
        return f"UNKNOWN_{value}"


def _normalize_battery_level_name(level_name: str) -> str:
    normalized = level_name.strip().upper()
    prefix = "BATTERY_LEVEL_"
    if normalized.startswith(prefix):
        normalized = normalized[len(prefix) :]
    return normalized.lower() or STATE_UNKNOWN


def _auth_request_factory(messaging: Any):
    def _build(session_id: str, client_name: str) -> Any:
        return messaging.protocol.UserAuthenticationRequest(
            user_session_id=session_id.encode("utf-8"),
            client_name=client_name.encode("utf-8"),
        )

    return _build


def _load_pyddlvector_modules() -> tuple[Any, Any]:
    """Load pyddlvector + protobuf messaging modules outside the event loop."""
    try:
        import pyddlvector
    except ImportError as err:
        raise ValueError("pyddlvector dependency is not installed") from err

    return pyddlvector, pyddlvector.messaging


def _battery_percentage_from_wirepod_curve(voltage: float) -> int:
    """Mirror wire-pod battery.js percentage conversion from battery volts."""
    max_voltage = 4.1
    mid_voltage = 3.85
    min_voltage = 3.5

    if voltage >= max_voltage:
        percentage = 100.0
    elif voltage >= mid_voltage:
        scaled_voltage = (voltage - mid_voltage) / (max_voltage - mid_voltage)
        percentage = 80 + 20 * math.log10(1 + scaled_voltage * 9)
    elif voltage >= min_voltage:
        scaled_voltage = (voltage - min_voltage) / (mid_voltage - min_voltage)
        percentage = 80 * math.log10(1 + scaled_voltage * 9)
    elif not voltage:
        percentage = 70.0
    else:
        percentage = 0.0

    bounded = max(0, min(100, round(percentage)))
    return int(bounded)


def _normalize_stimulation_snapshot(
    stimulation_info: Any,
) -> tuple[float, float, float, float, float, float, tuple[str, ...]]:
    emotion_events_raw = getattr(stimulation_info, "emotion_events", ())
    emotion_events = tuple(
        event.strip()
        for event in emotion_events_raw
        if isinstance(event, str) and event.strip()
    )

    return (
        float(getattr(stimulation_info, "value", 0.0)),
        float(getattr(stimulation_info, "velocity", 0.0)),
        float(getattr(stimulation_info, "accel", 0.0)),
        float(getattr(stimulation_info, "value_before_event", 0.0)),
        float(getattr(stimulation_info, "min_value", 0.0)),
        float(getattr(stimulation_info, "max_value", 0.0)),
        emotion_events,
    )


def _extract_robot_telemetry_snapshot(
    pyddlvector: Any | None,
    telemetry_filter: Any | None,
    robot_state: Any,
) -> tuple[float | None, float | None, float | None, float | None]:
    if pyddlvector is not None and hasattr(pyddlvector, "extract_robot_telemetry"):
        telemetry = pyddlvector.extract_robot_telemetry(robot_state)
        if telemetry_filter is not None and hasattr(telemetry_filter, "process"):
            telemetry = telemetry_filter.process(telemetry)
            if telemetry is None:
                return (None, None, None, None)
        return (
            float(getattr(telemetry, "roll_rad", 0.0)),
            float(getattr(telemetry, "pitch_rad", 0.0)),
            float(getattr(telemetry, "yaw_rad", 0.0)),
            float(getattr(telemetry, "lift_height_mm", 0.0)),
        )

    pitch_rad = getattr(robot_state, "pose_pitch_rad", None)
    yaw_rad = getattr(robot_state, "pose_angle_rad", None)
    lift_height_mm = getattr(robot_state, "lift_height_mm", None)
    return (
        None,
        float(pitch_rad) if pitch_rad is not None else None,
        float(yaw_rad) if yaw_rad is not None else None,
        float(lift_height_mm) if lift_height_mm is not None else None,
    )


def _extract_camera_frame_bytes(pyddlvector: Any | None, response: Any) -> bytes | None:
    if pyddlvector is not None and hasattr(pyddlvector, "extract_camera_frame"):
        parsed = pyddlvector.extract_camera_frame(response)
        if parsed is not None:
            return bytes(getattr(parsed, "data", b""))

    image_encoding = int(getattr(response, "image_encoding", -1))
    if image_encoding not in {6, 7, 8, 9, 10}:
        return None
    data = bytes(getattr(response, "data", b""))
    return data or None


def _is_unauthenticated_error(err: Exception) -> bool:
    current: BaseException | None = err
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))

        if current.__class__.__name__ == "VectorAuthenticationError":
            return True

        status_code = getattr(current, "status_code", None)
        if status_code is not None and str(status_code).endswith("UNAUTHENTICATED"):
            return True

        details = str(current).upper()
        if "UNAUTHENTICATED" in details or "STATUS: 401" in details:
            return True

        current = current.__cause__ or current.__context__

    return False


def _resolve_provision_mode(
    *,
    serial: str | None,
    email: str | None,
    password: str | None,
) -> str:
    has_email = bool(email)
    has_password = bool(password)

    if has_email or has_password:
        if not (has_email and has_password):
            raise ValueError("Official mode requires both email and password")
        if not serial:
            raise ValueError("Serial is required for official mode")
        return "official"

    return "wirepod"
