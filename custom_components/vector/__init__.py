"""The Vector integration."""

from __future__ import annotations

import asyncio
import colorsys
import logging
import math
from collections.abc import Callable
from typing import Any, TypedDict

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_DEVICE_ID
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import (
    ConfigEntryNotReady,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr

from .const import (
    ATTR_AUDIO_VOLUME,
    ATTR_DURATION,
    ATTR_DURATION_SCALAR,
    ATTR_FACE_CONSENT,
    ATTR_FACE_ID,
    ATTR_FACE_NAME,
    ATTR_LEFT_WHEEL_MMPS,
    ATTR_MEDIA,
    ATTR_NEW_FACE_NAME,
    ATTR_PHOTO_ID,
    ATTR_PITCH_SCALAR,
    ATTR_RGB_COLOR,
    ATTR_RIGHT_WHEEL_MMPS,
    ATTR_SPEED_RAD_PER_SEC,
    ATTR_TEXT,
    ATTR_USE_VECTOR_VOICE,
    CONNECTION_OPTION_KEYS,
    DOMAIN,
    MAX_MOTOR_DURATION_SECONDS,
    MAX_MOTOR_JOINT_SPEED_RAD_PER_SEC,
    MAX_MOTOR_WHEEL_SPEED_MMPS,
    MIN_MOTOR_DURATION_SECONDS,
    PLATFORMS,
    SERVICE_ADD_FACE,
    SERVICE_DELETE_FACE,
    SERVICE_DELETE_PHOTO,
    SERVICE_DRIVE_WHEELS,
    SERVICE_LIST_FACES,
    SERVICE_MOVE_HEAD,
    SERVICE_MOVE_LIFT,
    SERVICE_PLAY_AUDIO,
    SERVICE_RENAME_FACE,
    SERVICE_SAY_TEXT,
    SERVICE_SET_EYE_COLOR,
    SERVICE_STOP_ALL_MOTORS,
)
from .coordinator import VectorCoordinator

_LOGGER = logging.getLogger(__name__)
_SETUP_VALIDATION_TIMEOUT_SECONDS = 20.0


class VectorRuntimeData(TypedDict):
    """Runtime data stored on config entries."""

    coordinator: VectorCoordinator
    start_task: asyncio.Task[None] | None
    photo_management_at_setup: bool
    connection_data_at_setup: dict[str, Any]


class VectorDomainData(TypedDict):
    """Runtime data stored on hass.data for this integration domain."""

    coordinators: dict[str, VectorCoordinator]


_SAY_TEXT_SERVICE_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_TEXT): cv.string,
        vol.Optional(ATTR_DEVICE_ID): vol.Any(None, cv.string, [cv.string]),
        vol.Optional(ATTR_USE_VECTOR_VOICE, default=True): cv.boolean,
        vol.Optional(ATTR_DURATION_SCALAR, default=1.0): vol.Coerce(float),
        vol.Optional(ATTR_PITCH_SCALAR, default=0.0): vol.Coerce(float),
    }
)

_SET_EYE_COLOR_SERVICE_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_RGB_COLOR): vol.ExactSequence(
            (
                vol.All(vol.Coerce(int), vol.Range(min=0, max=255)),
                vol.All(vol.Coerce(int), vol.Range(min=0, max=255)),
                vol.All(vol.Coerce(int), vol.Range(min=0, max=255)),
            )
        ),
        vol.Optional(ATTR_DEVICE_ID): vol.Any(None, cv.string, [cv.string]),
    }
)


def _validate_photo_id(value: Any) -> int:
    if type(value) is not int or not 0 <= value <= 4294967295:
        raise vol.Invalid("Photo ID must be an integer between 0 and 4294967295")
    return value


_DELETE_PHOTO_SERVICE_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): cv.string,
        vol.Required(ATTR_PHOTO_ID): _validate_photo_id,
    }
)


def _validate_face_id(value: Any) -> int:
    if type(value) is not int or not 1 <= value <= 2147483647:
        raise vol.Invalid("Face ID must be an integer between 1 and 2147483647")
    return value


def _validate_face_name(value: Any) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or value != value.strip()
        or not value.isprintable()
    ):
        raise vol.Invalid(
            "Face name must be nonempty printable text without outer whitespace"
        )
    return value


_FACE_SCHEMAS = {
    SERVICE_LIST_FACES: vol.Schema({vol.Required(ATTR_DEVICE_ID): cv.string}),
    SERVICE_ADD_FACE: vol.Schema(
        {
            vol.Required(ATTR_DEVICE_ID): cv.string,
            vol.Required(ATTR_FACE_NAME): _validate_face_name,
            vol.Required(ATTR_FACE_CONSENT): vol.All(bool, vol.In([True])),
        }
    ),
    SERVICE_RENAME_FACE: vol.Schema(
        {
            vol.Required(ATTR_DEVICE_ID): cv.string,
            vol.Required(ATTR_FACE_ID): _validate_face_id,
            vol.Required(ATTR_NEW_FACE_NAME): _validate_face_name,
        }
    ),
    SERVICE_DELETE_FACE: vol.Schema(
        {
            vol.Required(ATTR_DEVICE_ID): cv.string,
            vol.Required(ATTR_FACE_ID): _validate_face_id,
        }
    ),
}


def _validate_audio_volume(value: Any) -> int:
    if type(value) is not int or not 0 <= value <= 100:
        raise vol.Invalid("Volume must be an integer between 0 and 100")
    return value


_PLAY_AUDIO_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): cv.string,
        vol.Required(ATTR_MEDIA): {
            vol.Required("media_content_id"): cv.string,
            vol.Required("media_content_type"): cv.string,
            vol.Optional("metadata"): dict,
        },
        vol.Optional(ATTR_AUDIO_VOLUME, default=50): _validate_audio_volume,
    }
)


def _motor_range(minimum: float, maximum: float) -> Callable[[Any], float]:
    def validate(value: Any) -> float:
        if isinstance(value, bool):
            raise vol.Invalid("Motor value must be a number")
        try:
            value = float(value)
        except (TypeError, ValueError, OverflowError) as err:
            raise vol.Invalid("Motor value must be a number") from err
        if not math.isfinite(value) or not minimum <= value <= maximum:
            raise vol.Invalid(f"Motor value must be between {minimum} and {maximum}")
        return value

    return validate


_MOTOR_DURATION = _motor_range(MIN_MOTOR_DURATION_SECONDS, MAX_MOTOR_DURATION_SECONDS)
_WHEEL_SPEED = _motor_range(-MAX_MOTOR_WHEEL_SPEED_MMPS, MAX_MOTOR_WHEEL_SPEED_MMPS)
_JOINT_SPEED = _motor_range(
    -MAX_MOTOR_JOINT_SPEED_RAD_PER_SEC, MAX_MOTOR_JOINT_SPEED_RAD_PER_SEC
)
_MOTOR_SCHEMAS = {
    SERVICE_DRIVE_WHEELS: vol.Schema(
        {
            vol.Required(ATTR_DEVICE_ID): cv.string,
            vol.Required(ATTR_LEFT_WHEEL_MMPS): _WHEEL_SPEED,
            vol.Required(ATTR_RIGHT_WHEEL_MMPS): _WHEEL_SPEED,
            vol.Required(ATTR_DURATION): _MOTOR_DURATION,
        }
    ),
    SERVICE_MOVE_HEAD: vol.Schema(
        {
            vol.Required(ATTR_DEVICE_ID): cv.string,
            vol.Required(ATTR_SPEED_RAD_PER_SEC): _JOINT_SPEED,
            vol.Required(ATTR_DURATION): _MOTOR_DURATION,
        }
    ),
    SERVICE_MOVE_LIFT: vol.Schema(
        {
            vol.Required(ATTR_DEVICE_ID): cv.string,
            vol.Required(ATTR_SPEED_RAD_PER_SEC): _JOINT_SPEED,
            vol.Required(ATTR_DURATION): _MOTOR_DURATION,
        }
    ),
    SERVICE_STOP_ALL_MOTORS: vol.Schema({vol.Required(ATTR_DEVICE_ID): cv.string}),
}


type ServiceData = dict[str, Any]


def _get_or_create_domain_data(hass: HomeAssistant) -> VectorDomainData:
    """Return mutable domain-scoped runtime data."""
    if DOMAIN not in hass.data:
        hass.data[DOMAIN] = {"coordinators": {}}
    return hass.data[DOMAIN]


def _resolve_target_coordinator(
    *,
    hass: HomeAssistant,
    coordinators: dict[str, VectorCoordinator],
    device_id: str | None,
) -> VectorCoordinator:
    if device_id is not None:
        device_registry = dr.async_get(hass)
        device = device_registry.async_get(device_id)
        if device is None:
            raise ServiceValidationError(f"Unknown device_id: {device_id}")

        matching_entry_ids = [
            config_entry_id
            for config_entry_id in device.config_entries
            if config_entry_id in coordinators
        ]
        if not matching_entry_ids:
            raise ServiceValidationError(
                f"Device {device_id} is not associated with a configured Vector entry."
            )
        if len(matching_entry_ids) > 1:
            raise ServiceValidationError(
                f"Device {device_id} maps to multiple Vector entries."
            )

        coordinator = coordinators[matching_entry_ids[0]]
        return coordinator

    if len(coordinators) == 1:
        return next(iter(coordinators.values()))

    raise ServiceValidationError(
        "Multiple Vector entries configured. Provide device_id."
    )


def _extract_device_id(call_data: ServiceData) -> str | None:
    raw = call_data.get(ATTR_DEVICE_ID)
    if raw is None:
        return None
    if isinstance(raw, str):
        return raw
    if isinstance(raw, list):
        if not raw:
            return None
        if len(raw) > 1:
            raise ServiceValidationError(
                "Select exactly one Vector device for this action."
            )
        return raw[0]
    raise ServiceValidationError("device_id must be a string or list of one string")


def _extract_rgb_color(call_data: ServiceData) -> tuple[int, int, int]:
    raw = call_data.get(ATTR_RGB_COLOR)
    if isinstance(raw, dict):
        red = raw.get("r", raw.get("red"))
        green = raw.get("g", raw.get("green"))
        blue = raw.get("b", raw.get("blue"))
        channels = [red, green, blue]
    elif isinstance(raw, (list, tuple)) and len(raw) == 3:
        channels = list(raw)
    else:
        raise ServiceValidationError(
            "rgb_color must be [red, green, blue] or a mapping with r/g/b values"
        )

    normalized: list[int] = []
    for channel in channels:
        if not isinstance(channel, int) or not (0 <= channel <= 255):
            raise ServiceValidationError(
                "rgb_color values must be integers between 0 and 255"
            )
        normalized.append(channel)
    return normalized[0], normalized[1], normalized[2]


def _rgb_to_hs_normalized(red: int, green: int, blue: int) -> tuple[float, float]:
    hue, saturation, _value = colorsys.rgb_to_hsv(
        red / 255.0,
        green / 255.0,
        blue / 255.0,
    )
    return float(hue), float(saturation)


async def _async_handle_say_text_service(
    hass: HomeAssistant,
    call_data: ServiceData,
) -> None:
    domain_data = _get_or_create_domain_data(hass)
    coordinator = _resolve_target_coordinator(
        hass=hass,
        coordinators=domain_data["coordinators"],
        device_id=_extract_device_id(call_data),
    )

    text = call_data[ATTR_TEXT]
    if not isinstance(text, str):
        raise ServiceValidationError("text must be a string")

    try:
        await coordinator.async_say_text(
            text=text,
            use_vector_voice=bool(call_data.get(ATTR_USE_VECTOR_VOICE, True)),
            duration_scalar=float(call_data.get(ATTR_DURATION_SCALAR, 1.0)),
            pitch_scalar=float(call_data.get(ATTR_PITCH_SCALAR, 0.0)),
        )
    except ValueError as err:
        raise ServiceValidationError(str(err)) from err
    except Exception as err:
        raise ServiceValidationError(f"Vector failed to say text: {err}") from err


async def _async_handle_set_eye_color_service(
    hass: HomeAssistant,
    call_data: ServiceData,
) -> None:
    domain_data = _get_or_create_domain_data(hass)
    coordinator = _resolve_target_coordinator(
        hass=hass,
        coordinators=domain_data["coordinators"],
        device_id=_extract_device_id(call_data),
    )

    red, green, blue = _extract_rgb_color(call_data)
    hue, saturation = _rgb_to_hs_normalized(red, green, blue)

    try:
        await coordinator.async_set_custom_eye_color(
            hue=hue,
            saturation=saturation,
        )
    except ValueError as err:
        raise ServiceValidationError(str(err)) from err
    except Exception as err:
        raise ServiceValidationError(f"Vector failed to set eye color: {err}") from err


async def _async_handle_delete_photo_service(
    hass: HomeAssistant, call_data: ServiceData
) -> None:
    device_id = _extract_device_id(call_data)
    if not device_id:
        raise ServiceValidationError(
            "Select exactly one Vector device to delete a photo"
        )
    coordinator = _resolve_target_coordinator(
        hass=hass,
        coordinators=_get_or_create_domain_data(hass)["coordinators"],
        device_id=device_id,
    )
    try:
        await coordinator.async_delete_photo(call_data[ATTR_PHOTO_ID])
    except ValueError as err:
        raise ServiceValidationError(str(err)) from err
    except HomeAssistantError:
        raise
    except Exception as err:
        raise HomeAssistantError(f"Vector photo deletion failed: {err}") from err


def _sync_photo_service(hass: HomeAssistant) -> None:
    coordinators = _get_or_create_domain_data(hass)["coordinators"]
    enabled = any(
        coordinator.photo_management_enabled for coordinator in coordinators.values()
    )
    registered = hass.services.has_service(DOMAIN, SERVICE_DELETE_PHOTO)
    if enabled and not registered:

        async def handler(call: ServiceCall) -> None:
            await _async_handle_delete_photo_service(hass, call.data)

        hass.services.async_register(
            DOMAIN, SERVICE_DELETE_PHOTO, handler, schema=_DELETE_PHOTO_SERVICE_SCHEMA
        )
    elif not enabled and registered:
        hass.services.async_remove(DOMAIN, SERVICE_DELETE_PHOTO)


async def _async_photo_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    if entry.runtime_data is None:
        return
    coordinator = entry.runtime_data["coordinator"]
    if (
        coordinator.photo_management_enabled
        != entry.runtime_data["photo_management_at_setup"]
    ):
        if not coordinator.photo_management_enabled:
            _sync_photo_service(hass)
        await hass.config_entries.async_reload(entry.entry_id)


async def _async_handle_face_service(
    hass: HomeAssistant, service: str, call_data: ServiceData
) -> ServiceResponse | None:
    device_id = _extract_device_id(call_data)
    if not device_id:
        raise ServiceValidationError(
            "Select exactly one Vector device for face management"
        )
    coordinator = _resolve_target_coordinator(
        hass=hass,
        coordinators=_get_or_create_domain_data(hass)["coordinators"],
        device_id=device_id,
    )
    if service == SERVICE_LIST_FACES:
        return await coordinator.async_run_face_command(service)
    if service == SERVICE_ADD_FACE:
        return await coordinator.async_run_face_command(
            service, name=call_data[ATTR_FACE_NAME]
        )
    if service == SERVICE_RENAME_FACE:
        return await coordinator.async_run_face_command(
            service, face_id=call_data[ATTR_FACE_ID], name=call_data[ATTR_NEW_FACE_NAME]
        )
    if service == SERVICE_DELETE_FACE:
        return await coordinator.async_run_face_command(
            service, face_id=call_data[ATTR_FACE_ID]
        )
    raise ServiceValidationError("Unsupported face management action")


def _sync_face_services(hass: HomeAssistant) -> None:
    coordinators = _get_or_create_domain_data(hass)["coordinators"]
    enabled = any(
        coordinator.face_management_enabled for coordinator in coordinators.values()
    )

    def handler_for(service: str):
        async def handler(call: ServiceCall) -> ServiceResponse | None:
            return await _async_handle_face_service(hass, service, call.data)

        return handler

    for service, schema in _FACE_SCHEMAS.items():
        registered = hass.services.has_service(DOMAIN, service)
        if enabled and not registered:
            hass.services.async_register(
                DOMAIN,
                service,
                handler_for(service),
                schema=schema,
                supports_response=(
                    SupportsResponse.ONLY
                    if service == SERVICE_LIST_FACES
                    else SupportsResponse.NONE
                ),
            )
        elif not enabled and registered:
            hass.services.async_remove(DOMAIN, service)


async def _async_face_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    if entry.runtime_data is None:
        return
    coordinator = entry.runtime_data["coordinator"]
    _sync_face_services(hass)
    if not coordinator.face_management_enabled:
        await coordinator.async_cancel_face_command()


async def _async_handle_play_audio(
    hass: HomeAssistant, call_data: ServiceData
) -> None:
    device_id = _extract_device_id(call_data)
    if not device_id:
        raise ServiceValidationError(
            "Select exactly one Vector device for audio playback"
        )
    coordinator = _resolve_target_coordinator(
        hass=hass,
        coordinators=_get_or_create_domain_data(hass)["coordinators"],
        device_id=device_id,
    )
    await coordinator.async_play_audio(
        call_data[ATTR_MEDIA]["media_content_id"], call_data[ATTR_AUDIO_VOLUME]
    )


def _sync_audio_service(hass: HomeAssistant) -> None:
    coordinators = _get_or_create_domain_data(hass)["coordinators"]
    enabled = any(
        coordinator.audio_playback_enabled for coordinator in coordinators.values()
    )
    registered = hass.services.has_service(DOMAIN, SERVICE_PLAY_AUDIO)
    if enabled and not registered:

        async def handler(call: ServiceCall) -> None:
            await _async_handle_play_audio(hass, call.data)

        hass.services.async_register(
            DOMAIN, SERVICE_PLAY_AUDIO, handler, schema=_PLAY_AUDIO_SCHEMA
        )
    elif not enabled and registered:
        hass.services.async_remove(DOMAIN, SERVICE_PLAY_AUDIO)


async def _async_audio_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    if entry.runtime_data is None:
        return
    coordinator = entry.runtime_data["coordinator"]
    _sync_audio_service(hass)
    if not coordinator.audio_playback_enabled:
        await coordinator.async_cancel_audio()


async def _async_handle_motor_service(
    hass: HomeAssistant, service: str, call_data: ServiceData
) -> None:
    if service not in _MOTOR_SCHEMAS:
        raise ServiceValidationError("Unsupported motor service")
    device_id = _extract_device_id(call_data)
    if not device_id:
        raise ServiceValidationError("Select exactly one Vector device for motor control.")
    coordinator = _resolve_target_coordinator(
        hass=hass,
        coordinators=_get_or_create_domain_data(hass)["coordinators"],
        device_id=device_id,
    )
    if not coordinator.expert_motor_control_enabled:
        raise ServiceValidationError("Expert motor control is disabled for this Vector")
    try:
        if service == SERVICE_STOP_ALL_MOTORS:
            await coordinator.async_stop_motors()
            return
        fields = (
            (ATTR_LEFT_WHEEL_MMPS, ATTR_RIGHT_WHEEL_MMPS)
            if service == SERVICE_DRIVE_WHEELS
            else (ATTR_SPEED_RAD_PER_SEC,)
        )
        await coordinator.async_run_motor_command(
            service,
            call_data[ATTR_DURATION],
            {field: call_data[field] for field in fields},
        )
    except HomeAssistantError:
        raise
    except Exception as err:
        raise HomeAssistantError(f"Vector motor command failed: {err}") from err


def _sync_motor_services(hass: HomeAssistant) -> None:
    coordinators = _get_or_create_domain_data(hass)["coordinators"]
    enabled = any(coordinator.expert_motor_control_enabled for coordinator in coordinators.values())

    def handler_for(service: str):
        async def handler(call: ServiceCall) -> None:
            await _async_handle_motor_service(hass, service, call.data)

        return handler

    for service, schema in _MOTOR_SCHEMAS.items():
        registered = hass.services.has_service(DOMAIN, service)
        if enabled and not registered:
            hass.services.async_register(DOMAIN, service, handler_for(service), schema=schema)
        elif not enabled and registered:
            hass.services.async_remove(DOMAIN, service)


async def _async_motor_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    if entry.runtime_data is None:
        return
    coordinator = entry.runtime_data["coordinator"]
    if not coordinator.expert_motor_control_enabled:
        await coordinator.async_cancel_motor_command()
    _sync_motor_services(hass)


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Move legacy connection options into config entry data."""
    if entry.version != 1:
        return False

    if entry.minor_version < 2:
        data = dict(entry.data)
        options = dict(entry.options)
        for key in CONNECTION_OPTION_KEYS:
            if key in options:
                data[key] = options.pop(key)
        hass.config_entries.async_update_entry(
            entry, data=data, options=options, minor_version=2
        )

    return True


async def _async_config_entry_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload connection or photo changes, otherwise apply feature settings."""
    runtime = entry.runtime_data
    if runtime is None:
        return
    coordinator = runtime["coordinator"]
    if dict(entry.data) != runtime["connection_data_at_setup"]:
        if not coordinator.photo_management_enabled:
            _sync_photo_service(hass)
        await hass.config_entries.async_reload(entry.entry_id)
        return
    if coordinator.photo_management_enabled != runtime["photo_management_at_setup"]:
        await _async_photo_options_updated(hass, entry)
        return

    await _async_motor_options_updated(hass, entry)
    await _async_face_options_updated(hass, entry)
    await _async_audio_options_updated(hass, entry)


def _register_entry_services(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: VectorCoordinator
) -> None:
    """Register actions for an entry after its platforms are loaded."""
    domain_data = _get_or_create_domain_data(hass)
    domain_data["coordinators"][entry.entry_id] = coordinator
    _sync_motor_services(hass)
    _sync_photo_service(hass)
    _sync_face_services(hass)
    _sync_audio_service(hass)

    if not hass.services.has_service(DOMAIN, SERVICE_SAY_TEXT):
        async def _async_say_text_service(call: ServiceCall) -> None:
            await _async_handle_say_text_service(hass, call.data)

        hass.services.async_register(
            DOMAIN,
            SERVICE_SAY_TEXT,
            _async_say_text_service,
            schema=_SAY_TEXT_SERVICE_SCHEMA,
        )
    if not hass.services.has_service(DOMAIN, SERVICE_SET_EYE_COLOR):
        async def _async_set_eye_color_service(call: ServiceCall) -> None:
            await _async_handle_set_eye_color_service(hass, call.data)

        hass.services.async_register(
            DOMAIN,
            SERVICE_SET_EYE_COLOR,
            _async_set_eye_color_service,
            schema=_SET_EYE_COLOR_SERVICE_SCHEMA,
        )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Vector from a config entry."""
    coordinator = VectorCoordinator(hass, entry)

    try:
        await asyncio.wait_for(
            coordinator.async_validate_connection(),
            timeout=_SETUP_VALIDATION_TIMEOUT_SECONDS,
        )
    except asyncio.CancelledError:
        try:
            await coordinator.async_shutdown()
        except Exception:
            _LOGGER.exception("Failed to shut down Vector after cancelled setup")
        raise
    except TimeoutError as err:
        await coordinator.async_shutdown()
        raise ConfigEntryNotReady(
            f"Timed out validating Vector connection after {_SETUP_VALIDATION_TIMEOUT_SECONDS:.0f}s"
        ) from err
    except Exception as err:
        await coordinator.async_shutdown()
        raise ConfigEntryNotReady(
            f"Failed to validate Vector connection: {err}"
        ) from err

    entry.runtime_data = {
        "coordinator": coordinator,
        "start_task": None,
        "photo_management_at_setup": coordinator.photo_management_enabled,
        "connection_data_at_setup": dict(entry.data),
    }
    try:
        # Platforms use entry.runtime_data; do not expose actions before they load.
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

        _register_entry_services(hass, entry, coordinator)
        start_task = hass.async_create_background_task(
            coordinator.async_start_runtime(),
            name=f"vector_start_{entry.entry_id}",
        )
        entry.runtime_data["start_task"] = start_task
        entry.async_on_unload(entry.add_update_listener(_async_config_entry_updated))
    except (Exception, asyncio.CancelledError):
        # Forwarding may have loaded some platforms before another one failed.
        try:
            if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
                _LOGGER.warning(
                    "Some Vector platforms could not be unloaded after setup failed"
                )
        except Exception:
            _LOGGER.exception("Failed to unload Vector platforms after setup failed")
        finally:
            try:
                await _async_cleanup_entry(hass, entry)
            except Exception:
                _LOGGER.exception("Failed to clean up Vector after setup failed")
        raise
    return True


def _remove_entry_services(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove only this entry and retain shared services for other entries."""
    domain_data = hass.data.get(DOMAIN)
    if domain_data is None:
        return
    coordinators = domain_data["coordinators"]
    if coordinators.pop(entry.entry_id, None) is None:
        return
    _sync_motor_services(hass)
    _sync_photo_service(hass)
    _sync_face_services(hass)
    _sync_audio_service(hass)
    if not coordinators:
        hass.services.async_remove(DOMAIN, SERVICE_SAY_TEXT)
        hass.services.async_remove(DOMAIN, SERVICE_SET_EYE_COLOR)
        hass.data.pop(DOMAIN, None)


async def _async_cleanup_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Stop startup before disconnecting and remove integration runtime state."""
    _remove_entry_services(hass, entry)
    runtime_data: VectorRuntimeData | None = entry.runtime_data
    if runtime_data is None:
        return
    try:
        start_task = runtime_data["start_task"]
        if start_task is not None:
            start_task.cancel()
            await asyncio.gather(start_task, return_exceptions=True)
    finally:
        try:
            await runtime_data["coordinator"].async_shutdown()
        finally:
            entry.runtime_data = None


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        await _async_cleanup_entry(hass, entry)
    return unload_ok
