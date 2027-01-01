<a href="https://www.buymeacoffee.com/mtrab"><img src="https://cdn.buymeacoffee.com/buttons/v2/default-yellow.png" alt="Buy me a coffee" width="170"></a>

# Digital Dream Labs Vector (Anki Vector) for Home Assistant

This custom integration connects your Vector robot to Home Assistant over your local network.

## What You Get

After setup, Home Assistant can expose data from Vector, including:

- Current activity (sleeping, moving, charging, etc.)
- Battery percentage and battery details
- Lifetime stats (days alive, trigger-word reactions, seconds petted, distance moved)
- Orientation and lift diagnostics
- Stimulation data (disabled by default)
- Master volume control (disabled by default)
- Eye color preset control (disabled by default)
- Locale, time format, temperature unit and button action (disabled by default; Alexa and available locales depend on robot firmware)
- Default location (e.g. `San Francisco, California`) and time zone (e.g. `Europe/London`) as text entities (disabled by default)
- Quick actions as buttons (sleep, go home, explore, listen for a beat, fetch cube)
- Vision camera entity (disabled by default)
- Nav map camera entity (disabled by default)
- Stored photo count and deletion (opt-in)
- Home Assistant actions/services:
  - `vector.say_text`
  - `vector.set_eye_color`

## Before You Start

- Home Assistant version: `2026.3.0` or newer
- Vector robot reachable on your local network
- Robot details:
  - Robot name (`Vector-XXXX` format)
  - Host (IP address or hostname)
  - Serial number (optional but recommended)

You can use either of these modes:

- EscapePod/Wire-pod mode:
  - Fill robot name, host, and serial
- DDL cloud mode:
  - Fill robot name, host, serial, email, and password
  - Email/password are only used for cloud auth data retrieval
  - Home Assistant still talks to the robot locally via host

## Installation

### Marketplace (Home Assistant 2026.11 or newer)

[![Open Vector in the Home Assistant Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=MTrab&repository=vector&category=integration)

1. Open Vector using the button above, or go to **Settings > Marketplace > Add from link** and enter `https://github.com/MTrab/vector`.
2. If prompted, sign in to GitHub and confirm adding the repository.
3. Select **Install** and follow the setup prompt.

### Manual file copy

1. Copy `custom_components/vector` into your Home Assistant `custom_components` directory.
2. Restart Home Assistant.

## Setup in Home Assistant

1. Go to `Settings -> Devices & Services`.
2. Click `Add Integration` and search for `Vector`.
3. Enter your robot details.
4. Discovery is supported via DHCP and Zeroconf/mDNS when available.
5. Finish setup.

To change the robot host, serial number or DDL cloud credentials, select **Reconfigure** on the integration entry. Use **Configure** for optional features.

## Enabling Optional Entities

Some entities are disabled by default to keep dashboards clean.

To enable them:

1. Open your Vector device in Home Assistant.
2. Open the entity list.
3. Enable entities like `Vision`, `Nav map`, `Volume`, `Stimulation`, and diagnostic sensors as needed.

## Actions for Automations

Use Home Assistant `Actions` (or services) under the `vector` domain:

- `vector.say_text`
  - Required: `text`
  - Optional: `device_id`, `use_vector_voice`, `duration_scalar`, `pitch_scalar`
- `vector.set_eye_color`
  - Required: `rgb_color` (RGB)
  - Optional: `device_id`

If you have multiple Vector devices, pass `device_id` to target a specific robot.

## Photo management

Enable **Photo management** in the integration options for each robot you want
to manage. The photo count sensor lists stored photo IDs in its `photo_ids`
attribute and updates during the normal telemetry poll (every five minutes).
No photo or thumbnail contents are downloaded.

To permanently delete a photo, call `vector.delete_photo` with the selected
Vector `device_id` and an integer `photo_id` from that sensor. Confirm you have
the correct robot and ID: deletion cannot be undone. The integration does not
retry the deletion and refreshes the count after a successful response.
Disabling the option stops photo polling and disables the action for that device.

## Face management

Enable **Face management** separately for each robot in the integration options.
These actions are disabled by default and never poll the list or create a face sensor.

- `vector.list_faces`: requires `device_id`; returns `faces` as a list of
  `face_id` and `name` values. In an automation, use a response variable.
- `vector.add_face`: requires `device_id`, `name` and `consent: true`.
  Requires firmware supporting EnrollFace (v1.7 or later). Stay with the robot
  on a clear floor; the intended person must consent and be the only face in
  view. Enrollment is not instantaneous and may take up to 60 seconds,
  plus a best-effort cancellation attempt on failure. Check the robot if an
  enrollment request is interrupted.
- `vector.rename_face`: requires `device_id`, `face_id` and `new_name`.
- `vector.delete_face`: requires `device_id` and `face_id`.
  Deletion is permanent; check the ID and robot before calling.

Names and IDs can be personal data. Do not copy list responses to logs or
notifications unless appropriate. No biometric images or templates are
downloaded by these actions. Existing face-seen events are unchanged.

## Audio playback

Enable **Audio playback** in each robot's integration options (disabled by
default). Use the `vector.play_audio` action and select exactly one robot
and a WAV file from local Home Assistant media. Only configured local media
directories are supported; remote URLs, symlinks and other media sources
are not read. Use only audio you have permission to play.

- Uncompressed mono signed 16-bit PCM WAV, sample rate 8000–16025 Hz.
- At most 60 seconds and 2,000,000 bytes per file.
- Volume is an integer from 0 to 100 (default 50).
- The action waits for the robot to report playback completion; concurrent
  behavior commands are rejected. Disabling playback or unloading the entry
  cancels active playback; check the robot if a connection is interrupted.

Example action:

```yaml
action: vector.play_audio
data:
  device_id: YOUR_VECTOR_DEVICE_ID
  media:
    media_content_id: media-source://media_source/local/clip.wav
    media_content_type: audio/wav
  volume: 35
```

## Face Recognition and Cube Events

Use `vector_face_seen` as an event trigger in a Home Assistant automation. Vector
reports named faces through its event stream, and the integration fires the event
at most once every 60 seconds per name per robot.

The event data includes `name` (the enrolled name), `face_id` (the ID reported by
Vector), and `entry_id` (the Home Assistant config entry ID). You can filter the
trigger by name:

```yaml
triggers:
  - trigger: event
    event_type: vector_face_seen
    event_data:
      name: Alex
```

The integration also fires `vector_cube_seen` when Vector reports seeing a Light
Cube. The event includes `object_id` (the ID reported by Vector) and `entry_id`.
It fires at most once every 60 seconds per object ID per robot.

## Troubleshooting

### Integration cannot connect

- Confirm the robot host is correct and reachable from Home Assistant.
- Confirm robot name format is `Vector-XXXX`.
- Confirm serial is set.

### DDL mode errors

- Email and password must both be set (or both left empty).
- Keep host/serial filled even when using DDL cloud mode.

### Camera shows fallback image

- This can happen while the stream is not ready.
- If Vector is sleeping, the integration intentionally returns a sleep image.

## Privacy and Security

- Communication with the robot is local-network first.
- Credentials are stored in Home Assistant config entry storage.
- This integration does not add telemetry endpoints.

## Known Status

This project is under active development. Behavior and exposed entities may improve or change between releases.

## Support

- Issues and feature requests: https://github.com/MTrab/vector/issues

## Expert motor control

Direct motor actions are disabled by default. Enable **Expert motor control**
in the integration's options for the specific robot. The actions require a
Vector device ID and an explicit duration:

| Action | Parameters | Limits |
| --- | --- | --- |
| `vector.drive_wheels` | `left_wheel_mmps`, `right_wheel_mmps`, `duration` | ±50 mm/s, 0.05–1 s |
| `vector.move_head` | `speed_rad_per_sec`, `duration` | ±1 rad/s, 0.05–1 s |
| `vector.move_lift` | `speed_rad_per_sec`, `duration` | ±1 rad/s, 0.05–1 s |
| `vector.stop_all_motors` | none beyond `device_id` | Cancels active movement and attempts a stop |

Use only while supervising Vector on a clear floor away from drops, stairs,
people, pets and obstacles. Keep fingers clear of moving parts. Do not rely on
cliff detection or remote control as a safety system. The integration requests
normal behavior control, limits each command, attempts to stop all motors, and
releases control. Motor RPCs are not retried automatically. If a stop is not acknowledged,
new motor commands are blocked until an explicit stop succeeds. A physical stop
cannot be guaranteed if the robot or network disconnects or Home Assistant
crashes; keep Vector within reach and be ready to intervene. Do not use
unattended or leave a movement automation running.

The optional [touch control card](docs/expert-control-card.md) sends short
pulses to these actions while held; it does not create any button entities.
