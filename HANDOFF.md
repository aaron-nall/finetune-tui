# FineTune TUI — Context Handoff

## What This App Is

A macOS TUI (Textual-based Python app) for per-app audio volume control, EQ, and VU metering using macOS 14+ `AudioProcessTap` APIs. Uses pyobjc for CoreAudio/AVFoundation bindings and ctypes for low-level HAL/AudioUnit access.

## Repository Layout

```
finetune_tui/
  app.py              — Main Textual app, refresh loop, message handlers
  main.py             — Entry point
  state.py            — JSON persistence (~/.config/finetune_tui/state.json)
  permissions.py      — Audio capture permission check
  audio/
    core_audio.py     — Low-level CoreAudio property access (ctypes)
    process_tap.py    — THE CORE FILE: tap creation, aggregate device, AudioUnit, IO proc
    apps.py           — Per-app state (volume/mute), app discovery via AudioProcessObject API
    devices.py        — Output device enumeration, volume/mute control
    eq.py             — 10-band EQ state management (apply is currently a no-op)
  widgets/
    app_row.py        — Per-app row: icon, name, VU meter, volume slider, mute, device select
    device_row.py     — Per-device row: default star, name, volume slider, mute
    volume_slider.py  — Custom horizontal slider widget (reactive[int])
    vu_meter.py       — VU meter bar widget
    eq_panel.py       — 10-band EQ with preset selector
    header_bar.py     — Top bar
```

## Current State of Each Feature

### Per-App Volume/Mute — NOT WORKING (active investigation)

The pipeline is: `AudioHardwareCreateProcessTap` → aggregate device → AudioUnit/IO proc → speakers.

**What works:**
- Process tap creation (`CATapDescription`, `AudioHardwareCreateProcessTap`) — succeeds
- Aggregate device creation (pairs tap with output sub-device) — succeeds, has 2 output channels
- `setMuteBehavior_(1)` on `CATapDescription` — successfully mutes the process's original audio
- IO proc on the **default output device** — fires reliably (proven via diagnostic)
- Input-only HAL Output AudioUnit on aggregate — creates, initializes, starts without error
- Input format is detected correctly: 48000 Hz, 2 ch, 32 bits, flags=0x9 (float, packed)

**What does NOT work:**
- **The aggregate device never drives its I/O loop.** Three approaches all start without error but callbacks never fire:
  1. `AVAudioEngine` with aggregate as device — engine starts, meter tap never fires
  2. `AudioDeviceCreateIOProcID` + `AudioDeviceStart` on aggregate — returns success, callback never called
  3. `AudioOutputUnitStart` on HAL Output AudioUnit on aggregate — returns success, render callback never called
- **`AudioUnitRender` on the input AU fails with `-10863` (`kAudioUnitErr_CannotDoInCurrentContext`)** — this is the current blocker. The input AU is started but can't render when called from the default output device's IO proc.

**Current architecture (in `process_tap.py`):**
1. Global IO proc on default output device (fires reliably)
2. Per-tap: input-only HAL Output AudioUnit on aggregate device
3. IO proc calls `AudioUnitRender(state.input_au, ..., bus=1, n_frames, buffer)` to pull tap audio
4. Applies volume, mixes into output buffer
5. Fails at step 3 with `-10863`

**Key insight about `-10863`:** `kAudioUnitErr_CannotDoInCurrentContext` typically means you're calling `AudioUnitRender` from the wrong thread or at the wrong time. The IO proc runs on the HAL's I/O thread for device 82 (default output), but the AudioUnit is on a different device (the aggregate). Cross-device rendering from an IO proc may be disallowed.

### Possible Next Steps for Per-App Volume

1. **Try `AudioUnitRender` NOT from the IO proc** — use a dedicated high-priority thread with a timer (e.g., `dispatch_source_create` with `DISPATCH_SOURCE_TYPE_TIMER`) to pull from the input AU and write to a lock-free ring buffer. The output IO proc reads from the ring buffer. This avoids the cross-device-context issue.

2. **Try `AVCaptureSession`** to capture from the aggregate device. `AVCaptureAudioDataOutput` delivers buffers via a delegate on a dispatch queue. Store in a ring buffer, read from the output IO proc.

3. **Try a Default Output AudioUnit for playback** instead of the IO proc. Create a `kAudioUnitSubType_DefaultOutput` AudioUnit with a render callback. In the callback, call `AudioUnitRender` on the input AU. Both AUs would be running on their own threads, and the default output AU's render callback might be allowed to pull from the input AU. This is probably the best next step.

4. **Research whether `AudioDeviceCreateIOProcIDWithBlock`** behaves differently for aggregate devices (unlikely but worth checking).

5. **Check if removing `"private": True`** from the aggregate device makes any difference for IO proc firing.

### Per-App EQ — STORED BUT NOT APPLIED

- `eq.py` stores preset/band state per-app
- `_apply_eq_to_node()` is currently a no-op (was `AVAudioUnitEQ` before engine was removed)
- Once per-app volume works, EQ could be implemented as biquad filters in the render callback, or by re-introducing AVAudioEngine in manual rendering mode as a processing-only step

### VU Metering — NOT WORKING

- VU meter widgets exist (`vu_meter.py`)
- Metering is computed in the IO proc/render callback (when it works)
- Currently shows black/nothing because taps either don't exist or `AudioUnitRender` fails
- Will work automatically once the per-app audio pipeline is fixed

### Per-Device Volume/Mute — NOT WORKING (separate issue)

- `set_device_volume` in `devices.py` calls `core_audio.set_property_f32` with `kAudioDevicePropertyVolumeScalar`
- Fails with error `2003332927` which decodes to FourCC `who?` — meaning `kAudioHardwareUnknownPropertyError`
- This means device 82 doesn't support `kAudioDevicePropertyVolumeScalar` on the output scope for elements 1, 2, or 0
- **Likely cause:** Device 82 may be a virtual/aggregate device, or a device that controls volume via a different property (e.g., `kAudioHardwareServiceDeviceProperty_VirtualMainVolume` from AudioToolbox's AudioHardwareService)
- **Fix:** Use `AudioHardwareServiceSetPropertyData` instead of `AudioObjectSetPropertyData`, or use the `kAudioHardwareServiceDeviceProperty_VirtualMainVolume` selector (FourCC `vmvc`, value `0x766D7663`)

### Startup Tap Creation Guard — IMPLEMENTED (defense-in-depth)

- `AppRow._initializing` flag suppresses `VolumeChanged` messages during `on_mount` slider restoration
- `call_later(_finish_init)` defers clearing the flag
- `update_tap_volume()` does NOT call `ensure_tap()` — only updates existing taps
- `set_app_volume()` and `set_app_mute()` DO call `ensure_tap()` (user interaction path)
- VU meter refresh loop does NOT create taps
- EQ `set_band()` and `apply_preset()` do NOT call `ensure_tap()`

### Dropdown Visibility — BUG (cosmetic)

- User reported "current selection in all dropdowns is not visible"
- Likely a Textual `Select` widget styling issue — the selected value text color may match the background
- Check `DEFAULT_CSS` in `app_row.py` / `device_row.py` / `eq_panel.py` for Select widget styles

## Key Technical Details

### pyobjc NSError Pattern
`setDeviceID_error_()` and similar `NSError**` methods may return `(bool, error)` tuples OR bare bools depending on metadata availability. Always use:
```python
result = au.setDeviceID_error_(device_id, None)
if isinstance(result, tuple):
    ok, err = result
else:
    ok, err = result, None
```

### AudioProcessTap API (macOS 14+)
```python
from CoreAudio import (
    AudioHardwareCreateProcessTap,    # (CATapDescription, NSError**) → (err, tapID)
    AudioHardwareDestroyProcessTap,   # (tapID) → err
    AudioHardwareCreateAggregateDevice,  # (NSDictionary, NSError**) → (err, aggID)
    AudioHardwareDestroyAggregateDevice, # (aggID) → err
    CATapDescription,                 # .initStereoMixdownOfProcessesIDs_([audioObjID])
)
```

### Aggregate Device Dictionary Keys
```python
desc["uid"]           # unique ID string
desc["name"]          # display name
desc["private"]       # NSNumber bool — hide from System Preferences
desc["subdevices"]    # NSArray of {uid: deviceUID} — the real output device
desc["master"]        # deviceUID string — clock source
desc["taps"]          # NSArray of {uid: tapUID} — the process tap
desc["tapautostart"]  # NSNumber bool
```

### CoreAudio Error Codes Encountered
| Code | FourCC | Meaning |
|------|--------|---------|
| -10863 | n/a | `kAudioUnitErr_CannotDoInCurrentContext` — wrong thread/context for AudioUnitRender |
| 2003332927 | `who?` | `kAudioHardwareUnknownPropertyError` — property not supported on this device |

### State File
`~/.config/finetune_tui/state.json` — contains per-app volume, mute, EQ preset, EQ bands. Keyed by bundle ID. On startup, saved state is restored to in-memory `_app_states` dict but does NOT create taps.

### Log File
`~/.local/share/finetune_tui/finetune.log` — DEBUG level, contains all diagnostic output.

## What Was Tried and Failed

| Approach | Result |
|----------|--------|
| AVAudioEngine with aggregate device | Engine starts, render chain never fires (no meter tap callbacks) |
| AVAudioEngine inputNode-only on aggregate, outputNode on default | inputNode and outputNode share same HAL I/O unit — setting one sets both |
| `AudioDeviceCreateIOProcID` + `AudioDeviceStart` on aggregate | Returns success, callback never fires |
| `AudioOutputUnitStart` on HAL Output AU on aggregate | Returns success, render callback never fires |
| `AudioUnitRender` on input AU from default device's IO proc | Fails with -10863 (wrong context) |
| `AudioDeviceCreateIOProcID` on default output device | **WORKS** — callback fires reliably |

## Recommended Next Attempt

Create a **Default Output AudioUnit** (`kAudioUnitSubType_DefaultOutput`) with a render callback. This unit plays audio through the system default output and participates in normal audio mixing. In its render callback, try `AudioUnitRender` on the input-only HAL AU to pull tap audio. Both units run on AudioUnit-managed threads, which may avoid the `-10863` cross-context issue. This is the standard macOS pattern for apps that capture from one device and play to another.

```
┌─────────────┐     AudioUnitRender      ┌─────────────────┐
│ Default Out  │ ──── render callback ──→ │ HAL Input AU    │
│ AudioUnit    │     (pull tap audio,     │ (aggregate dev) │
│ (speakers)   │      apply volume)       │ (bus 1 input)   │
└─────────────┘                           └─────────────────┘
```
