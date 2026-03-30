FineTune TUI — Implementation Status & Next Steps
===================================================

## What's Working (as of 2026-03-30)

### Audio Pipeline ✅
- **BlackHole 2ch** virtual audio cable routes all system audio
- **C real-time audio path** (`finetune_tui/audio/dsp_helpers.c/.dylib`):
  lock-free ring buffer, IO proc capture, render callback with
  deinterleave + volume + metering — zero GIL involvement
- **Volume control**: slider 0–200% works, tested on MacBook Pro Speakers
  and Jump Desktop Audio
- **Mute/unmute**: works
- **VU metering**: C-level RMS computation, read by Python via `get_meter_l()/r()`
- **Speaker AU format sync**: input format explicitly set to 48kHz non-interleaved
  so CoreAudio handles rate conversion to hardware
- **Clean cleanup**: restores original default output device on exit

### Infrastructure ✅
- App discovery via AudioProcessObject API
- Process tap creation (CATapDescription)
- Device enumeration, default device get/set
- State persistence (~/.config/finetune_tui/state.json)
- Permission checking (AVCaptureDevice)
- TUI widgets (app rows, volume sliders, VU meters, EQ panel, device rows)
- Automated tests: `test_ring_buffer.py` (8 unit tests), `test_audio_capture.py`

### Architecture
```
App audio → BlackHole 2ch (set as default output)
         → C IO proc (captures interleaved stereo into ring buffer)
         → C render callback (deinterleaves, applies volume, writes to speaker AU)
         → HAL Output AU on real speakers
```

---

## Immediate TODOs (priority order)

### 1. Per-App Audio Isolation
**Currently**: volume/mute controls the ENTIRE system mix (all apps).
**Needed**: volume/mute per individual app.

The process tap (`CATapDescription.initStereoMixdownOfProcessesIDs_`) captures
per-process audio, but the tap audio never appeared on the aggregate device's
IO proc. The working approach uses BlackHole's loopback which captures everything.

**Options to investigate**:
- Multiple ring buffers (one per app) with tap-specific capture
- Use `setMuteBehavior_(1)` with aggregate-as-default to isolate specific
  processes (previous attempts showed mute didn't work without aggregate
  in audio path — but now BlackHole IS in the audio path)
- Subtract: capture full mix + per-app tap, derive other-apps by subtraction

### 2. Build System for dsp_helpers.dylib
Currently compiled manually: `cc -O2 -shared -o dsp_helpers.dylib dsp_helpers.c -framework CoreAudio -framework AudioToolbox`

**Need**: auto-compile on first run or include pre-built binary.
Options: setup.py build_ext, Makefile, or compile at import time via subprocess.

### 3. BlackHole Dependency Check
- Detect if BlackHole 2ch is installed at startup
- Show clear error message if missing: "Install BlackHole 2ch for per-app volume control"
- Graceful degradation: device-level controls still work without BlackHole

### 4. Reduce Debug Logging
`process_tap.py` has extensive debug logging from development. Reduce to
production levels (INFO for lifecycle events, DEBUG for diagnostics only).

### 5. Clean Up Dead Code
`process_tap.py` accumulated several abandoned approaches:
- Dispatch timer pull (libdispatch bindings) — no longer used
- Aggregate device IO proc approach — superseded by BlackHole
- Legacy `_output_au` / `_ensure_output_audio_unit` — unused
- `_create_input_au` / `_try_create_input_au` — unused
- Old Python `_blackhole_io_proc_impl` / `_speaker_render_callback` — replaced by C

Consider removing or moving to a `_legacy.py` module.

---

## Future Work

### EQ Application
`eq.py` has 20 presets stored but gains are never applied.
Need to implement biquad filters in the C DSP path or use
AVAudioUnitEQ via the AudioUnit graph.

### Multi-App Volume (once per-app isolation works)
- Each app gets its own ring buffer
- C render callback mixes all app buffers with per-app volume
- Metering per app

### Device Routing Per App
- Route specific apps to specific output devices
- Would need multiple speaker AUs (one per target device)

---

## Key Files

| File | Purpose |
|------|---------|
| `finetune_tui/audio/dsp_helpers.c` | C real-time audio: ring buffer, IO proc, render callback |
| `finetune_tui/audio/dsp_helpers.dylib` | Compiled from above (must rebuild after C changes) |
| `finetune_tui/audio/process_tap.py` | Python orchestration: pipeline setup, tap lifecycle, volume/mute API |
| `finetune_tui/audio/apps.py` | App discovery, per-app state, calls into process_tap |
| `finetune_tui/audio/devices.py` | Device enumeration, default device control |
| `test_audio_capture.py` | Integration test (needs Music playing) |
| `test_ring_buffer.py` | Unit tests for SampleRingBuffer (no hardware needed) |

## Testing

```bash
# Unit tests (no audio hardware needed)
python test_ring_buffer.py

# Integration test (needs Music app playing)
poetry run python test_audio_capture.py com.apple.Music --duration 5

# Manual volume/mute test
poetry run python -c "
from finetune_tui.audio.apps import get_app_pids_by_bundle, set_app_volume, set_app_mute
from finetune_tui.audio.process_tap import cleanup_all_taps
import time
pids = get_app_pids_by_bundle('com.apple.Music')
pid = pids[0]
set_app_volume(pid, 1.0); time.sleep(5)
set_app_volume(pid, 0.25); time.sleep(5)
set_app_mute(pid, True); time.sleep(3)
set_app_mute(pid, False); set_app_volume(pid, 1.0); time.sleep(3)
cleanup_all_taps()
"
```

## Requirements
- macOS 14+ (Sonoma)
- Python 3.11+
- BlackHole 2ch (https://existential.audio/blackhole/)
- Poetry
- Xcode Command Line Tools (for compiling dsp_helpers.c)
