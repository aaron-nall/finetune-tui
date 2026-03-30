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
# libdispatch (GCD) via ctypes — for dedicated audio pull timer
# ---------------------------------------------------------------------------

_dispatch = ctypes.cdll.LoadLibrary("/usr/lib/libSystem.B.dylib") if _ca else None

DispatchFunction = ctypes.CFUNCTYPE(None, ctypes.c_void_p)

_DISPATCH_SOURCE_TYPE_TIMER: int = 0  # address of timer source type struct

if _dispatch is not None:
    # Get address of _dispatch_source_type_timer symbol
    class _opaque(ctypes.Structure):
        _fields_ = [("_d", ctypes.c_byte)]
    _timer_sym = _opaque.in_dll(_dispatch, "_dispatch_source_type_timer")
    _DISPATCH_SOURCE_TYPE_TIMER = ctypes.addressof(_timer_sym)

    _dispatch.dispatch_queue_create.restype = ctypes.c_void_p
    _dispatch.dispatch_queue_create.argtypes = [ctypes.c_char_p, ctypes.c_void_p]
    _dispatch.dispatch_source_create.restype = ctypes.c_void_p
    _dispatch.dispatch_source_create.argtypes = [
        ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p,
    ]
    _dispatch.dispatch_source_set_timer.restype = None
    _dispatch.dispatch_source_set_timer.argtypes = [
        ctypes.c_void_p, ctypes.c_uint64, ctypes.c_uint64, ctypes.c_uint64,
    ]
    _dispatch.dispatch_source_set_event_handler_f.restype = None
    _dispatch.dispatch_source_set_event_handler_f.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _dispatch.dispatch_set_context.restype = None
    _dispatch.dispatch_set_context.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _dispatch.dispatch_resume.restype = None
    _dispatch.dispatch_resume.argtypes = [ctypes.c_void_p]
    _dispatch.dispatch_source_cancel.restype = None
    _dispatch.dispatch_source_cancel.argtypes = [ctypes.c_void_p]
    _dispatch.dispatch_release.restype = None
    _dispatch.dispatch_release.argtypes = [ctypes.c_void_p]
    _dispatch.mach_absolute_time.restype = ctypes.c_uint64
    _dispatch.mach_absolute_time.argtypes = []

_NSEC_PER_MSEC = 1_000_000

# ---------------------------------------------------------------------------
# C DSP helper (fast deinterleave + volume scaling for real-time callbacks)
# ---------------------------------------------------------------------------

_dsp = None
try:
    import pathlib
    _dsp_path = pathlib.Path(__file__).parent / "dsp_helpers.dylib"
    if _dsp_path.exists():
        _dsp = ctypes.cdll.LoadLibrary(str(_dsp_path))
        # Volume/mute control (called from Python)
        _dsp.set_volume.restype = None
        _dsp.set_volume.argtypes = [ctypes.c_float]
        _dsp.set_muted.restype = None
        _dsp.set_muted.argtypes = [ctypes.c_int]
        _dsp.get_meter_l.restype = ctypes.c_float
        _dsp.get_meter_l.argtypes = []
        _dsp.get_meter_r.restype = ctypes.c_float
        _dsp.get_meter_r.argtypes = []
        # C function pointers for real-time callbacks
        _dsp.get_blackhole_io_proc.restype = ctypes.c_void_p
        _dsp.get_blackhole_io_proc.argtypes = []
        _dsp.get_speaker_render.restype = ctypes.c_void_p
        _dsp.get_speaker_render.argtypes = []
        # Legacy helpers
        _dsp.deinterleave_scale.restype = None
        _dsp.deinterleave_scale.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
            ctypes.c_int, ctypes.c_float,
        ]
        _dsp.scale_buffer.restype = None
        _dsp.scale_buffer.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_float]
        _dsp.metering_interleaved.restype = None
        _dsp.metering_interleaved.argtypes = [
            ctypes.c_void_p, ctypes.c_int,
            ctypes.POINTER(ctypes.c_float), ctypes.POINTER(ctypes.c_float),
        ]
        logger.debug("Loaded dsp_helpers.dylib with C audio pipeline")
except Exception as e:
    logger.debug("dsp_helpers.dylib not available: %s", e)
_DISPATCH_PULL_INTERVAL_MS = 5
_DISPATCH_PULL_FRAMES = 256

# ---------------------------------------------------------------------------
# Lock-free-ish stereo ring buffer
# ---------------------------------------------------------------------------


class SampleRingBuffer:
    """Ring buffer for stereo float32 samples (non-interleaved L/R).

    Used for per-app metering.
    """

    CAPACITY = 32768

    def __init__(self) -> None:
        self._buf_l = (ctypes.c_float * self.CAPACITY)()
        self._buf_r = (ctypes.c_float * self.CAPACITY)()
        self._write_pos: int = 0
        self._read_pos: int = 0

    @property
    def available(self) -> int:
        return self._write_pos - self._read_pos

    def write(self, left_arr, right_arr, n_frames: int) -> None:
        cap = self.CAPACITY
        wp = self._write_pos % cap
        if self._write_pos + n_frames - self._read_pos > cap:
            self._read_pos = self._write_pos + n_frames - cap
        first = min(n_frames, cap - wp)
        for i in range(first):
            self._buf_l[wp + i] = left_arr[i]
            self._buf_r[wp + i] = right_arr[i]
        if first < n_frames:
            for i in range(n_frames - first):
                self._buf_l[i] = left_arr[first + i]
                self._buf_r[i] = right_arr[first + i]
        self._write_pos += n_frames

    def read_mix_into(self, out_l_ptr: int, out_r_ptr: int,
                      n_frames: int, volume: float) -> tuple[int, float, float]:
        avail = self.available
        to_read = min(n_frames, avail)
        if to_read == 0:
            return 0, 0.0, 0.0
        cap = self.CAPACITY
        rp = self._read_pos % cap
        out_l = (ctypes.c_float * n_frames).from_address(out_l_ptr)
        out_r = (ctypes.c_float * n_frames).from_address(out_r_ptr)
        sum_sq_l = sum_sq_r = 0.0
        step = max(1, to_read // 64)
        for i in range(to_read):
            idx = (rp + i) % cap
            sl = float(self._buf_l[idx])
            sr = float(self._buf_r[idx])
            out_l[i] = out_l[i] + sl * volume
            out_r[i] = out_r[i] + sr * volume
            if i % step == 0:
                sum_sq_l += sl * sl
                sum_sq_r += sr * sr
        self._read_pos += to_read
        meter_n = (to_read + step - 1) // step
        if meter_n > 0:
            rms_l = math.sqrt(sum_sq_l / meter_n)
            rms_r = math.sqrt(sum_sq_r / meter_n)
        else:
            rms_l = rms_r = 0.0
        return to_read, min(rms_l, 1.0), min(rms_r, 1.0)


class RawRingBuffer:
    """Fast ring buffer for raw interleaved float32 audio.

    Uses ctypes.memmove for bulk copies — avoids per-sample Python loops
    in real-time audio callbacks.
    """

    CAPACITY = 65536  # float samples (32768 stereo frames at 2ch)

    def __init__(self) -> None:
        self._buf = (ctypes.c_float * self.CAPACITY)()
        self._buf_addr = ctypes.addressof(self._buf)
        self._write_pos: int = 0
        self._read_pos: int = 0

    @property
    def available(self) -> int:
        return self._write_pos - self._read_pos

    def write_raw(self, src_ptr: int, n_samples: int) -> None:
        """Bulk-copy n_samples floats from src_ptr into the buffer."""
        cap = self.CAPACITY
        if self._write_pos + n_samples - self._read_pos > cap:
            self._read_pos = self._write_pos + n_samples - cap
        wp = self._write_pos % cap
        first = min(n_samples, cap - wp)
        ctypes.memmove(self._buf_addr + wp * 4, src_ptr, first * 4)
        if first < n_samples:
            ctypes.memmove(self._buf_addr, src_ptr + first * 4, (n_samples - first) * 4)
        self._write_pos += n_samples

    def read_into(self, dst_ptr: int, n_samples: int, volume: float = 1.0) -> int:
        """Read up to n_samples into dst_ptr, scaled by volume. Returns actual count."""
        avail = self.available
        to_read = min(n_samples, avail)
        if to_read == 0:
            return 0
        cap = self.CAPACITY
        rp = self._read_pos % cap
        if volume == 1.0:
            # Bulk memmove — no per-sample loop
            first = min(to_read, cap - rp)
            ctypes.memmove(dst_ptr, self._buf_addr + rp * 4, first * 4)
            if first < to_read:
                ctypes.memmove(dst_ptr + first * 4, self._buf_addr, (to_read - first) * 4)
        elif volume == 0.0:
            ctypes.memset(dst_ptr, 0, to_read * 4)
        else:
            # Per-sample scale (only path that needs a Python loop)
            dst = (ctypes.c_float * to_read).from_address(dst_ptr)
            buf = self._buf
            for j in range(to_read):
                dst[j] = buf[(rp + j) % cap] * volume
        self._read_pos += to_read
        return to_read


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
    # Ring buffer (filled by aggregate IO proc, read by render callback)
    _ring_buffer: SampleRingBuffer | None = None
    _io_proc_id: Any = None  # AudioDeviceIOProcID for aggregate device
    _original_default_device: int = 0  # saved default output to restore on cleanup
    # Dispatch timer (kept as fallback infrastructure)
    _dispatch_source: ctypes.c_void_p = field(default_factory=lambda: ctypes.c_void_p())
    _dispatch_queue: ctypes.c_void_p = field(default_factory=lambda: ctypes.c_void_p())


_taps: dict[int, TapState] = {}
_taps_lock = threading.Lock()

# ---------------------------------------------------------------------------
# Global audio infrastructure
#
# Architecture:  App audio → BlackHole (default output) → IO proc captures
#                → per-app ring buffers → Speaker AU render callback
#                → real speakers
# ---------------------------------------------------------------------------

_BLACKHOLE_UID = "BlackHole2ch_UID"
_BLACKHOLE_DEVICE_ID: int = 0

# BlackHole capture side
_bh_io_proc_id: Any = None
_bh_io_proc_cb_ref: Any = None
_bh_started: bool = False

# Speaker playback side
_speaker_au: ctypes.c_void_p = ctypes.c_void_p()
_speaker_au_render_ref: Any = None
_speaker_au_started: bool = False

# Saved original default output (restored on cleanup)
_original_default_device: int = 0

# Legacy output AU (kept for reference but unused in BlackHole architecture)
_output_au: ctypes.c_void_p = ctypes.c_void_p()
_output_au_render_ref: Any = None
_output_au_started: bool = False


def _get_buf_ptr(abl: ctypes.POINTER(AudioBufferList), idx: int) -> AudioBuffer:
    return ctypes.cast(
        ctypes.addressof(abl.contents.mBuffers) + idx * ctypes.sizeof(AudioBuffer),
        ctypes.POINTER(AudioBuffer),
    ).contents


# ---------------------------------------------------------------------------
# Dispatch-based audio pull (dedicated thread → ring buffer)
# ---------------------------------------------------------------------------

_pull_log_counts: dict[int, int] = {}


def _dispatch_pull_handler_impl(context):
    """Dispatch timer handler: pull audio from input AU into ring buffer."""
    pid = context or 0
    try:
        with _taps_lock:
            state = _taps.get(pid)
        if state is None or not state.active or not state.input_au:
            return

        abl = state._pull_abl
        ring = state._ring_buffer
        if abl is None or ring is None:
            return

        n_frames = _DISPATCH_PULL_FRAMES
        for i in range(MAX_CHANNELS):
            buf_ptr = ctypes.cast(
                ctypes.addressof(abl.contents.mBuffers) + i * ctypes.sizeof(AudioBuffer),
                ctypes.POINTER(AudioBuffer),
            )
            buf_ptr.contents.mDataByteSize = n_frames * 4

        ts = AudioTimeStamp()
        ts.mHostTime = _dispatch.mach_absolute_time()
        ts.mFlags = 2  # kAudioTimeStampHostTimeValid

        action_flags = ctypes.c_uint32(0)
        err = _at.AudioUnitRender(
            state.input_au,
            ctypes.byref(action_flags),
            ctypes.byref(ts),
            1,       # bus 1 = input
            n_frames,
            abl,
        )

        log_count = _pull_log_counts.get(pid, 0)
        _pull_log_counts[pid] = log_count + 1

        if err != 0:
            if log_count < 5:
                logger.debug("Dispatch pull render err: %d (0x%08x) PID %d",
                             err, err & 0xffffffff, pid)
            return

        if log_count < 3:
            logger.debug("Dispatch pull OK #%d PID %d (%d frames)",
                         log_count + 1, pid, n_frames)

        # Copy pulled audio into ring buffer
        n_bufs = abl.contents.mNumberBuffers
        if n_bufs >= 2:
            buf_l = _get_buf_ptr(abl, 0)
            buf_r = _get_buf_ptr(abl, 1)
            if buf_l.mData and buf_r.mData:
                left = (ctypes.c_float * n_frames).from_address(buf_l.mData)
                right = (ctypes.c_float * n_frames).from_address(buf_r.mData)
                ring.write(left, right, n_frames)
        elif n_bufs >= 1:
            buf = _get_buf_ptr(abl, 0)
            if buf.mData:
                mono = (ctypes.c_float * n_frames).from_address(buf.mData)
                ring.write(mono, mono, n_frames)
    except Exception as e:
        lc = _pull_log_counts.get(pid, 0)
        if lc < 3:
            logger.debug("Dispatch pull exception PID %d: %s", pid, e)


# C-callable callback — shared by all taps (PID passed via dispatch context)
_dispatch_pull_cb = DispatchFunction(_dispatch_pull_handler_impl) if _dispatch else None


def _start_dispatch_pull_timer(state: TapState) -> bool:
    """Create and start a GCD timer to pull audio for this tap."""
    if _dispatch is None or _dispatch_pull_cb is None:
        return False

    label = f"com.finetune.pull.{state.pid}".encode()
    queue = _dispatch.dispatch_queue_create(label, None)
    if not queue:
        return False

    source = _dispatch.dispatch_source_create(
        ctypes.c_void_p(_DISPATCH_SOURCE_TYPE_TIMER), 0, 0, queue,
    )
    if not source:
        _dispatch.dispatch_release(queue)
        return False

    interval_ns = _DISPATCH_PULL_INTERVAL_MS * _NSEC_PER_MSEC
    leeway_ns = 1 * _NSEC_PER_MSEC
    _dispatch.dispatch_source_set_timer(source, 0, interval_ns, leeway_ns)
    _dispatch.dispatch_set_context(source, ctypes.c_void_p(state.pid))
    _dispatch.dispatch_source_set_event_handler_f(source, _dispatch_pull_cb)
    _dispatch.dispatch_resume(source)

    state._dispatch_source = ctypes.c_void_p(source)
    state._dispatch_queue = ctypes.c_void_p(queue)
    logger.info("Started dispatch pull timer for PID %d (every %d ms)",
                state.pid, _DISPATCH_PULL_INTERVAL_MS)
    return True


def _stop_dispatch_pull_timer(state: TapState) -> None:
    """Cancel and release dispatch timer for this tap."""
    if _dispatch is None:
        return
    src = state._dispatch_source
    q = state._dispatch_queue
    if src and src.value:
        try:
            _dispatch.dispatch_source_cancel(src)
            _dispatch.dispatch_release(src)
        except Exception:
            pass
        state._dispatch_source = ctypes.c_void_p()
    if q and q.value:
        try:
            _dispatch.dispatch_release(q)
        except Exception:
            pass
        state._dispatch_queue = ctypes.c_void_p()
    _pull_log_counts.pop(state.pid, None)


# ---------------------------------------------------------------------------
# Aggregate device IO proc (preferred approach — tap audio in inInputData)
# ---------------------------------------------------------------------------

_io_proc_log_counts: dict[int, int] = {}


def _aggregate_io_proc_impl(device_id, in_now, in_input_data, in_input_time,
                            out_output_data, in_output_time, client_data):
    """IO proc on aggregate device.

    - Reads tap audio from inInputData
    - Writes to ring buffer (for VU metering)
    - Writes volume-adjusted audio to outOutputData (for playback)
    """
    pid = client_data or 0
    try:
        log_count = _io_proc_log_counts.get(pid, 0)
        _io_proc_log_counts[pid] = log_count + 1

        with _taps_lock:
            state = _taps.get(pid)
        if state is None or not state.active:
            return 0

        ring = state._ring_buffer
        with state._lock:
            vol = 0.0 if state.muted else state.volume

        # --- Locate source (input) audio ---
        source_abl = None
        if log_count < 5:
            for label, abl in [("input", in_input_data), ("output", out_output_data)]:
                if not abl:
                    logger.debug("  %s: NULL", label)
                    continue
                n = abl.contents.mNumberBuffers
                if n > 0:
                    b = _get_buf_ptr(abl, 0)
                    logger.debug("  %s: %d bufs, buf0=%dch %dB data=%s",
                                 label, n, b.mNumberChannels, b.mDataByteSize,
                                 "yes" if b.mData else "no")
                    if b.mData and b.mDataByteSize > 0:
                        ch = max(b.mNumberChannels, 1)
                        nf = b.mDataByteSize // (4 * ch)
                        arr = (ctypes.c_float * min(nf * ch, 512)).from_address(b.mData)
                        peak = max(abs(float(arr[j])) for j in range(min(len(arr), 256)))
                        logger.debug("    peak=%.6f", peak)
                else:
                    logger.debug("  %s: 0 bufs", label)

        for side_abl in (in_input_data, out_output_data):
            if not side_abl:
                continue
            n = side_abl.contents.mNumberBuffers
            if n == 0:
                continue
            b = _get_buf_ptr(side_abl, 0)
            if b.mDataByteSize > 0 and b.mData:
                source_abl = side_abl
                break

        if source_abl is None:
            return 0

        buf0 = _get_buf_ptr(source_abl, 0)
        ch0 = max(buf0.mNumberChannels, 1)
        n_frames = buf0.mDataByteSize // (4 * ch0)
        if n_frames == 0 or not buf0.mData:
            return 0

        # --- Extract L/R from source ---
        if source_abl.contents.mNumberBuffers >= 2 and ch0 == 1:
            buf1 = _get_buf_ptr(source_abl, 1)
            if not buf1.mData:
                return 0
            src_l = (ctypes.c_float * n_frames).from_address(buf0.mData)
            src_r = (ctypes.c_float * n_frames).from_address(buf1.mData)
        elif ch0 >= 2:
            # Interleaved — deinterleave first two channels
            interleaved = (ctypes.c_float * (n_frames * ch0)).from_address(buf0.mData)
            src_l = (ctypes.c_float * n_frames)()
            src_r = (ctypes.c_float * n_frames)()
            for j in range(n_frames):
                src_l[j] = interleaved[j * ch0]
                src_r[j] = interleaved[j * ch0 + 1]
        else:
            src_l = (ctypes.c_float * n_frames).from_address(buf0.mData)
            src_r = src_l

        # --- Write to ring buffer (for metering) ---
        if ring is not None:
            ring.write(src_l, src_r, n_frames)

        # --- Compute metering ---
        sum_sq_l = 0.0
        sum_sq_r = 0.0
        step = max(1, n_frames // 64)
        meter_n = 0
        for j in range(0, n_frames, step):
            sl = float(src_l[j])
            sr = float(src_r[j])
            sum_sq_l += sl * sl
            sum_sq_r += sr * sr
            meter_n += 1

        if meter_n > 0:
            rms_l = min(math.sqrt(sum_sq_l / meter_n), 1.0)
            rms_r = min(math.sqrt(sum_sq_r / meter_n), 1.0)
        else:
            rms_l = rms_r = 0.0

        with state._lock:
            state.level_left = rms_l
            state.level_right = rms_r
            if state._meter_log_count < 5 and (rms_l > 0 or rms_r > 0):
                state._meter_log_count += 1
                should_log = True
            else:
                should_log = False

        if should_log:
            logger.info("Tap PID %d: L=%.4f R=%.4f vol=%.2f",
                        state.pid, rms_l, rms_r, vol)

        # Write volume-adjusted tap audio to the output buffer.
        # This is safe because the aggregate is the default output device:
        #   - output buffer = system mix (minus muted process)
        #   - input buffer  = tap audio (muted process only)
        # We re-inject the tap audio at the desired volume.
        if out_output_data and vol > 0.0:
            out_n = out_output_data.contents.mNumberBuffers
            if out_n > 0:
                out_buf0 = _get_buf_ptr(out_output_data, 0)
                out_ch = max(out_buf0.mNumberChannels, 1)
                out_frames = out_buf0.mDataByteSize // (4 * out_ch)
                mix_frames = min(n_frames, out_frames)
                if out_buf0.mData and mix_frames > 0:
                    if out_n >= 2 and out_ch == 1:
                        out_l = (ctypes.c_float * out_frames).from_address(out_buf0.mData)
                        out_buf1 = _get_buf_ptr(out_output_data, 1)
                        out_r = (ctypes.c_float * out_frames).from_address(
                            out_buf1.mData) if out_buf1.mData else out_l
                        for j in range(mix_frames):
                            out_l[j] = out_l[j] + src_l[j] * vol
                            out_r[j] = out_r[j] + src_r[j] * vol
                    elif out_ch >= 2:
                        out_arr = (ctypes.c_float * (out_frames * out_ch)).from_address(
                            out_buf0.mData)
                        for j in range(mix_frames):
                            out_arr[j * out_ch] = out_arr[j * out_ch] + src_l[j] * vol
                            out_arr[j * out_ch + 1] = out_arr[j * out_ch + 1] + src_r[j] * vol
                    else:
                        out_mono = (ctypes.c_float * out_frames).from_address(out_buf0.mData)
                        for j in range(mix_frames):
                            out_mono[j] = out_mono[j] + (src_l[j] + src_r[j]) * 0.5 * vol

        if log_count < 3:
            logger.debug("IO proc: %d frames, vol=%.2f, L=%.4f R=%.4f",
                         n_frames, vol, rms_l, rms_r)

    except Exception as e:
        lc = _io_proc_log_counts.get(pid, 0)
        if lc < 3:
            logger.debug("IO proc exception PID %d: %s", pid, e)
    return 0


# C-callable IO proc callback — shared by all taps
_aggregate_io_proc_cb = AudioDeviceIOProc(_aggregate_io_proc_impl)


def _log_device_stream_config(device_id: int, label: str) -> None:
    """Log the stream configuration (channel counts) of a device."""
    if _ca is None:
        return
    from finetune_tui.audio import core_audio as ca
    for scope_name, scope_val in [("input", 0x696e7074), ("output", 0x6f757470)]:
        try:
            addr = ca.AudioObjectPropertyAddress(
                mSelector=0x73636667,  # kAudioDevicePropertyStreamConfiguration
                mScope=scope_val,
                mElement=0,
            )
            size = ctypes.c_uint32(0)
            err = _ca.AudioObjectGetPropertyDataSize(
                device_id, ctypes.byref(addr), 0, None, ctypes.byref(size),
            )
            if err != 0 or size.value == 0:
                logger.debug("  %s %s: no stream config (err=%d)", label, scope_name, err)
                continue
            buf = (ctypes.c_byte * size.value)()
            err = _ca.AudioObjectGetPropertyData(
                device_id, ctypes.byref(addr), 0, None,
                ctypes.byref(size), buf,
            )
            if err != 0:
                logger.debug("  %s %s: get failed (%d)", label, scope_name, err)
                continue
            abl = ctypes.cast(buf, ctypes.POINTER(AudioBufferList))
            n_bufs = abl.contents.mNumberBuffers
            total_ch = 0
            for i in range(n_bufs):
                b = _get_buf_ptr(abl, i)
                total_ch += b.mNumberChannels
            logger.info("  %s %s: %d buffers, %d total channels",
                        label, scope_name, n_bufs, total_ch)
        except Exception as e:
            logger.debug("  %s %s config error: %s", label, scope_name, e)


def _start_aggregate_io_proc(state: TapState) -> bool:
    """Install IO proc on aggregate device and start it."""
    if _ca is None or not state.aggregate_id:
        return False

    _log_device_stream_config(state.aggregate_id, f"Aggregate({state.aggregate_id})")

    io_proc_id = AudioDeviceIOProcID()
    err = _ca.AudioDeviceCreateIOProcID(
        state.aggregate_id,
        _aggregate_io_proc_cb,
        ctypes.c_void_p(state.pid),
        ctypes.byref(io_proc_id),
    )
    if err != 0:
        logger.debug("AudioDeviceCreateIOProcID on aggregate failed: %d (0x%08x)",
                      err, err & 0xffffffff)
        return False

    err = _ca.AudioDeviceStart(state.aggregate_id, io_proc_id)
    if err != 0:
        logger.debug("AudioDeviceStart on aggregate failed: %d (0x%08x)",
                      err, err & 0xffffffff)
        _ca.AudioDeviceDestroyIOProcID(state.aggregate_id, io_proc_id)
        return False

    state._io_proc_id = io_proc_id
    logger.info("Started aggregate IO proc for PID %d (device %d)",
                state.pid, state.aggregate_id)
    return True


def _stop_aggregate_io_proc(state: TapState) -> None:
    """Stop and remove IO proc from aggregate device."""
    if _ca is None:
        return
    io_proc = state._io_proc_id
    if io_proc and state.aggregate_id:
        try:
            _ca.AudioDeviceStop(state.aggregate_id, io_proc)
        except Exception:
            pass
        try:
            _ca.AudioDeviceDestroyIOProcID(state.aggregate_id, io_proc)
        except Exception:
            pass
        state._io_proc_id = None
    _io_proc_log_counts.pop(state.pid, None)


# ---------------------------------------------------------------------------
# BlackHole IO proc — captures all audio sent to BlackHole (default output)
# and writes to a global ring buffer.  Per-app taps are handled separately
# for isolation; without taps this captures the full system mix.
# ---------------------------------------------------------------------------

_global_ring = RawRingBuffer()  # full system mix from BlackHole (interleaved)


def _blackhole_io_proc_impl(device_id, in_now, in_input, in_input_time,
                            out_output, in_output_time, client_data):
    """Capture audio from BlackHole's input — bulk memmove, no per-sample loop."""
    if not in_input:
        return 0
    try:
        n = in_input.contents.mNumberBuffers
        if n == 0:
            return 0
        buf = _get_buf_ptr(in_input, 0)
        if not buf.mData or buf.mDataByteSize == 0:
            return 0

        n_samples = buf.mDataByteSize // 4  # total float samples (interleaved)
        _global_ring.write_raw(buf.mData, n_samples)

        if n_samples and _global_ring._write_pos < n_samples * 5:
            logger.debug("BH capture: %d samples (%d frames x %dch), ring=%d",
                         n_samples, n_samples // max(buf.mNumberChannels, 1),
                         buf.mNumberChannels, _global_ring.available)
    except Exception:
        pass
    return 0


# ---------------------------------------------------------------------------
# Speaker AU render callback — reads from global ring buffer, applies
# per-app volume, and outputs to the real speakers.
# ---------------------------------------------------------------------------

_speaker_render_count = 0
# Pre-allocated temp buffer for deinterleaving (avoids per-call heap alloc)
_TEMP_BUF_SIZE = 8192  # enough for 4096 stereo frames
_temp_buf = (ctypes.c_float * _TEMP_BUF_SIZE)()
_temp_buf_addr = ctypes.addressof(_temp_buf)


def _speaker_render_callback(ref_con, io_flags, timestamp, bus, n_frames, io_data):
    """Render callback: read interleaved data from RawRingBuffer, deinterleave
    to match the speaker AU's output format (often non-interleaved on macOS)."""
    global _speaker_render_count
    try:
        _speaker_render_count += 1
        if not io_data or n_frames == 0:
            return 0

        n_bufs = io_data.contents.mNumberBuffers
        if n_bufs == 0:
            return 0

        buf0 = _get_buf_ptr(io_data, 0)
        out_ch = max(buf0.mNumberChannels, 1)
        if not buf0.mData:
            return 0

        # Determine effective volume
        vol = 1.0
        with _taps_lock:
            active = [s for s in _taps.values() if s.active]
        if active:
            with active[0]._lock:
                vol = 0.0 if active[0].muted else active[0].volume

        if _speaker_render_count <= 3:
            logger.debug("Speaker render #%d: %d frames, %d bufs, %d ch/buf, vol=%.2f",
                         _speaker_render_count, n_frames, n_bufs, out_ch, vol)

        # Ring buffer has interleaved stereo: [L0 R0 L1 R1 ...]
        n_ring_samples = min(n_frames * 2, _TEMP_BUF_SIZE)

        avail = _global_ring.available
        if avail == 0 or vol == 0.0:
            for i in range(n_bufs):
                b = _get_buf_ptr(io_data, i)
                if b.mData:
                    ctypes.memset(b.mData, 0, b.mDataByteSize)
            return 0

        # Read interleaved data into pre-allocated temp buffer (at vol=1.0;
        # volume is applied during deinterleave by the C helper)
        read = _global_ring.read_into(_temp_buf_addr, n_ring_samples, 1.0)
        read_frames = read // 2

        if n_bufs >= 2 and out_ch == 1:
            # Non-interleaved output: buf0 = L, buf1 = R
            buf1 = _get_buf_ptr(io_data, 1)
            if not buf1.mData:
                return 0
            ctypes.memset(buf0.mData, 0, buf0.mDataByteSize)
            ctypes.memset(buf1.mData, 0, buf1.mDataByteSize)
            if _dsp and read_frames > 0:
                # C-level deinterleave + volume in one pass (~microseconds)
                _dsp.deinterleave_scale(
                    _temp_buf_addr, buf0.mData, buf1.mData,
                    read_frames, ctypes.c_float(vol),
                )
            elif read_frames > 0:
                # Fallback: Python loop
                src = _temp_buf
                out_l = (ctypes.c_float * n_frames).from_address(buf0.mData)
                out_r = (ctypes.c_float * n_frames).from_address(buf1.mData)
                for j in range(read_frames):
                    out_l[j] = src[j * 2] * vol
                    out_r[j] = src[j * 2 + 1] * vol

        elif out_ch >= 2:
            # Interleaved output: direct copy + scale
            ctypes.memset(buf0.mData, 0, buf0.mDataByteSize)
            ctypes.memmove(buf0.mData, _temp_buf_addr, read * 4)
            if _dsp and vol != 1.0:
                _dsp.scale_buffer(buf0.mData, read, ctypes.c_float(vol))

        else:
            # Mono
            ctypes.memset(buf0.mData, 0, buf0.mDataByteSize)
            if _dsp and read_frames > 0:
                _dsp.deinterleave_scale(
                    _temp_buf_addr, buf0.mData, buf0.mData,
                    read_frames, ctypes.c_float(vol * 0.5),
                )

        # C-level metering
        if active and read_frames > 4:
            if _dsp:
                rms_l_sq = ctypes.c_float(0)
                rms_r_sq = ctypes.c_float(0)
                _dsp.metering_interleaved(
                    _temp_buf_addr, read_frames,
                    ctypes.byref(rms_l_sq), ctypes.byref(rms_r_sq),
                )
                rms_l = min(math.sqrt(rms_l_sq.value), 1.0)
                rms_r = min(math.sqrt(rms_r_sq.value), 1.0)
            else:
                rms_l = rms_r = 0.0
            for state in active:
                with state._lock:
                    state.level_left = rms_l
                    state.level_right = rms_r

    except Exception as e:
        if _speaker_render_count <= 3:
            logger.debug("Speaker render exception: %s", e)
    return 0


# ---------------------------------------------------------------------------
# Global audio pipeline setup/teardown
# ---------------------------------------------------------------------------


def _find_blackhole_device_id() -> int:
    """Find BlackHole 2ch device ID."""
    from finetune_tui.audio.devices import list_output_devices
    for dev in list_output_devices():
        if dev.uid == _BLACKHOLE_UID:
            return dev.id
    return 0


def _ensure_audio_pipeline() -> bool:
    """Start the BlackHole → Speaker AU pipeline (once).

    Uses C callbacks from dsp_helpers.dylib for real-time audio
    (no Python GIL in the audio path).
    """
    global _BLACKHOLE_DEVICE_ID, _bh_io_proc_id, _bh_io_proc_cb_ref, _bh_started
    global _speaker_au, _speaker_au_render_ref, _speaker_au_started
    global _original_default_device

    if _bh_started and _speaker_au_started:
        return True
    if _at is None or _ca is None or _dsp is None:
        logger.debug("Audio pipeline requires dsp_helpers.dylib")
        return False

    try:
        _BLACKHOLE_DEVICE_ID = _find_blackhole_device_id()
        if not _BLACKHOLE_DEVICE_ID:
            logger.debug("BlackHole 2ch not found — install it for per-app volume")
            return False
        logger.info("Found BlackHole 2ch: device %d", _BLACKHOLE_DEVICE_ID)

        from finetune_tui.audio.devices import get_default_output_device_id, set_default_output_device
        _original_default_device = get_default_output_device_id()

        # --- Speaker output AU (on real speakers) ---
        desc = AudioComponentDescription(
            componentType=kAudioUnitType_Output,
            componentSubType=kAudioUnitSubType_HALOutput,
            componentManufacturer=kAudioUnitManufacturer_Apple,
        )
        comp = _at.AudioComponentFindNext(None, ctypes.byref(desc))
        if not comp:
            logger.debug("Could not find HAL Output component")
            return False

        au = AudioUnit_t()
        err = _at.AudioComponentInstanceNew(comp, ctypes.byref(au))
        if err != 0:
            logger.debug("Speaker AU instance failed: %d", err)
            return False

        dev_id = ctypes.c_uint32(_original_default_device)
        err = _at.AudioUnitSetProperty(
            au, kAudioOutputUnitProperty_CurrentDevice,
            kAudioUnitScope_Global, 0,
            ctypes.byref(dev_id), ctypes.sizeof(dev_id),
        )
        if err != 0:
            logger.debug("Speaker AU set device failed: %d", err)
            _at.AudioComponentInstanceDispose(au)
            return False

        # Set speaker AU input format to 48kHz non-interleaved stereo
        # (matches BlackHole's output; AU handles any rate conversion)
        asbd = AudioStreamBasicDescription()
        asbd.mSampleRate = 48000.0
        asbd.mFormatID = 0x6C70636D  # kAudioFormatLinearPCM
        asbd.mFormatFlags = 0x29      # float | packed | non-interleaved
        asbd.mBytesPerPacket = 4
        asbd.mFramesPerPacket = 1
        asbd.mBytesPerFrame = 4
        asbd.mChannelsPerFrame = 1    # per-buffer for non-interleaved
        asbd.mBitsPerChannel = 32
        for bus in (0,):
            err = _at.AudioUnitSetProperty(
                au, kAudioUnitProperty_StreamFormat,
                kAudioUnitScope_Input, bus,
                ctypes.byref(asbd), ctypes.sizeof(asbd),
            )
            logger.debug("Speaker AU set input format bus %d: err=%d", bus, err)

        # Use C render callback (no GIL)
        c_render_ptr = _dsp.get_speaker_render()
        cb_struct = AURenderCallbackStruct(
            inProc=ctypes.cast(c_render_ptr, AudioUnitRenderCallback),
            inProcRefCon=None,
        )
        err = _at.AudioUnitSetProperty(
            au, kAudioUnitProperty_SetRenderCallback,
            kAudioUnitScope_Global, 0,
            ctypes.byref(cb_struct), ctypes.sizeof(AURenderCallbackStruct),
        )
        if err != 0:
            logger.debug("Speaker AU render callback failed: %d", err)
            _at.AudioComponentInstanceDispose(au)
            return False

        err = _at.AudioUnitInitialize(au)
        if err != 0:
            logger.debug("Speaker AU init failed: %d", err)
            _at.AudioComponentInstanceDispose(au)
            return False

        err = _at.AudioOutputUnitStart(au)
        if err != 0:
            logger.debug("Speaker AU start failed: %d", err)
            _at.AudioUnitUninitialize(au)
            _at.AudioComponentInstanceDispose(au)
            return False

        _speaker_au = au
        _speaker_au_started = True
        logger.info("Speaker AU started on device %d (C render callback)", _original_default_device)

        # --- Match BlackHole sample rate to speaker ---
        from finetune_tui.audio import core_audio as ca
        try:
            speaker_rate_addr = ca.AudioObjectPropertyAddress(
                mSelector=0x6e737274,  # kAudioDevicePropertyNominalSampleRate
                mScope=0x676c6f62, mElement=0,
            )
            speaker_rate = ctypes.c_double(0)
            sz = ctypes.c_uint32(8)
            _ca.AudioObjectGetPropertyData(
                _original_default_device, ctypes.byref(speaker_rate_addr),
                0, None, ctypes.byref(sz), ctypes.byref(speaker_rate),
            )
            bh_rate = ctypes.c_double(0)
            _ca.AudioObjectGetPropertyData(
                _BLACKHOLE_DEVICE_ID, ctypes.byref(speaker_rate_addr),
                0, None, ctypes.byref(sz), ctypes.byref(bh_rate),
            )
            if bh_rate.value != speaker_rate.value:
                logger.info("Sample rate mismatch: BlackHole=%.0f, Speaker=%.0f — syncing",
                            bh_rate.value, speaker_rate.value)
                new_rate = ctypes.c_double(speaker_rate.value)
                _ca.AudioObjectSetPropertyData(
                    _BLACKHOLE_DEVICE_ID, ctypes.byref(speaker_rate_addr),
                    0, None, 8, ctypes.byref(new_rate),
                )
                logger.info("Set BlackHole sample rate to %.0f Hz", speaker_rate.value)
        except Exception as e:
            logger.debug("Sample rate sync failed: %s", e)

        # --- Set BlackHole as default output ---
        set_default_output_device(_BLACKHOLE_DEVICE_ID)
        logger.info("Set BlackHole as default output (was %d)", _original_default_device)
        import time
        time.sleep(0.3)

        # --- BlackHole IO proc (C callback, no GIL) ---
        c_io_proc_ptr = _dsp.get_blackhole_io_proc()
        io_proc_id = AudioDeviceIOProcID()
        err = _ca.AudioDeviceCreateIOProcID(
            _BLACKHOLE_DEVICE_ID,
            ctypes.cast(c_io_proc_ptr, AudioDeviceIOProc),
            None,
            ctypes.byref(io_proc_id),
        )
        if err != 0:
            logger.debug("BlackHole IO proc failed: %d", err)
            return False

        err = _ca.AudioDeviceStart(_BLACKHOLE_DEVICE_ID, io_proc_id)
        if err != 0:
            logger.debug("BlackHole start failed: %d", err)
            return False

        _bh_io_proc_id = io_proc_id
        _bh_started = True
        logger.info("BlackHole IO proc started (C callback)")
        return True

    except Exception:
        logger.debug("Failed to start audio pipeline", exc_info=True)
        return False


# ---------------------------------------------------------------------------
# Per-tap input AudioUnit setup
# ---------------------------------------------------------------------------


def _create_input_au(aggregate_id: int) -> ctypes.c_void_p | None:
    """Create a HAL Output AudioUnit on the aggregate for input-only pulling.

    Tries two strategies:
      1. Set device first, then configure IO (some AU impls need this order)
      2. If input-only fails, keep output enabled (aggregate may need both sides)
    """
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

    # Strategy 1: set device first, then enable input + disable output
    au = _try_create_input_au(comp, aggregate_id, disable_output=True, device_first=True)
    if au:
        return au

    # Strategy 2: set device first, keep output enabled
    au = _try_create_input_au(comp, aggregate_id, disable_output=False, device_first=True)
    if au:
        return au

    # Strategy 3: original order (IO config first, then device), input-only
    au = _try_create_input_au(comp, aggregate_id, disable_output=True, device_first=False)
    if au:
        return au

    # Strategy 4: original order, keep output enabled
    au = _try_create_input_au(comp, aggregate_id, disable_output=False, device_first=False)
    if au:
        return au

    logger.debug("All input AU strategies failed for aggregate %d", aggregate_id)
    return None


def _try_create_input_au(comp, aggregate_id: int, *,
                         disable_output: bool, device_first: bool) -> ctypes.c_void_p | None:
    """Try a single strategy for creating an input AU."""
    tag = f"dev_first={device_first},no_out={disable_output}"

    au = AudioUnit_t()
    err = _at.AudioComponentInstanceNew(comp, ctypes.byref(au))
    if err != 0:
        return None

    def _set_device():
        dev_id = ctypes.c_uint32(aggregate_id)
        return _at.AudioUnitSetProperty(
            au, kAudioOutputUnitProperty_CurrentDevice,
            kAudioUnitScope_Global, 0,
            ctypes.byref(dev_id), ctypes.sizeof(dev_id),
        )

    def _configure_io():
        # Enable input on bus 1
        enable = ctypes.c_uint32(1)
        e = _at.AudioUnitSetProperty(
            au, kAudioOutputUnitProperty_EnableIO,
            kAudioUnitScope_Input, 1,
            ctypes.byref(enable), ctypes.sizeof(enable),
        )
        if e != 0:
            logger.debug("Enable input failed (%s): %d", tag, e)
            return e
        if disable_output:
            disable = ctypes.c_uint32(0)
            e = _at.AudioUnitSetProperty(
                au, kAudioOutputUnitProperty_EnableIO,
                kAudioUnitScope_Output, 0,
                ctypes.byref(disable), ctypes.sizeof(disable),
            )
            if e != 0:
                logger.debug("Disable output failed (%s): %d", tag, e)
                return e
        return 0

    if device_first:
        err = _set_device()
        if err != 0:
            logger.debug("Set device failed (%s): %d", tag, err)
            _at.AudioComponentInstanceDispose(au)
            return None
        err = _configure_io()
    else:
        err = _configure_io()
        if err != 0:
            _at.AudioComponentInstanceDispose(au)
            return None
        err = _set_device()

    if err != 0:
        logger.debug("Setup failed (%s): %d", tag, err)
        _at.AudioComponentInstanceDispose(au)
        return None

    # Get input format for diagnostics
    asbd = AudioStreamBasicDescription()
    size = ctypes.c_uint32(ctypes.sizeof(asbd))
    _at.AudioUnitGetProperty(
        au, kAudioUnitProperty_StreamFormat,
        kAudioUnitScope_Input, 1,
        ctypes.byref(asbd), ctypes.byref(size),
    )
    logger.info("Input AU format (%s): %.0f Hz, %d ch, flags=0x%x",
                tag, asbd.mSampleRate, asbd.mChannelsPerFrame, asbd.mFormatFlags)

    # Initialize
    err = _at.AudioUnitInitialize(au)
    if err != 0:
        logger.debug("AudioUnitInitialize failed (%s): %d", tag, err)
        _at.AudioComponentInstanceDispose(au)
        return None

    # Start the unit so its input side is active
    err = _at.AudioOutputUnitStart(au)
    if err != 0:
        logger.debug("AudioOutputUnitStart failed (%s): %d", tag, err)
        _at.AudioUnitUninitialize(au)
        _at.AudioComponentInstanceDispose(au)
        return None

    logger.info("Input AU started for aggregate %d (%s)", aggregate_id, tag)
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

    Always uses the actual default output device so the aggregate is in the
    active audio path.  Previous code preferred BuiltInSpeakerDevice, which
    breaks when the default output is a virtual driver (e.g. Jump Desktop).
    """
    from finetune_tui.audio.devices import get_default_output_device

    default_dev = get_default_output_device()
    if default_dev:
        logger.info(f"Using default output for aggregate: {default_dev.uid} ({default_dev.name})")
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

        # Ensure the global BlackHole → Speaker pipeline is running
        if not _ensure_audio_pipeline():
            logger.debug("Could not start audio pipeline (BlackHole 2ch required)")
            _cleanup_tap_state(state)
            return TapState(pid=pid)

        # Create ring buffer for per-app metering
        state._ring_buffer = SampleRingBuffer()
        state.active = True
        logger.info("Pipeline active for PID %d (tap=%d blackhole=yes)",
                     pid, state.tap_id)

    except Exception:
        logger.debug("Tap creation failed for PID %d", pid, exc_info=True)
        _cleanup_tap_state(state)
        state = TapState(pid=pid)

    return state


def _cleanup_tap_state(state: TapState) -> None:
    state.active = False
    state._ring_buffer = None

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
    # Read from C metering if available
    if _dsp and _bh_started:
        return (min(float(_dsp.get_meter_l()), 1.0),
                min(float(_dsp.get_meter_r()), 1.0))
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
    # Push to C audio pipeline
    if _dsp:
        _dsp.set_volume(ctypes.c_float(volume))
        _dsp.set_muted(1 if muted else 0)


def get_all_taps() -> dict[int, TapState]:
    with _taps_lock:
        return dict(_taps)


def cleanup_all_taps() -> None:
    global _output_au, _output_au_render_ref, _output_au_started
    global _bh_io_proc_id, _bh_io_proc_cb_ref, _bh_started
    global _speaker_au, _speaker_au_render_ref, _speaker_au_started
    global _original_default_device

    with _taps_lock:
        pids = list(_taps.keys())
    for pid in pids:
        remove_tap(pid)

    # Stop BlackHole IO proc
    if _bh_started and _ca is not None and _bh_io_proc_id is not None:
        try:
            _ca.AudioDeviceStop(_BLACKHOLE_DEVICE_ID, _bh_io_proc_id)
            _ca.AudioDeviceDestroyIOProcID(_BLACKHOLE_DEVICE_ID, _bh_io_proc_id)
        except Exception:
            pass
        _bh_io_proc_id = None
        _bh_io_proc_cb_ref = None
        _bh_started = False

    # Stop speaker AU
    if _speaker_au_started and _at is not None:
        try:
            _at.AudioOutputUnitStop(_speaker_au)
            _at.AudioUnitUninitialize(_speaker_au)
            _at.AudioComponentInstanceDispose(_speaker_au)
        except Exception:
            pass
        _speaker_au = ctypes.c_void_p()
        _speaker_au_render_ref = None
        _speaker_au_started = False

    # Restore original default output
    if _original_default_device:
        try:
            from finetune_tui.audio.devices import set_default_output_device
            set_default_output_device(_original_default_device)
            logger.info("Restored default output to %d", _original_default_device)
        except Exception:
            pass
        _original_default_device = 0

    # Legacy cleanup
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
