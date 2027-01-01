"""Test preference selects through the platform and actual protobuf helpers."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

# Home Assistant aliases httpx during import, before loading integrations.
import homeassistant  # noqa: F401
import pyddlvector
import pytest
from pyddlvector.messaging import protocol

from custom_components.vector.coordinator import VectorCoordinator
from custom_components.vector.select import VectorPreferenceSelect, async_setup_entry
from custom_components.vector.text import VectorPreferenceText
from custom_components.vector.text import async_setup_entry as async_setup_text

_PAYLOAD = {
    "locale": "en-GB",
    "clock_24_hour": False,
    "temp_is_fahrenheit": True,
    "button_wakeword": 0,
    "default_location": "San Francisco, California",
    "time_zone": "Europe/London",
}


def _response() -> protocol.PullJdocsResponse:
    return protocol.PullJdocsResponse(
        named_jdocs=[
            protocol.NamedJdoc(
                jdoc_type=protocol.ROBOT_SETTINGS,
                doc=protocol.Jdoc(json_doc=json.dumps(_PAYLOAD)),
            )
        ]
    )


async def _platform(*, text: bool = False):
    entry = SimpleNamespace(entry_id="entry", data={}, options={})
    with patch("homeassistant.helpers.frame.report_usage"):
        vector = VectorCoordinator(Mock(), entry)
    client = SimpleNamespace(stub=SimpleNamespace(PullJdocs=object()), rpc=AsyncMock())
    vector._client = client
    vector._pyddlvector = pyddlvector
    vector._messaging = pyddlvector.messaging
    vector._async_get_client = AsyncMock(return_value=(client, vector._messaging))
    vector.async_set_updated_data = Mock()
    entry.runtime_data = {"coordinator": vector}
    entities = []
    setup = async_setup_text if text else async_setup_entry
    entity_type = VectorPreferenceText if text else VectorPreferenceSelect
    await setup(Mock(), entry, entities.extend)
    return (
        vector,
        client,
        {
            entity.translation_key: entity
            for entity in entities
            if isinstance(entity, entity_type)
        },
    )


@pytest.mark.parametrize(
    ("key", "initial", "selected", "field", "raw"),
    [
        ("locale", "en_gb", "ja_jp", "locale", "ja-JP"),
        ("time_format", "12_hour", "24_hour", "clock_24_hour", True),
        ("temperature_unit", "fahrenheit", "celsius", "temp_is_fahrenheit", False),
        ("button_action", "hey_vector", "alexa", "button_wakeword", 1),
    ],
)
def test_select_reads_and_writes_through_platform(
    key, initial, selected, field, raw
) -> None:
    async def run():
        vector, client, entities = await _platform()
        assert len(entities) == 4
        entity = entities[key]
        assert entity.entity_registry_enabled_default is False
        assert entity.unique_id == f"entry_{key}"
        client.rpc.return_value = _response()
        await vector._async_read_robot_preferences(client)
        assert entity.current_option == initial

        client.rpc.return_value = protocol.UpdateSettingsResponse(
            code=protocol.SETTINGS_ACCEPTED,
        )
        await entity.async_select_option(selected)
        assert entity.current_option == selected
        assert selected in entity.options
        method, request = client.rpc.await_args.args
        assert method == "UpdateSettings"
        assert request.settings.HasField(field)
        assert getattr(request.settings, field) == raw
        assert len(request.settings.ListFields()) == 1
        vector.async_set_updated_data.assert_called_once_with(None)

    asyncio.run(run())


def test_failed_preference_write_keeps_previous_state() -> None:
    async def run():
        vector, client, entities = await _platform()
        client.rpc.return_value = _response()
        await vector._async_read_robot_preferences(client)
        entity = entities["locale"]
        client.rpc.return_value = protocol.UpdateSettingsResponse(
            status=protocol.ResponseStatus(code=protocol.ResponseStatus.NOT_FOUND)
        )
        with pytest.raises(pyddlvector.VectorProtocolError):
            await entity.async_select_option("en_us")
        assert entity.current_option == "en_gb"
        vector.async_set_updated_data.assert_not_called()

    asyncio.run(run())


def test_preference_read_and_write_are_serialized() -> None:
    async def run():
        vector, client, entities = await _platform()
        read_started = asyncio.Event()
        finish_read = asyncio.Event()

        async def rpc(method, request, **kwargs):
            if method == "PullJdocs":
                read_started.set()
                await finish_read.wait()
                return _response()
            assert method == "UpdateSettings"
            return protocol.UpdateSettingsResponse(code=protocol.SETTINGS_ACCEPTED)

        client.rpc.side_effect = rpc
        read = asyncio.create_task(vector._async_read_robot_preferences(client))
        await read_started.wait()
        write = asyncio.create_task(entities["locale"].async_select_option("en_us"))
        await asyncio.sleep(0)
        assert client.rpc.await_count == 1
        finish_read.set()
        await asyncio.gather(read, write)
        assert entities["locale"].current_option == "en_us"

    asyncio.run(run())


@pytest.mark.parametrize(
    ("field", "initial", "selected"),
    [
        ("default_location", "San Francisco, California", "Copenhagen, Denmark"),
        ("time_zone", "Europe/London", "Europe/Copenhagen"),
    ],
)
def test_text_preferences_read_and_write_through_platform(
    field, initial, selected
) -> None:
    async def run():
        vector, client, entities = await _platform(text=True)
        assert len(entities) == 2
        entity = entities[field]
        assert entity.entity_registry_enabled_default is False
        assert entity.unique_id == f"entry_{field}"
        assert entity.native_min == 1
        client.rpc.return_value = _response()
        await vector._async_read_robot_preferences(client)
        assert entity.native_value == initial

        client.rpc.return_value = protocol.UpdateSettingsResponse(
            code=protocol.SETTINGS_ACCEPTED,
        )
        await entity.async_set_value(f" {selected} ")
        assert entity.native_value == selected
        assert entity.state == selected
        method, request = client.rpc.await_args.args
        assert method == "UpdateSettings"
        assert request.settings.HasField(field)
        assert getattr(request.settings, field) == selected
        assert len(request.settings.ListFields()) == 1
        vector.async_set_updated_data.assert_called_once_with(None)

    asyncio.run(run())


@pytest.mark.parametrize("field", ["default_location", "time_zone"])
@pytest.mark.parametrize("invalid", ["", "  ", "x" * 256])
def test_invalid_text_preferences_do_not_write(field, invalid) -> None:
    async def run():
        vector, client, entities = await _platform(text=True)
        client.rpc.return_value = _response()
        await vector._async_read_robot_preferences(client)
        entity = entities[field]
        with pytest.raises(ValueError):
            await entity.async_set_value(invalid)
        assert entity.native_value == _PAYLOAD[field]
        assert client.rpc.await_count == 1
        vector.async_set_updated_data.assert_not_called()

    asyncio.run(run())


@pytest.mark.parametrize("field", ["default_location", "time_zone"])
def test_failed_text_preference_write_keeps_previous_state(field) -> None:
    async def run():
        vector, client, entities = await _platform(text=True)
        client.rpc.return_value = _response()
        await vector._async_read_robot_preferences(client)
        entity = entities[field]
        client.rpc.return_value = protocol.UpdateSettingsResponse(
            status=protocol.ResponseStatus(code=protocol.ResponseStatus.NOT_FOUND)
        )
        with pytest.raises(pyddlvector.VectorProtocolError):
            await entity.async_set_value("Some value")
        assert entity.native_value == _PAYLOAD[field]
        vector.async_set_updated_data.assert_not_called()

    asyncio.run(run())


def test_overlong_text_preference_reads_as_unknown() -> None:
    async def run():
        vector, client, entities = await _platform(text=True)
        client.rpc.return_value = protocol.PullJdocsResponse(
            named_jdocs=[
                protocol.NamedJdoc(
                    jdoc_type=protocol.ROBOT_SETTINGS,
                    doc=protocol.Jdoc(
                        json_doc=json.dumps({"default_location": "x" * 256})
                    ),
                )
            ]
        )
        await vector._async_read_robot_preferences(client)
        assert entities["default_location"].native_value is None
        assert entities["time_zone"].native_value is None

    asyncio.run(run())
