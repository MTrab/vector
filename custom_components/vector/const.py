"""Constants for the Vector integration."""

from __future__ import annotations

from homeassistant.const import ATTR_ENTITY_ID, CONF_PASSWORD, Platform

DOMAIN = "vector"
PLATFORMS: list[Platform] = [
    Platform.SENSOR,
    Platform.SELECT,
    Platform.TEXT,
    Platform.BUTTON,
    Platform.CAMERA,
]

CONF_HOST = "host"
CONF_ROBOT_NAME = "robot_name"
CONF_SERIAL = "serial"
CONF_EMAIL = "email"
CONNECTION_OPTION_KEYS = (CONF_HOST, CONF_SERIAL, CONF_EMAIL, CONF_PASSWORD)
CONF_EXPERT_MOTOR_CONTROL = "expert_motor_control"
CONF_PHOTO_MANAGEMENT = "photo_management"
CONF_FACE_MANAGEMENT = "face_management"
CONF_AUDIO_PLAYBACK = "audio_playback"

VECTOR_NAME_PREFIX = "Vector-"

DEFAULT_SCAN_INTERVAL_SECONDS = 30

# Robot status flags from Vector protobuf (messages.proto -> RobotStatus)
ROBOT_STATUS_IS_ANIMATING = 0x40

# Status flags to ignore when deriving high-level activity.
EXCLUDED_ACTIVITY_STATUS_FLAGS: set[int] = {
    ROBOT_STATUS_IS_ANIMATING,
}

MASTER_VOLUME_OPTIONS: tuple[str, ...] = (
    "mute",
    "low",
    "medium_low",
    "medium",
    "medium_high",
    "high",
)

# RobotSettingsConfig fields and options exposed by the select platform.
ROBOT_PREFERENCE_OPTIONS: dict[str, tuple[str, dict[str, str | bool | int]]] = {
    "locale": (
        "locale",
        {
            "en_us": "en-US",
            "en_gb": "en-GB",
            "en_au": "en-AU",
            "de_de": "de-DE",
            "fr_fr": "fr-FR",
            "ja_jp": "ja-JP",
        },
    ),
    "time_format": ("clock_24_hour", {"12_hour": False, "24_hour": True}),
    "temperature_unit": ("temp_is_fahrenheit", {"celsius": False, "fahrenheit": True}),
    "button_action": ("button_wakeword", {"hey_vector": 0, "alexa": 1}),
}


ROBOT_PREFERENCE_TEXT_FIELDS: tuple[str, ...] = ("default_location", "time_zone")


QUICK_ACTION_INTENTS: dict[str, str] = {
    "sleep": "intent_system_sleep",
    "go_home": "intent_system_charger",
    "explore_start": "explore_start",
    "dance": "intent_imperative_dance",
    "fetch_cube": "intent_imperative_fetchcube",
}

EYE_COLOR_PRESET_OPTIONS: tuple[str, ...] = (
    "teal",
    "orange",
    "yellow",
    "lime_green",
    "azure_blue",
    "purple",
    "other_green",
)
EYE_COLOR_CUSTOM_OPTION = "custom"

SERVICE_SAY_TEXT = "say_text"
SERVICE_SET_EYE_COLOR = "set_eye_color"
SERVICE_DELETE_PHOTO = "delete_photo"
SERVICE_LIST_FACES = "list_faces"
SERVICE_ADD_FACE = "add_face"
SERVICE_RENAME_FACE = "rename_face"
SERVICE_DELETE_FACE = "delete_face"
SERVICE_PLAY_AUDIO = "play_audio"
ATTR_MEDIA = "media"
ATTR_AUDIO_VOLUME = "volume"
AUDIO_PLAYBACK_TIMEOUT_SECONDS = 65.0
ATTR_FACE_ID = "face_id"
ATTR_FACE_NAME = "name"
ATTR_NEW_FACE_NAME = "new_name"
ATTR_FACE_CONSENT = "consent"
FACE_ENROLLMENT_TIMEOUT_SECONDS = 60.0
ATTR_PHOTO_ID = "photo_id"
ATTR_ENTRY_ID = "entry_id"
ATTR_TEXT = "text"
ATTR_USE_VECTOR_VOICE = "use_vector_voice"
ATTR_DURATION_SCALAR = "duration_scalar"
ATTR_PITCH_SCALAR = "pitch_scalar"
ATTR_RGB_COLOR = "rgb_color"

SAY_TEXT_FIELD_ENTITY_ID = ATTR_ENTITY_ID

SERVICE_DRIVE_WHEELS = "drive_wheels"
SERVICE_MOVE_HEAD = "move_head"
SERVICE_MOVE_LIFT = "move_lift"
SERVICE_STOP_ALL_MOTORS = "stop_all_motors"

ATTR_LEFT_WHEEL_MMPS = "left_wheel_mmps"
ATTR_RIGHT_WHEEL_MMPS = "right_wheel_mmps"
ATTR_SPEED_RAD_PER_SEC = "speed_rad_per_sec"
ATTR_DURATION = "duration"

MAX_MOTOR_WHEEL_SPEED_MMPS = 50.0
MAX_MOTOR_JOINT_SPEED_RAD_PER_SEC = 1.0
MIN_MOTOR_DURATION_SECONDS = 0.05
MAX_MOTOR_DURATION_SECONDS = 1.0
MOTOR_RPC_TIMEOUT_SECONDS = 1.0
