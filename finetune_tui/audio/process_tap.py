"""macOS 14 AudioProcessTap with per-app volume, mute, and metering.

Creates per-app audio taps using AudioHardwareCreateProcessTap.  Each tap
gets an aggregate device + a HAL-input AudioUnit that we *pull* from inside
a single IO-proc installed on the system default output device.  The IO-proc
mixes the volume-adjusted tap audio into the output buffer that the HAL
already filled with the normal system mix (minus the muted processes).
"""

from __future__ import annotations

import ctypes
import ctypes.util
import logging
import math
import struct
import threading
from dataclasses import dataclass, field
from typing import Any

from finetune_tui.permissions import PermissionStatus, check_audio_capture_permission

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# pyobjc CoreAudio bindings (macOS 14+)
# ---------------------------------------------------------------------------

_HAS_TAP_API = False

try:
    from CoreAudio import (  # type: ignore[import-untyped]
        AudioHardwareCreateProcessTap,
        AudioHardwareDestroyProcessTap,
        AudioHardwareCreateAggregateDevice,
        AudioHardwareDestroyAggregateDevice,
        CATapDescription,
    )
    _HAS_TAP_API = True
except ImportError:
    logger.debug("CoreAudio process-tap bindings not available")

_kAudioTapPropertyUID = struct.unpack(">I", b"tuid")[0]

# ---------------------------------------------------------------------------
# CoreAudio + AudioToolbox via ctypes
# ---------------------------------------------------------------------------

_ca_path = ctypes.util.find_library("CoreAudio")
_ca = ctypes.cdll.LoadLibrary(_ca_path) if _ca_path else None

_at_path = ctypes.util.find_library("AudioToolbox")
_at = ctypes.cdll.LoadLibrary(_at_path) if _at_path else None

OSStatus = ctypes.c_int32
AudioObjectID = ctypes.c_uint32
AudioUnit_t = ctypes.c_void_p
AudioComponent = ctypes.c_void_p
AudioDeviceIOProcID = ctypes.c_void_p


def _fourcc(s: str) -> int:
    return struct.unpack(">I", s.encode("ascii"))[0]


# --- Structs ---------------------------------------------------------------

class AudioTimeStamp(ctypes.Structure):
    _fields_ = [
        ("mSampleTime", ctypes.c_double),
        ("mHostTime", ctypes.c_uint64),
        ("mRateScalar", ctypes.c_double),
        ("mWordClockTime", ctypes.c_uint64),
        ("mSMPTETime", ctypes.c_uint8 * 24),
        ("mFlags", ctypes.c_uint32),
        ("mReserved", ctypes.c_uint32),
    ]


class AudioBuffer(ctypes.Structure):
    _fields_ = [
        ("mNumberChannels", ctypes.c_uint32),
        ("mDataByteSize", ctypes.c_uint32),
        ("mData", ctypes.c_void_p),
    ]


class AudioBufferList(ctypes.Structure):
    _fields_ = [
        ("mNumberBuffers", ctypes.c_uint32),
        ("mBuffers", AudioBuffer * 1),
    ]


class AudioComponentDescription(ctypes.Structure):
    _fields_ = [
        ("componentType", ctypes.c_uint32),
        ("componentSubType", ctypes.c_uint32),
        ("componentManufacturer", ctypes.c_uint32),
        ("componentFlags", ctypes.c_uint32),
        ("componentFlagsMask", ctypes.c_uint32),
    ]


class AudioStreamBasicDescription(ctypes.Structure):
    _fields_ = [
        ("mSampleRate", ctypes.c_double),
        ("mFormatID", ctypes.c_uint32),
        ("mFormatFlags", ctypes.c_uint32),
        ("mBytesPerPacket", ctypes.c_uint32),
        ("mFramesPerPacket", ctypes.c_uint32),
        ("mBytesPerFrame", ctypes.c_uint32),
        ("mChannelsPerFrame", ctypes.c_uint32),
        ("mBitsPerChannel", ctypes.c_uint32),
        ("mReserved", ctypes.c_uint32),
    ]


# --- IO proc callback type -------------------------------------------------

AudioDeviceIOProc = ctypes.CFUNCTYPE(
    OSStatus,
    AudioObjectID,                        # inDevice
    ctypes.POINTER(AudioTimeStamp),       # inNow
    ctypes.POINTER(AudioBufferList),      # inInputData
    ctypes.POINTER(AudioTimeStamp),       # inInputTime
    ctypes.POINTER(AudioBufferList),      # outOutputData
    ctypes.POINTER(AudioTimeStamp),       # inOutputTime
    ctypes.c_void_p,                      # inClientData
)

# --- AudioUnit render callback type -------------------------------------------

AudioUnitRenderCallback = ctypes.CFUNCTYPE(
    OSStatus,
    ctypes.c_void_p,                      # inRefCon
    ctypes.POINTER(ctypes.c_uint32),      # ioActionFlags
    ctypes.POINTER(AudioTimeStamp),       # inTimeStamp
    ctypes.c_uint32,                      # inBusNumber
    ctypes.c_uint32,                      # inNumberFrames
    ctypes.POINTER(AudioBufferList),      # ioData
)


class AURenderCallbackStruct(ctypes.Structure):
    """AudioUnit render callback structure."""
    _fields_ = [
        ("inProc", AudioUnitRenderCallback),
        ("inProcRefCon", ctypes.c_void_p),
    ]

# --- AudioUnit constants ---------------------------------------------------

kAudioUnitType_Output = _fourcc("auou")
kAudioUnitSubType_HALOutput = _fourcc("ahal")
kAudioUnitSubType_DefaultOutput = _fourcc("dOut")
kAudioUnitSubType_SystemAudio = _fourcc("sys ")
kAudioUnitManufacturer_Apple = _fourcc("appl")
kAudioUnitScope_Input = 1
kAudioUnitScope_Output = 2
kAudioUnitScope_Global = 0
kAudioOutputUnitProperty_EnableIO = 2003
kAudioOutputUnitProperty_CurrentDevice = 2000
kAudioUnitProperty_StreamFormat = 8
kAudioUnitProperty_SetRenderCallback = 23

# --- Wire up ctypes function signatures ------------------------------------

if _ca is not None:
    _ca.AudioDeviceCreateIOProcID.restype = OSStatus
    _ca.AudioDeviceCreateIOProcID.argtypes = [
        AudioObjectID, AudioDeviceIOProc, ctypes.c_void_p,
        ctypes.POINTER(AudioDeviceIOProcID),
    ]
    _ca.AudioDeviceDestroyIOProcID.restype = OSStatus
    _ca.AudioDeviceDestroyIOProcID.argtypes = [AudioObjectID, AudioDeviceIOProcID]
    _ca.AudioDeviceStart.restype = OSStatus
    _ca.AudioDeviceStart.argtypes = [AudioObjectID, AudioDeviceIOProcID]
    _ca.AudioDeviceStop.restype = OSStatus
    _ca.AudioDeviceStop.argtypes = [AudioObjectID, AudioDeviceIOProcID]

if _at is not None:
    _at.AudioComponentFindNext.restype = AudioComponent
    _at.AudioComponentFindNext.argtypes = [AudioComponent, ctypes.POINTER(AudioComponentDescription)]
    _at.AudioComponentInstanceNew.restype = OSStatus
    _at.AudioComponentInstanceNew.argtypes = [AudioComponent, ctypes.POINTER(AudioUnit_t)]
    _at.AudioComponentInstanceDispose.restype = OSStatus
    _at.AudioComponentInstanceDispose.argtypes = [AudioUnit_t]
    _at.AudioUnitSetProperty.restype = OSStatus
    _at.AudioUnitSetProperty.argtypes = [
        AudioUnit_t, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
        ctypes.c_void_p, ctypes.c_uint32,
    ]
    _at.AudioUnitGetProperty.restype = OSStatus
    _at.AudioUnitGetProperty.argtypes = [
        AudioUnit_t, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32),
    ]
    _at.AudioUnitInitialize.restype = OSStatus
    _at.AudioUnitInitialize.argtypes = [AudioUnit_t]
    _at.AudioUnitUninitialize.restype = OSStatus
    _at.AudioUnitUninitialize.argtypes = [AudioUnit_t]
    _at.AudioOutputUnitStart.restype = OSStatus
    _at.AudioOutputUnitStart.argtypes = [AudioUnit_t]
    _at.AudioOutputUnitStop.restype = OSStatus
    _at.AudioOutputUnitStop.argtypes = [AudioUnit_t]
    _at.AudioUnitRender.restype = OSStatus
    _at.AudioUnitRender.argtypes = [
        AudioUnit_t, ctypes.POINTER(ctypes.c_uint32),
        ctypes.POINTER(AudioTimeStamp), ctypes.c_uint32, ctypes.c_uint32,
        ctypes.POINTER(AudioBufferList),
    ]

# ---------------------------------------------------------------------------
# Per-tap state
# ---------------------------------------------------------------------------

MAX_FRAMES = 4096
MAX_CHANNELS = 2


@dataclass
class TapState:
    pid: int
    volume: float = 1.0
    muted: bool = False
    level_left: float = 0.0
    level_right: float = 0.0
    tap_id: int = 0
    aggregate_id: int = 0
    input_au: ctypes.c_void_p = field(default_factory=lambda: ctypes.c_void_p())
    active: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _meter_log_count: int = 0
    # Pre-allocated pull buffer (non-interleaved stereo float32)
    _pull_buf_data: list = field(default_factory=list)
    _pull_abl: Any = None


_taps: dict[int, TapState] = {}
_taps_lock = threading.Lock()

# ---------------------------------------------------------------------------
# Global Default Output AudioUnit (replaces IO proc approach)
# ---------------------------------------------------------------------------

_output_au: ctypes.c_void_p = ctypes.c_void_p()  # Default Output AudioUnit
_output_au_render_ref: Any = None  # prevent GC of render callback
_output_au_started: bool = False


def _get_buf_ptr(abl: ctypes.POINTER(AudioBufferList), idx: int) -> AudioBuffer:
    return ctypes.cast(
        ctypes.addressof(abl.contents.mBuffers) + idx * ctypes.sizeof(AudioBuffer),
        ctypes.POINTER(AudioBuffer),
    ).contents


_render_callback_count = 0  # Debug counter

def _output_au_render_callback(in_ref_con, io_action_flags, in_time_stamp, in_bus_number, in_number_frames, io_data):
    """AudioUnit render callback for Output unit. Pull tap audio, mix into output."""
    global _render_callback_count
    try:
        _render_callback_count += 1
        if _render_callback_count <= 5:  # Log first 5 calls
            logger.debug(f"Render callback #{_render_callback_count}: frames={in_number_frames}")

        if not io_data or in_number_frames == 0:
            return 0

        # io_data is already a POINTER(AudioBufferList)
        out_output = io_data
        out_n_bufs = out_output.contents.mNumberBuffers
        if out_n_bufs == 0:
            return 0

        # Determine frame count from first output buffer
        out_buf0 = _get_buf_ptr(out_output, 0)
        out_ch = out_buf0.mNumberChannels
        if out_ch == 0:
            return 0
        n_frames = min(in_number_frames, out_buf0.mDataByteSize // (4 * out_ch))
        if n_frames == 0:
            return 0

        # Iterate active taps and mix into output
        with _taps_lock:
            active_states = [s for s in _taps.values() if s.active and s.input_au]

        for state in active_states:
            _pull_and_mix(state, out_output, out_n_bufs, n_frames, in_time_stamp)

    except Exception as e:
        if _render_callback_count <= 3:
            logger.debug(f"Render callback exception: {e}")
    return 0


def _pull_and_mix(state: TapState, out_output_ptr, out_n_bufs: int, n_frames: int, timestamp):
    """Pull audio from one tap's input AU and mix into the output.

    Args:
        state: TapState for this PID
        out_output_ptr: POINTER(AudioBufferList) to the output buffer
        out_n_bufs: Number of buffers in output
        n_frames: Number of frames to process
        timestamp: Current timestamp
    """
    try:
        if n_frames > MAX_FRAMES:
            return

        with state._lock:
            vol = 0.0 if state.muted else state.volume

        # Use pre-allocated pull buffer
        abl = state._pull_abl
        if abl is None:
            return

        # Reset buffer sizes
        for i in range(MAX_CHANNELS):
            buf_ptr = ctypes.cast(
                ctypes.addressof(abl.contents.mBuffers) + i * ctypes.sizeof(AudioBuffer),
                ctypes.POINTER(AudioBuffer),
            )
            buf_ptr.contents.mDataByteSize = n_frames * 4

        # Pull from the input AU (bus 1 = input from aggregate)
        action_flags = ctypes.c_uint32(0)
        err = _at.AudioUnitRender(
            state.input_au,
            ctypes.byref(action_flags),
            timestamp,
            1,       # bus 1 = input
            n_frames,
            abl,
        )
        if err != 0:
            # Log first few failures only
            if state._meter_log_count < 5:
                state._meter_log_count += 1
                logger.debug("AudioUnitRender failed: %d (0x%08x) for PID %d", err, err & 0xffffffff, state.pid)
            return

        # Read pulled audio, apply volume, compute metering, mix into output
        sum_sq_l = 0.0
        sum_sq_r = 0.0
        sample_count = 0

        pull_n_bufs = abl.contents.mNumberBuffers
        for i in range(min(pull_n_bufs, out_n_bufs)):
            pull_buf = _get_buf_ptr(abl, i)
            out_buf = _get_buf_ptr(out_output_ptr, i)

            pull_bytes = pull_buf.mDataByteSize
            out_bytes = out_buf.mDataByteSize
            n = min(pull_bytes, out_bytes) // 4
            if n == 0 or not pull_buf.mData or not out_buf.mData:
                continue

            pull_arr = (ctypes.c_float * n).from_address(pull_buf.mData)
            out_arr = (ctypes.c_float * n).from_address(out_buf.mData)

            # Metering (pre-volume, subsample)
            step = max(1, n // 64)
            for j in range(0, n, step):
                s = float(pull_arr[j])
                if i == 0:
                    sum_sq_l += s * s
                else:
                    sum_sq_r += s * s
                sample_count += 1

            # Mix: add volume-scaled tap audio into output
            for j in range(n):
                out_arr[j] = out_arr[j] + pull_arr[j] * vol

        if sample_count > 0:
            left = min(math.sqrt(sum_sq_l / sample_count), 1.0)
            right = min(math.sqrt(sum_sq_r / sample_count), 1.0)
        else:
            left = right = 0.0

        with state._lock:
            state.level_left = left
            state.level_right = right
            if state._meter_log_count < 5 and (left > 0 or right > 0):
                state._meter_log_count += 1
                should_log = True
            else:
                should_log = False

        if should_log:
            logger.info("Tap PID %d: L=%.4f R=%.4f vol=%.2f", state.pid, left, right, vol)

    except Exception:
        pass


def _ensure_output_audio_unit() -> bool:
    """Create and start Default Output AudioUnit (once)."""
    global _output_au, _output_au_render_ref, _output_au_started

    if _output_au_started:
        return True
    if _at is None:
        return False

    try:
        # Try to find an Output AudioUnit (try multiple subtypes)
        comp = None
        for subtype_name, subtype_code in [
            ("DefaultOutput", kAudioUnitSubType_DefaultOutput),
            ("SystemAudio", kAudioUnitSubType_SystemAudio),
            ("HALOutput", kAudioUnitSubType_HALOutput),
        ]:
            desc = AudioComponentDescription(
                componentType=kAudioUnitType_Output,
                componentSubType=subtype_code,
                componentManufacturer=kAudioUnitManufacturer_Apple,
            )
            comp = _at.AudioComponentFindNext(None, ctypes.byref(desc))
            if comp:
                logger.info(f"Found Output AudioUnit: {subtype_name}")
                break

        if not comp:
            logger.debug("Could not find any Output component")
            return False

        # Create instance
        au = AudioUnit_t()
        err = _at.AudioComponentInstanceNew(comp, ctypes.byref(au))
        if err != 0:
            logger.debug("AudioComponentInstanceNew failed for Default Output: %d", err)
            return False

        # Set up render callback
        render_cb = AudioUnitRenderCallback(_output_au_render_callback)
        cb_struct = AURenderCallbackStruct(inProc=render_cb, inProcRefCon=None)
        err = _at.AudioUnitSetProperty(
            au, kAudioUnitProperty_SetRenderCallback,
            kAudioUnitScope_Global, 0,
            ctypes.byref(cb_struct), ctypes.sizeof(AURenderCallbackStruct)
        )
        if err != 0:
            logger.debug("AudioUnitSetProperty SetRenderCallback failed: %d", err)
            _at.AudioComponentInstanceDispose(au)
            return False

        # Initialize
        err = _at.AudioUnitInitialize(au)
        if err != 0:
            logger.debug("AudioUnitInitialize failed: %d", err)
            _at.AudioComponentInstanceDispose(au)
            return False

        # Start
        err = _at.AudioOutputUnitStart(au)
        if err != 0:
            logger.debug("AudioOutputUnitStart failed: %d", err)
            _at.AudioUnitUninitialize(au)
            _at.AudioComponentInstanceDispose(au)
            return False

        _output_au = au
        _output_au_render_ref = render_cb
        _output_au_started = True
        logger.info("Default Output AudioUnit created and started")
        return True

    except Exception:
        logger.debug("Failed to create Default Output AU", exc_info=True)
        return False


# ---------------------------------------------------------------------------
# Per-tap input AudioUnit setup
# ---------------------------------------------------------------------------


def _create_input_au(aggregate_id: int) -> ctypes.c_void_p | None:
    """Create a HAL Output AudioUnit on the aggregate for input-only pulling."""
    if _at is None:
        return None

    desc = AudioComponentDescription(
        componentType=kAudioUnitType_Output,
        componentSubType=kAudioUnitSubType_HALOutput,
        componentManufacturer=kAudioUnitManufacturer_Apple,
    )
    comp = _at.AudioComponentFindNext(None, ctypes.byref(desc))
    if not comp:
        logger.debug("Could not find HAL Output component")
        return None

    au = AudioUnit_t()
    err = _at.AudioComponentInstanceNew(comp, ctypes.byref(au))
    if err != 0:
        logger.debug("AudioComponentInstanceNew failed: %d", err)
        return None

    # Enable input on bus 1
    enable = ctypes.c_uint32(1)
    err = _at.AudioUnitSetProperty(
        au, kAudioOutputUnitProperty_EnableIO,
        kAudioUnitScope_Input, 1,
        ctypes.byref(enable), ctypes.sizeof(enable),
    )
    if err != 0:
        logger.debug("Enable input failed: %d", err)
        _at.AudioComponentInstanceDispose(au)
        return None

    # Disable output on bus 0 (we only pull, don't play through aggregate)
    disable = ctypes.c_uint32(0)
    err = _at.AudioUnitSetProperty(
        au, kAudioOutputUnitProperty_EnableIO,
        kAudioUnitScope_Output, 0,
        ctypes.byref(disable), ctypes.sizeof(disable),
    )
    if err != 0:
        logger.debug("Disable output failed: %d", err)
        _at.AudioComponentInstanceDispose(au)
        return None

    # Set device
    dev_id = ctypes.c_uint32(aggregate_id)
    err = _at.AudioUnitSetProperty(
        au, kAudioOutputUnitProperty_CurrentDevice,
        kAudioUnitScope_Global, 0,
        ctypes.byref(dev_id), ctypes.sizeof(dev_id),
    )
    if err != 0:
        logger.debug("Set device failed: %d", err)
        _at.AudioComponentInstanceDispose(au)
        return None

    # Get input format
    asbd = AudioStreamBasicDescription()
    size = ctypes.c_uint32(ctypes.sizeof(asbd))
    _at.AudioUnitGetProperty(
        au, kAudioUnitProperty_StreamFormat,
        kAudioUnitScope_Input, 1,
        ctypes.byref(asbd), ctypes.byref(size),
    )
    logger.info("Input AU format: %.0f Hz, %d ch, flags=0x%x",
                asbd.mSampleRate, asbd.mChannelsPerFrame, asbd.mFormatFlags)

    # Initialize
    err = _at.AudioUnitInitialize(au)
    if err != 0:
        logger.debug("AudioUnitInitialize failed: %d", err)
        _at.AudioComponentInstanceDispose(au)
        return None

    # Start the unit so its input side is active
    err = _at.AudioOutputUnitStart(au)
    if err != 0:
        logger.debug("AudioOutputUnitStart (input AU) failed: %d", err)
        _at.AudioUnitUninitialize(au)
        _at.AudioComponentInstanceDispose(au)
        return None

    logger.info("Input AU started for aggregate %d", aggregate_id)
    return au


def _alloc_pull_buffer(state: TapState) -> None:
    """Pre-allocate a 2-buffer AudioBufferList for pulling."""
    # Allocate raw memory: AudioBufferList header + 2 AudioBuffers
    abl_size = ctypes.sizeof(ctypes.c_uint32) + MAX_CHANNELS * ctypes.sizeof(AudioBuffer)
    # Use a fixed-size struct for 2 buffers
    class ABL2(ctypes.Structure):
        _fields_ = [
            ("mNumberBuffers", ctypes.c_uint32),
            ("mBuffers", AudioBuffer * MAX_CHANNELS),
        ]

    abl = ABL2()
    abl.mNumberBuffers = MAX_CHANNELS

    bufs = []
    for i in range(MAX_CHANNELS):
        data = (ctypes.c_float * MAX_FRAMES)()
        bufs.append(data)
        abl.mBuffers[i].mNumberChannels = 1
        abl.mBuffers[i].mDataByteSize = MAX_FRAMES * 4
        abl.mBuffers[i].mData = ctypes.cast(data, ctypes.c_void_p)

    state._pull_buf_data = bufs  # prevent GC
    state._pull_abl = ctypes.cast(ctypes.pointer(abl), ctypes.POINTER(AudioBufferList))
    # Also prevent the ABL2 from being GCed
    state._pull_abl._abl2_ref = abl


def _destroy_input_au(au: ctypes.c_void_p) -> None:
    if _at is None or not au:
        return
    try:
        _at.AudioOutputUnitStop(au)
    except Exception:
        pass
    try:
        _at.AudioUnitUninitialize(au)
    except Exception:
        pass
    try:
        _at.AudioComponentInstanceDispose(au)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _pid_to_audio_object_id(pid: int) -> int | None:
    from finetune_tui.audio.apps import _get_audio_process_ids, _get_process_pid
    for proc_obj in _get_audio_process_ids():
        if _get_process_pid(proc_obj) == pid:
            return proc_obj
    return None


def _get_default_output_device_for_input() -> int:
    """Get device ID to use for input AU when aggregate device isn't available."""
    from finetune_tui.audio.devices import get_default_output_device_id
    return get_default_output_device_id()


def _get_output_device_uid() -> str:
    """Get output device UID for aggregate device.

    Prefers built-in speaker for better aggregate device compatibility.
    Falls back to default output device if no speaker found.
    """
    from finetune_tui.audio.devices import list_output_devices, get_default_output_device

    devices = list_output_devices()

    # Try built-in speaker first
    for dev in devices:
        if dev.uid == "BuiltInSpeakerDevice":
            logger.info("Using BuiltInSpeakerDevice for aggregate (more compatible than virtual devices)")
            return dev.uid

    # Fallback to default
    default_dev = get_default_output_device()
    if default_dev:
        logger.info(f"No built-in speaker found, using default: {default_dev.uid}")
        return default_dev.uid

    return ""


def _get_tap_uid(tap_id: int) -> str:
    from finetune_tui.audio import core_audio as ca
    try:
        uid = ca.get_cfstring_property(tap_id, _kAudioTapPropertyUID)
        if uid:
            return uid
    except OSError:
        pass
    return ""


def _create_aggregate_device(tap_id: int, output_uid: str, pid: int) -> int:
    if not _HAS_TAP_API:
        return 0
    tap_uid = _get_tap_uid(tap_id)
    if not tap_uid:
        return 0
    try:
        from Foundation import NSMutableArray, NSMutableDictionary, NSNumber

        desc = NSMutableDictionary.dictionary()
        desc["uid"] = f"com.finetune.tap.{pid}"
        desc["name"] = f"FineTune Tap {pid}"
        # NOTE: Removed "private" flag - trying to fix aggregate device creation failure

        sub_devices = NSMutableArray.array()
        sub_dev = NSMutableDictionary.dictionary()
        sub_dev["uid"] = output_uid
        sub_devices.addObject_(sub_dev)
        desc["subdevices"] = sub_devices
        desc["master"] = output_uid

        tap_list = NSMutableArray.array()
        tap_entry = NSMutableDictionary.dictionary()
        tap_entry["uid"] = tap_uid
        tap_list.addObject_(tap_entry)
        desc["taps"] = tap_list
        desc["tapautostart"] = NSNumber.numberWithBool_(True)

        err, agg_id = AudioHardwareCreateAggregateDevice(desc, None)
        if err != 0:
            logger.debug("AudioHardwareCreateAggregateDevice failed: %d (0x%08x)", err, err & 0xffffffff)
            return 0
        logger.info("Created aggregate device %d for PID %d", agg_id, pid)
        return agg_id
    except Exception as e:
        logger.debug(f"Failed to create aggregate device: {e}", exc_info=True)
        return 0


# ---------------------------------------------------------------------------
# Tap lifecycle
# ---------------------------------------------------------------------------


def _create_tap_for_pid(pid: int) -> TapState:
    from finetune_tui.audio.apps import get_app_volume, get_app_mute

    state = TapState(pid=pid, volume=get_app_volume(pid), muted=get_app_mute(pid))

    if check_audio_capture_permission() != PermissionStatus.GRANTED:
        return state
    if not _HAS_TAP_API:
        return state

    try:
        audio_obj_id = _pid_to_audio_object_id(pid)
        if audio_obj_id is None:
            return state

        tap_desc = CATapDescription.alloc().initStereoMixdownOfProcessesIDs_([audio_obj_id])
        if tap_desc is None:
            return state

        # Mute original — we re-inject via the output IO proc
        tap_desc.setMuteBehavior_(1)

        err, tap_obj_id = AudioHardwareCreateProcessTap(tap_desc, None)
        if err != 0:
            logger.debug("CreateProcessTap failed (%d) for PID %d", err, pid)
            return state
        state.tap_id = tap_obj_id
        logger.info("Process tap %d for PID %d", state.tap_id, pid)

        output_uid = _get_output_device_uid()
        if not output_uid:
            _cleanup_tap_state(state)
            return TapState(pid=pid)

        # Try to create an aggregate device (for compatibility), but don't fail if it doesn't work
        state.aggregate_id = _create_aggregate_device(state.tap_id, output_uid, pid)
        logger.info(f"Aggregate device attempt: {'succeeded (ID %d)' % state.aggregate_id if state.aggregate_id else 'failed, will try without'}")

        # Ensure the global Default Output AudioUnit is running
        if not _ensure_output_audio_unit():
            logger.debug("Could not start Default Output AudioUnit")
            _cleanup_tap_state(state)
            return TapState(pid=pid)

        # Create input-only AudioUnit (on aggregate if available, else on default output)
        input_device_id = state.aggregate_id if state.aggregate_id else _get_default_output_device_for_input()
        au = _create_input_au(input_device_id)
        if au is None:
            _cleanup_tap_state(state)
            return TapState(pid=pid)
        state.input_au = au

        # Pre-allocate pull buffer
        _alloc_pull_buffer(state)

        state.active = True
        logger.info("Pipeline active for PID %d (tap=%d agg=%d)", pid, state.tap_id, state.aggregate_id)

    except Exception:
        logger.debug("Tap creation failed for PID %d", pid, exc_info=True)
        _cleanup_tap_state(state)
        state = TapState(pid=pid)

    return state


def _cleanup_tap_state(state: TapState) -> None:
    state.active = False

    if state.input_au:
        _destroy_input_au(state.input_au)
        state.input_au = ctypes.c_void_p()

    if state.aggregate_id and _HAS_TAP_API:
        try:
            AudioHardwareDestroyAggregateDevice(state.aggregate_id)
        except Exception:
            pass
        state.aggregate_id = 0

    if state.tap_id and _HAS_TAP_API:
        try:
            AudioHardwareDestroyProcessTap(state.tap_id)
        except Exception:
            pass
        state.tap_id = 0


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def ensure_tap(pid: int) -> TapState:
    with _taps_lock:
        if pid not in _taps:
            _taps[pid] = _create_tap_for_pid(pid)
        return _taps[pid]


def get_existing_tap(pid: int) -> TapState | None:
    with _taps_lock:
        return _taps.get(pid)


def remove_tap(pid: int) -> None:
    with _taps_lock:
        state = _taps.pop(pid, None)
    if state is not None:
        _cleanup_tap_state(state)
        logger.info("Removed tap for PID %d", pid)


def get_tap_levels(pid: int) -> tuple[float, float]:
    with _taps_lock:
        state = _taps.get(pid)
    if state is None:
        return (0.0, 0.0)
    with state._lock:
        return (state.level_left, state.level_right)


def set_tap_levels(pid: int, left: float, right: float) -> None:
    with _taps_lock:
        state = _taps.get(pid)
    if state is None:
        return
    with state._lock:
        state.level_left = left
        state.level_right = right


def update_tap_volume(pid: int, volume: float, muted: bool) -> None:
    with _taps_lock:
        state = _taps.get(pid)
    if state is None:
        return
    with state._lock:
        state.volume = volume
        state.muted = muted


def get_all_taps() -> dict[int, TapState]:
    with _taps_lock:
        return dict(_taps)


def cleanup_all_taps() -> None:
    global _output_au, _output_au_render_ref, _output_au_started

    with _taps_lock:
        pids = list(_taps.keys())
    for pid in pids:
        remove_tap(pid)

    # Stop the Default Output AudioUnit
    if _output_au_started and _at is not None:
        try:
            _at.AudioOutputUnitStop(_output_au)
            _at.AudioUnitUninitialize(_output_au)
            _at.AudioComponentInstanceDispose(_output_au)
        except Exception:
            pass
        _output_au = ctypes.c_void_p()
        _output_au_render_ref = None
        _output_au_started = False
