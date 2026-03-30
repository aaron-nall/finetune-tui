"""Low-level CoreAudio property access via pyobjc + ctypes.

Provides thin Python helpers around AudioObjectGetPropertyData /
AudioObjectSetPropertyData for cases where pyobjc doesn't expose them
directly.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import logging
import struct
from typing import Any

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Load CoreAudio framework via ctypes
# ---------------------------------------------------------------------------

_lib_path = ctypes.util.find_library("CoreAudio")
if _lib_path is None:
    raise ImportError("CoreAudio framework not found")

_ca = ctypes.cdll.LoadLibrary(_lib_path)

# ---------------------------------------------------------------------------
# C types / structs
# ---------------------------------------------------------------------------


class AudioObjectPropertyAddress(ctypes.Structure):
    _fields_ = [
        ("mSelector", ctypes.c_uint32),
        ("mScope", ctypes.c_uint32),
        ("mElement", ctypes.c_uint32),
    ]


# OSStatus return type
OSStatus = ctypes.c_int32
AudioObjectID = ctypes.c_uint32

# ---------------------------------------------------------------------------
# Function signatures
# ---------------------------------------------------------------------------

_ca.AudioObjectGetPropertyData.restype = OSStatus
_ca.AudioObjectGetPropertyData.argtypes = [
    AudioObjectID,                              # inObjectID
    ctypes.POINTER(AudioObjectPropertyAddress), # inAddress
    ctypes.c_uint32,                            # inQualifierDataSize
    ctypes.c_void_p,                            # inQualifierData
    ctypes.POINTER(ctypes.c_uint32),            # ioDataSize
    ctypes.c_void_p,                            # outData
]

_ca.AudioObjectSetPropertyData.restype = OSStatus
_ca.AudioObjectSetPropertyData.argtypes = [
    AudioObjectID,                              # inObjectID
    ctypes.POINTER(AudioObjectPropertyAddress), # inAddress
    ctypes.c_uint32,                            # inQualifierDataSize
    ctypes.c_void_p,                            # inQualifierData
    ctypes.c_uint32,                            # inDataSize
    ctypes.c_void_p,                            # inData
]

_ca.AudioObjectGetPropertyDataSize.restype = OSStatus
_ca.AudioObjectGetPropertyDataSize.argtypes = [
    AudioObjectID,
    ctypes.POINTER(AudioObjectPropertyAddress),
    ctypes.c_uint32,
    ctypes.c_void_p,
    ctypes.POINTER(ctypes.c_uint32),
]

_ca.AudioObjectHasProperty.restype = ctypes.c_bool
_ca.AudioObjectHasProperty.argtypes = [
    AudioObjectID,
    ctypes.POINTER(AudioObjectPropertyAddress),
]

# Listener callback type: (AudioObjectID, UInt32, *AudioObjectPropertyAddress, *void) -> OSStatus
AudioObjectPropertyListenerProc = ctypes.CFUNCTYPE(
    OSStatus, AudioObjectID, ctypes.c_uint32,
    ctypes.POINTER(AudioObjectPropertyAddress), ctypes.c_void_p,
)

_ca.AudioObjectAddPropertyListener.restype = OSStatus
_ca.AudioObjectAddPropertyListener.argtypes = [
    AudioObjectID,
    ctypes.POINTER(AudioObjectPropertyAddress),
    AudioObjectPropertyListenerProc,
    ctypes.c_void_p,
]

_ca.AudioObjectRemovePropertyListener.restype = OSStatus
_ca.AudioObjectRemovePropertyListener.argtypes = [
    AudioObjectID,
    ctypes.POINTER(AudioObjectPropertyAddress),
    AudioObjectPropertyListenerProc,
    ctypes.c_void_p,
]

# ---------------------------------------------------------------------------
# Well-known constants — imported from pyobjc where available
# ---------------------------------------------------------------------------

try:
    from CoreAudio import (  # type: ignore[import-untyped]
        kAudioHardwarePropertyDevices,
        kAudioHardwarePropertyDefaultOutputDevice,
        kAudioObjectPropertyName,
        kAudioDevicePropertyDeviceUID,
        kAudioDevicePropertyVolumeScalar,
        kAudioDevicePropertyMute,
        kAudioDevicePropertyStreamConfiguration,
        kAudioDevicePropertyNominalSampleRate,
        kAudioDevicePropertyStreams,
        kAudioDevicePropertyTransportType,
        kAudioObjectPropertyScopeGlobal,
        kAudioObjectPropertyScopeOutput,
        kAudioObjectPropertyScopeInput,
        kAudioObjectPropertyElementMain,
        kAudioObjectSystemObject,
    )
except ImportError:
    # Fallback: hardcoded FourCC values (big-endian)
    import struct as _struct
    def _fourcc(s: str) -> int:
        return _struct.unpack(">I", s.encode("ascii"))[0]

    kAudioHardwarePropertyDevices = _fourcc("dev#")
    kAudioHardwarePropertyDefaultOutputDevice = _fourcc("dOut")
    kAudioObjectPropertyName = _fourcc("lnam")
    kAudioDevicePropertyDeviceUID = _fourcc("uid ")
    kAudioDevicePropertyVolumeScalar = _fourcc("volm")
    kAudioDevicePropertyMute = _fourcc("mute")
    kAudioDevicePropertyStreamConfiguration = _fourcc("slay")
    kAudioDevicePropertyNominalSampleRate = _fourcc("nsrt")
    kAudioDevicePropertyStreams = _fourcc("stm#")
    kAudioDevicePropertyTransportType = _fourcc("tran")
    kAudioObjectPropertyScopeGlobal = _fourcc("glob")
    kAudioObjectPropertyScopeOutput = _fourcc("outp")
    kAudioObjectPropertyScopeInput = _fourcc("inpt")
    kAudioObjectPropertyElementMain = 0
    kAudioObjectSystemObject = 1

# ---------------------------------------------------------------------------
# Python helpers
# ---------------------------------------------------------------------------


def _make_address(
    selector: int,
    scope: int = kAudioObjectPropertyScopeGlobal,
    element: int = kAudioObjectPropertyElementMain,
) -> AudioObjectPropertyAddress:
    return AudioObjectPropertyAddress(selector, scope, element)


def has_property(
    obj_id: int,
    selector: int,
    scope: int = kAudioObjectPropertyScopeGlobal,
    element: int = kAudioObjectPropertyElementMain,
) -> bool:
    """Check if an audio object has a given property."""
    addr = _make_address(selector, scope, element)
    return _ca.AudioObjectHasProperty(obj_id, ctypes.byref(addr))


def get_property_size(
    obj_id: int,
    selector: int,
    scope: int = kAudioObjectPropertyScopeGlobal,
    element: int = kAudioObjectPropertyElementMain,
) -> int:
    """Return the byte size of a property's data."""
    addr = _make_address(selector, scope, element)
    size = ctypes.c_uint32(0)
    status = _ca.AudioObjectGetPropertyDataSize(
        obj_id, ctypes.byref(addr), 0, None, ctypes.byref(size),
    )
    if status != 0:
        raise OSError(f"AudioObjectGetPropertyDataSize failed: {status}")
    return size.value


def get_property(
    obj_id: int,
    selector: int,
    scope: int = kAudioObjectPropertyScopeGlobal,
    element: int = kAudioObjectPropertyElementMain,
    size: int | None = None,
) -> bytes:
    """Read raw bytes of a CoreAudio property."""
    addr = _make_address(selector, scope, element)
    if size is None:
        size = get_property_size(obj_id, selector, scope, element)
    buf = (ctypes.c_ubyte * size)()
    data_size = ctypes.c_uint32(size)
    status = _ca.AudioObjectGetPropertyData(
        obj_id, ctypes.byref(addr), 0, None, ctypes.byref(data_size), buf,
    )
    if status != 0:
        raise OSError(f"AudioObjectGetPropertyData failed: {status}")
    return bytes(buf[: data_size.value])


def set_property(
    obj_id: int,
    selector: int,
    scope: int = kAudioObjectPropertyScopeGlobal,
    element: int = kAudioObjectPropertyElementMain,
    data: bytes = b"",
) -> None:
    """Write raw bytes to a CoreAudio property."""
    addr = _make_address(selector, scope, element)
    buf = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    status = _ca.AudioObjectSetPropertyData(
        obj_id, ctypes.byref(addr), 0, None, len(data), buf,
    )
    if status != 0:
        raise OSError(f"AudioObjectSetPropertyData failed: {status}")


def get_property_u32(
    obj_id: int,
    selector: int,
    scope: int = kAudioObjectPropertyScopeGlobal,
    element: int = kAudioObjectPropertyElementMain,
) -> int:
    """Read a UInt32 property."""
    raw = get_property(obj_id, selector, scope, element, size=4)
    return struct.unpack("<I", raw)[0]


def set_property_u32(
    obj_id: int,
    selector: int,
    scope: int = kAudioObjectPropertyScopeGlobal,
    element: int = kAudioObjectPropertyElementMain,
    value: int = 0,
) -> None:
    """Write a UInt32 property."""
    set_property(obj_id, selector, scope, element, struct.pack("<I", value))


def get_property_f32(
    obj_id: int,
    selector: int,
    scope: int = kAudioObjectPropertyScopeGlobal,
    element: int = kAudioObjectPropertyElementMain,
) -> float:
    """Read a Float32 property."""
    raw = get_property(obj_id, selector, scope, element, size=4)
    return struct.unpack("<f", raw)[0]


def set_property_f32(
    obj_id: int,
    selector: int,
    scope: int = kAudioObjectPropertyScopeGlobal,
    element: int = kAudioObjectPropertyElementMain,
    value: float = 0.0,
) -> None:
    """Write a Float32 property."""
    set_property(obj_id, selector, scope, element, struct.pack("<f", value))


# Load CoreFoundation for CFString handling
_cf_path = ctypes.util.find_library("CoreFoundation")
_cf = ctypes.cdll.LoadLibrary(_cf_path) if _cf_path else None
if _cf is not None:
    _cf.CFStringGetLength.restype = ctypes.c_long
    _cf.CFStringGetLength.argtypes = [ctypes.c_void_p]
    _cf.CFStringGetCStringPtr.restype = ctypes.c_char_p
    _cf.CFStringGetCStringPtr.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    _cf.CFStringGetCString.restype = ctypes.c_bool
    _cf.CFStringGetCString.argtypes = [
        ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32,
    ]
    _cf.CFRelease.restype = None
    _cf.CFRelease.argtypes = [ctypes.c_void_p]

_kCFStringEncodingUTF8 = 0x08000100


def _cfstring_to_str(cf_ref: ctypes.c_void_p) -> str:
    """Convert a CFStringRef (as ctypes void pointer) to a Python str."""
    if _cf is None or cf_ref.value is None:
        return ""
    ptr = _cf.CFStringGetCStringPtr(cf_ref, _kCFStringEncodingUTF8)
    if ptr:
        return ptr.decode("utf-8")
    length = _cf.CFStringGetLength(cf_ref)
    buf_size = length * 4 + 1
    buf = ctypes.create_string_buffer(buf_size)
    if _cf.CFStringGetCString(cf_ref, buf, buf_size, _kCFStringEncodingUTF8):
        return buf.value.decode("utf-8")
    return ""


def get_cfstring_property(
    obj_id: int,
    selector: int,
    scope: int = kAudioObjectPropertyScopeGlobal,
    element: int = kAudioObjectPropertyElementMain,
) -> str:
    """Read a CFString property and return as Python str."""
    addr = _make_address(selector, scope, element)
    size = ctypes.c_uint32(ctypes.sizeof(ctypes.c_void_p))
    cf_ref = ctypes.c_void_p()
    status = _ca.AudioObjectGetPropertyData(
        obj_id, ctypes.byref(addr), 0, None,
        ctypes.byref(size), ctypes.byref(cf_ref),
    )
    if status != 0:
        raise OSError(f"AudioObjectGetPropertyData (CFString) failed: {status}")
    if cf_ref.value is None:
        return ""
    result = _cfstring_to_str(cf_ref)
    return result


def add_property_listener(
    obj_id: int,
    selector: int,
    scope: int = kAudioObjectPropertyScopeGlobal,
    element: int = kAudioObjectPropertyElementMain,
    callback: Any = None,
) -> AudioObjectPropertyListenerProc:
    """Register a property change listener. Returns the C callback (prevent GC)."""
    addr = _make_address(selector, scope, element)

    @AudioObjectPropertyListenerProc
    def _listener(obj, num_addresses, addresses, client_data):
        try:
            if callback:
                callback()
        except Exception:
            logger.exception("Property listener callback error")
        return 0

    status = _ca.AudioObjectAddPropertyListener(
        obj_id, ctypes.byref(addr), _listener, None,
    )
    if status != 0:
        raise OSError(f"AudioObjectAddPropertyListener failed: {status}")
    return _listener
