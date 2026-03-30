"""Audio output device enumeration and control."""

from __future__ import annotations

import logging
import struct
from dataclasses import dataclass
from typing import Callable

from finetune_tui.audio import core_audio as ca

logger = logging.getLogger(__name__)


@dataclass
class AudioDevice:
    id: int
    name: str
    uid: str
    channel_count: int
    is_default: bool


def _get_device_ids() -> list[int]:
    """Return all AudioDevice IDs on the system."""
    try:
        size = ca.get_property_size(
            ca.kAudioObjectSystemObject, ca.kAudioHardwarePropertyDevices,
        )
    except OSError:
        logger.exception("Failed to get device list size")
        return []
    count = size // 4
    raw = ca.get_property(
        ca.kAudioObjectSystemObject, ca.kAudioHardwarePropertyDevices,
        size=size,
    )
    return list(struct.unpack(f"<{count}I", raw))


def _get_device_name(device_id: int) -> str:
    """Get the human-readable name of a device."""
    try:
        return ca.get_cfstring_property(
            device_id, ca.kAudioObjectPropertyName,
        )
    except OSError:
        return f"Device {device_id}"


def _get_device_uid(device_id: int) -> str:
    """Get the UID string of a device."""
    try:
        return ca.get_cfstring_property(
            device_id, ca.kAudioDevicePropertyDeviceUID,
        )
    except OSError:
        return ""


def _get_output_channel_count(device_id: int) -> int:
    """Return number of output channels (0 means no output)."""
    try:
        raw = ca.get_property(
            device_id,
            ca.kAudioDevicePropertyStreamConfiguration,
            scope=ca.kAudioObjectPropertyScopeOutput,
        )
    except OSError:
        return 0
    if len(raw) < 8:
        return 0
    # AudioBufferList layout (arm64):
    #   UInt32 mNumberBuffers     (offset 0)
    #   4 bytes padding           (for pointer alignment)
    #   AudioBuffer[]:
    #     UInt32 mNumberChannels  (offset 8 + i*16)
    #     UInt32 mDataByteSize    (offset 12 + i*16)
    #     void*  mData            (offset 16 + i*16, 8 bytes on arm64)
    num_buffers = struct.unpack_from("=I", raw, 0)[0]
    channels = 0
    # AudioBuffer size: 4 + 4 + pointer_size, with possible padding
    audio_buffer_size = 4 + 4 + struct.calcsize("P")
    # First AudioBuffer starts at offset 8 (4 bytes mNumberBuffers + 4 padding)
    offset = 8
    for _ in range(num_buffers):
        if offset + 8 > len(raw):
            break
        n_channels = struct.unpack_from("=I", raw, offset)[0]
        channels += n_channels
        offset += audio_buffer_size
    return channels


def get_default_output_device_id() -> int:
    """Return the AudioObjectID of the default output device."""
    return ca.get_property_u32(
        ca.kAudioObjectSystemObject,
        ca.kAudioHardwarePropertyDefaultOutputDevice,
    )


def list_output_devices() -> list[AudioDevice]:
    """Enumerate all output-capable audio devices."""
    default_id = get_default_output_device_id()
    devices: list[AudioDevice] = []
    for did in _get_device_ids():
        ch = _get_output_channel_count(did)
        if ch == 0:
            continue
        uid = _get_device_uid(did)
        # Hide aggregate devices created by our process taps
        if uid.startswith("com.finetune.tap."):
            continue
        devices.append(AudioDevice(
            id=did,
            name=_get_device_name(did),
            uid=uid,
            channel_count=ch,
            is_default=(did == default_id),
        ))
    return devices


def get_default_output_device() -> AudioDevice | None:
    """Return the default output device."""
    did = get_default_output_device_id()
    ch = _get_output_channel_count(did)
    return AudioDevice(
        id=did,
        name=_get_device_name(did),
        uid=_get_device_uid(did),
        channel_count=max(ch, 2),
        is_default=True,
    )


def set_default_output_device(device_id: int) -> None:
    """Set the system default output device."""
    ca.set_property_u32(
        ca.kAudioObjectSystemObject,
        ca.kAudioHardwarePropertyDefaultOutputDevice,
        value=device_id,
    )


def get_device_volume(device_id: int, channel: int = 1) -> float:
    """Get device volume (0.0-1.0) for a given channel (1=left, 2=right)."""
    # Try the requested channel, then fall back to master (element 0)
    for element in (channel, 0):
        try:
            return ca.get_property_f32(
                device_id,
                ca.kAudioDevicePropertyVolumeScalar,
                scope=ca.kAudioObjectPropertyScopeOutput,
                element=element,
            )
        except OSError:
            continue
    return 1.0


def set_device_volume(device_id: int, volume: float, channel: int = 0) -> None:
    """Set device volume (0.0-1.0). channel=0 sets all channels."""
    volume = max(0.0, min(1.0, volume))
    logger.debug("set_device_volume(device_id=%d, volume=%.3f, channel=%d)", device_id, volume, channel)
    if channel == 0:
        # Try per-channel first (1=left, 2=right)
        any_set = False
        for ch in (1, 2):
            try:
                ca.set_property_f32(
                    device_id,
                    ca.kAudioDevicePropertyVolumeScalar,
                    scope=ca.kAudioObjectPropertyScopeOutput,
                    element=ch,
                    value=volume,
                )
                any_set = True
                logger.debug("Set volume on device %d ch %d to %.3f", device_id, ch, volume)
            except OSError as e:
                logger.debug("set_property_f32 failed device=%d ch=%d: %s", device_id, ch, e)
        # Fallback: master channel (element 0) for devices without per-channel
        if not any_set:
            try:
                ca.set_property_f32(
                    device_id,
                    ca.kAudioDevicePropertyVolumeScalar,
                    scope=ca.kAudioObjectPropertyScopeOutput,
                    element=0,
                    value=volume,
                )
                logger.debug("Set volume on device %d master to %.3f", device_id, volume)
            except OSError as e:
                logger.debug("Could not set volume on device %d: %s", device_id, e)
    else:
        ca.set_property_f32(
            device_id,
            ca.kAudioDevicePropertyVolumeScalar,
            scope=ca.kAudioObjectPropertyScopeOutput,
            element=channel,
            value=volume,
        )


def get_device_mute(device_id: int) -> bool:
    """Get mute state of a device."""
    try:
        return ca.get_property_u32(
            device_id,
            ca.kAudioDevicePropertyMute,
            scope=ca.kAudioObjectPropertyScopeOutput,
        ) != 0
    except OSError:
        return False


def set_device_mute(device_id: int, muted: bool) -> None:
    """Set mute state of a device."""
    ca.set_property_u32(
        device_id,
        ca.kAudioDevicePropertyMute,
        scope=ca.kAudioObjectPropertyScopeOutput,
        value=1 if muted else 0,
    )


# Keep references to prevent GC of C callbacks
_listeners: list = []


def register_device_change_callback(callback: Callable[[], None]) -> None:
    """Register a callback that fires when the device list or default changes."""
    try:
        ref = ca.add_property_listener(
            ca.kAudioObjectSystemObject,
            ca.kAudioHardwarePropertyDevices,
            callback=callback,
        )
        _listeners.append(ref)
    except OSError:
        logger.exception("Failed to register device list listener")

    try:
        ref = ca.add_property_listener(
            ca.kAudioObjectSystemObject,
            ca.kAudioHardwarePropertyDefaultOutputDevice,
            callback=callback,
        )
        _listeners.append(ref)
    except OSError:
        logger.exception("Failed to register default device listener")
