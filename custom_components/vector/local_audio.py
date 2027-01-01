"""Read only local WAV files from configured Home Assistant media directories."""

from __future__ import annotations

import os
import stat
from collections.abc import Mapping
from contextlib import ExitStack

from homeassistant.exceptions import ServiceValidationError

_LOCAL_PREFIX = "media-source://media_source/"


def read_local_wav(
    media_dirs: Mapping[str, str], media_id: str, max_bytes: int
) -> bytes:
    """Open a local media source safely; call this in an executor."""
    if not media_id.startswith(_LOCAL_PREFIX):
        raise ServiceValidationError(
            "Choose a WAV file from local Home Assistant media"
        )

    parts = media_id[len(_LOCAL_PREFIX) :].split("/")
    if (
        len(parts) < 2
        or any(
            part in {"", ".", ".."} or "\\" in part or "\x00" in part for part in parts
        )
        or parts[0] not in media_dirs
        or not parts[-1].lower().endswith(".wav")
    ):
        raise ServiceValidationError("Choose a valid local WAV media file")

    # Open relative to directory descriptors, refusing symlinks at every
    # untrusted path component, including the final file. Nonblocking open
    # prevents special files such as FIFOs from hanging the executor.
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        with ExitStack() as stack:
            directory = os.open(media_dirs[parts[0]], directory_flags)
            stack.callback(os.close, directory)
            for part in parts[1:-1]:
                directory = os.open(part, directory_flags, dir_fd=directory)
                stack.callback(os.close, directory)
            descriptor = os.open(
                parts[-1],
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=directory,
            )
            stack.callback(os.close, descriptor)
            file_stat = os.fstat(descriptor)
            if not stat.S_ISREG(file_stat.st_mode):
                raise ServiceValidationError("Local media must be a regular WAV file")
            if file_stat.st_size > max_bytes:
                raise ServiceValidationError("WAV file exceeds the audio size limit")
            with os.fdopen(descriptor, "rb", closefd=False) as file:
                audio = file.read(max_bytes + 1)
            if len(audio) > max_bytes:
                raise ServiceValidationError("WAV file exceeds the audio size limit")
    except (OSError, ValueError):
        raise ServiceValidationError(
            "Local WAV file is unavailable or not permitted"
        ) from None
    return audio
