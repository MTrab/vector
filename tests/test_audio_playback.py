"""Tests for explicitly enabled local WAV playback."""

from __future__ import annotations

import asyncio
import io
import os
import wave
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import homeassistant  # noqa: F401
import pyddlvector
import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components import vector as vector_integration
from custom_components.vector import _async_audio_options_updated, _sync_audio_service
from custom_components.vector.const import (
    CONF_AUDIO_PLAYBACK,
    DOMAIN,
    SERVICE_PLAY_AUDIO,
)
from custom_components.vector.coordinator import VectorCoordinator
from custom_components.vector.local_audio import read_local_wav

_MEDIA_ID = "media-source://media_source/local/silence.wav"


def silent_wav() -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as file:
        file.setnchannels(1)
        file.setsampwidth(2)
        file.setframerate(16000)
        file.writeframes(b"\0" * 320)
    return buffer.getvalue()


async def _setup(tmp_path, monkeypatch, enabled=False):
    hass = HomeAssistant(str(tmp_path))
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    (media_dir / "silence.wav").write_bytes(silent_wav())
    hass.config.media_dirs = {"local": str(media_dir)}
    entry = SimpleNamespace(
        entry_id="robot-1", options={CONF_AUDIO_PLAYBACK: enabled}, data={}
    )
    with patch("homeassistant.helpers.frame.report_usage"):
        coordinator = VectorCoordinator(hass, entry)
    module = SimpleNamespace(
        play_audio=AsyncMock(),
        MAX_AUDIO_BYTES=2_000_000,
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
    _sync_audio_service(hass)
    return hass, entry, coordinator, module, client


def _call(hass, *, media_id=_MEDIA_ID, device_id="device-1", **fields):
    return hass.services.async_call(
        DOMAIN,
        SERVICE_PLAY_AUDIO,
        {
            "device_id": device_id,
            "media": {"media_content_id": media_id, "media_content_type": "audio/wav"},
            **fields,
        },
        blocking=True,
    )


def test_playback_disabled_by_default(tmp_path, monkeypatch):
    async def run():
        hass, _, coordinator, module, _ = await _setup(tmp_path, monkeypatch)
        assert not hass.services.has_service(DOMAIN, SERVICE_PLAY_AUDIO)
        with pytest.raises(ServiceValidationError, match="disabled"):
            await coordinator.async_play_audio(_MEDIA_ID, 50)
        module.play_audio.assert_not_awaited()

    asyncio.run(run())


def test_playback_reads_local_wav_and_passes_volume(tmp_path, monkeypatch):
    async def run():
        hass, _, _, module, client = await _setup(tmp_path, monkeypatch, True)
        await _call(hass)
        module.play_audio.assert_awaited_once_with(
            client, silent_wav(), volume=50, timeout=65.0
        )
        await _call(hass, volume=25)
        module.play_audio.assert_awaited_with(
            client, silent_wav(), volume=25, timeout=65.0
        )

    asyncio.run(run())


@pytest.mark.parametrize("volume", [False, -1, 101, 2.5, "25"])
def test_invalid_volume_is_rejected(tmp_path, monkeypatch, volume):
    async def run():
        hass, _, _, module, _ = await _setup(tmp_path, monkeypatch, True)
        with pytest.raises(vector_integration.vol.Invalid):
            await _call(hass, volume=volume)
        module.play_audio.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize(
    "media_id",
    [
        "https://example.invalid/silence.wav",
        "media-source://other/local/silence.wav",
        "media-source://media_source/wrong/silence.wav",
        "media-source://media_source/local/../silence.wav",
        "media-source://media_source/local//silence.wav",
        "media-source://media_source/local/./silence.wav",
        "media-source://media_source/local/folder\\silence.wav",
        "media-source://media_source/local/silence.mp3",
    ],
)
def test_nonlocal_and_invalid_media_rejected(tmp_path, monkeypatch, media_id):
    async def run():
        hass, _, _, module, _ = await _setup(tmp_path, monkeypatch, True)
        with pytest.raises(ServiceValidationError):
            await _call(hass, media_id=media_id)
        module.play_audio.assert_not_awaited()

    asyncio.run(run())


def test_local_source_rejects_symlink_traversal_and_fifo(tmp_path):
    base = tmp_path / "media"
    base.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "silence.wav").write_bytes(silent_wav())
    (base / "link.wav").symlink_to(outside / "silence.wav")
    (base / "directory").symlink_to(outside, target_is_directory=True)
    os.mkfifo(base / "fifo.wav")
    for item in ["link.wav", "directory/silence.wav", "fifo.wav", "missing.wav"]:
        with pytest.raises(ServiceValidationError):
            read_local_wav(
                {"local": str(base)}, f"media-source://media_source/local/{item}", 1000
            )


def test_local_source_rejects_large_file_and_reads_nested_wav(tmp_path):
    folder = tmp_path / "nested"
    folder.mkdir()
    (folder / "small.wav").write_bytes(silent_wav())
    file_id = "media-source://media_source/custom/nested/small.wav"
    dirs = {"custom": str(tmp_path)}
    assert read_local_wav(dirs, file_id, 1000) == silent_wav()
    with pytest.raises(ServiceValidationError, match="size limit"):
        read_local_wav(dirs, file_id, 100)


def test_unknown_device_and_protocol_errors(tmp_path, monkeypatch):
    async def run():
        hass, _, _, module, _ = await _setup(tmp_path, monkeypatch, True)
        with pytest.raises(ServiceValidationError, match="Unknown device"):
            await _call(hass, device_id="absent")
        module.play_audio.assert_not_awaited()
        module.play_audio.side_effect = pyddlvector.VectorProtocolError(
            "Unsupported WAV"
        )
        with pytest.raises(ServiceValidationError, match="Unsupported WAV"):
            await _call(hass)
        module.play_audio.side_effect = RuntimeError("sensitive path")
        with pytest.raises(
            HomeAssistantError, match="Vector audio playback failed"
        ) as err:
            await _call(hass)
        assert "sensitive path" not in str(err.value)

    asyncio.run(run())


@pytest.mark.parametrize("stop", ["disable", "reset", "shutdown"])
def test_pending_playback_cancelled_and_behavior_exclusive(tmp_path, monkeypatch, stop):
    async def run():
        hass, entry, coordinator, module, client = await _setup(
            tmp_path, monkeypatch, True
        )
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

        module.play_audio.side_effect = pending
        client.disconnect.side_effect = disconnect
        task = asyncio.create_task(_call(hass))
        await started.wait()
        with pytest.raises(ServiceValidationError, match="already has"):
            await _call(hass)
        if stop == "disable":
            entry.options[CONF_AUDIO_PLAYBACK] = False
            await _async_audio_options_updated(hass, entry)
            assert not hass.services.has_service(DOMAIN, SERVICE_PLAY_AUDIO)
        elif stop == "reset":
            await coordinator._async_reset_client(clear_robot_config=False)
        else:
            await coordinator.async_shutdown()
        with pytest.raises(ServiceValidationError, match="cancelled"):
            await task
        assert cancelled.is_set()
        assert not coordinator._motor_behavior_lock.locked()
        module.play_audio.assert_awaited_once()

    asyncio.run(run())


def test_existing_behavior_command_refuses_audio(tmp_path, monkeypatch):
    async def run():
        hass, _, coordinator, module, _ = await _setup(tmp_path, monkeypatch, True)
        async with coordinator._motor_behavior_lock:
            with pytest.raises(ServiceValidationError, match="already has"):
                await _call(hass)
        module.play_audio.assert_not_awaited()

    asyncio.run(run())


def test_unconfirmed_motor_stop_blocks_playback(tmp_path, monkeypatch):
    async def run():
        hass, _, coordinator, module, _ = await _setup(tmp_path, monkeypatch, True)
        coordinator._motor_stop_unacknowledged = True
        with pytest.raises(ServiceValidationError, match="Previous motor stop"):
            await _call(hass)
        module.play_audio.assert_not_awaited()

    asyncio.run(run())


def test_disabled_device_rejected_even_when_service_registered(tmp_path, monkeypatch):
    async def run():
        hass, entry, coordinator, module, _ = await _setup(tmp_path, monkeypatch, True)
        entry.options[CONF_AUDIO_PLAYBACK] = False
        hass.data[DOMAIN]["coordinators"]["another"] = SimpleNamespace(
            audio_playback_enabled=True
        )
        _sync_audio_service(hass)
        assert hass.services.has_service(DOMAIN, SERVICE_PLAY_AUDIO)
        with pytest.raises(ServiceValidationError, match="disabled"):
            await _call(hass)
        module.play_audio.assert_not_awaited()
        assert coordinator._audio_task is None

    asyncio.run(run())


def test_real_sdk_plays_silent_pcm_with_mocked_streams(tmp_path, monkeypatch):
    from pyddlvector.messaging import protocol

    class FakeStream:
        def __init__(self):
            self.writes = []
            self.responses = asyncio.Queue()
            self.closed = False

        async def write(self, request):
            self.writes.append(request)
            if isinstance(request, protocol.BehaviorControlRequest):
                if request.WhichOneof("request_type") == "control_request":
                    self.responses.put_nowait(
                        protocol.BehaviorControlResponse(
                            control_granted_response=protocol.ControlGrantedResponse()
                        )
                    )
            elif request.WhichOneof("audio_request_type") == "audio_stream_complete":
                self.responses.put_nowait(
                    protocol.ExternalAudioStreamResponse(
                        audio_stream_playback_complete=protocol.ExternalAudioStreamPlaybackComplete()
                    )
                )

        async def read(self):
            return await self.responses.get()

        async def done_writing(self):
            pass

        def done(self):
            return self.closed

        def cancel(self):
            self.closed = True

    async def run():
        hass, _, coordinator, _, client = await _setup(tmp_path, monkeypatch, True)
        coordinator._pyddlvector = pyddlvector
        control, audio = FakeStream(), FakeStream()
        client._control_lock = asyncio.Lock()
        client.motor_stop_unacknowledged = False
        client._get_rpc = {
            "BehaviorControl": lambda: control,
            "ExternalAudioStreamPlayback": lambda: audio,
        }.__getitem__
        await _call(hass, volume=23)
        assert [request.WhichOneof("request_type") for request in control.writes] == [
            "control_request",
            "control_release",
        ]
        assert [
            request.WhichOneof("audio_request_type") for request in audio.writes
        ] == ["audio_stream_prepare", "audio_stream_chunk", "audio_stream_complete"]
        assert audio.writes[0].audio_stream_prepare.audio_volume == 23
        assert audio.writes[0].audio_stream_prepare.audio_frame_rate == 16000
        assert audio.writes[1].audio_stream_chunk.audio_chunk_samples == b"\0" * 320
        assert control.closed and audio.closed

        (tmp_path / "media" / "silence.wav").write_bytes(b"not WAV")
        with pytest.raises(ServiceValidationError, match="Invalid PCM WAV"):
            await _call(hass)
        assert len(audio.writes) == 3

    asyncio.run(run())


def test_slow_file_read_times_out_without_playback(tmp_path, monkeypatch):
    async def run():
        hass, _, coordinator, module, _ = await _setup(tmp_path, monkeypatch, True)
        monkeypatch.setattr(
            "custom_components.vector.coordinator._DEFAULT_TIMEOUT_SECONDS", 0.01
        )

        async def slow_read(*args):
            await asyncio.Event().wait()

        monkeypatch.setattr(HomeAssistant, "async_add_executor_job", slow_read)
        with pytest.raises(HomeAssistantError, match="Timed out reading"):
            await _call(hass)
        assert not coordinator._motor_behavior_lock.locked()
        module.play_audio.assert_not_awaited()

    asyncio.run(run())


def test_options_enable_and_disable_registration(tmp_path, monkeypatch):
    async def run():
        hass, entry, _, module, _ = await _setup(tmp_path, monkeypatch)
        assert not hass.services.has_service(DOMAIN, SERVICE_PLAY_AUDIO)
        entry.options[CONF_AUDIO_PLAYBACK] = True
        await _async_audio_options_updated(hass, entry)
        assert hass.services.has_service(DOMAIN, SERVICE_PLAY_AUDIO)
        entry.options[CONF_AUDIO_PLAYBACK] = False
        await _async_audio_options_updated(hass, entry)
        assert not hass.services.has_service(DOMAIN, SERVICE_PLAY_AUDIO)
        module.play_audio.assert_not_awaited()

    asyncio.run(run())
