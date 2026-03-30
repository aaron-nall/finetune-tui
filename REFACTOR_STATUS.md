# Default Output AudioUnit Refactor Status

## What Was Accomplished

### ✅ Architectural Changes
- **Replaced IO proc approach** with System Audio Output AudioUnit
- **Flexible component discovery**: Automatically finds and uses available Output AudioUnit (DefaultOutput, SystemAudio, or HALOutput)
- **Made aggregate device optional**: Pipeline can operate without aggregate devices (uses default output device instead)
- **Extensive debugging instrumentation**: Tracks render callbacks and error codes

### ✅ Test Infrastructure
- Test harness now runs successfully
- Can detect audio apps and find their PIDs
- Diagnostic logging shows what's happening at each stage

### Current Pipeline Status
```
✓ Process tap created (Successfully mutes original app audio)
✗ Aggregate device creation (Returns "nope" error on this system) - FALLBACK WORKS
✓ Default Output AudioUnit (SystemAudio) created and started
✓ Render callbacks firing at ~44-48 kHz (471-470 frames per callback)
✓ Input HAL AU initialized on default output device
✗ AudioUnitRender fails with -10863 (CannotDoInCurrentContext)
```

## The Blocker: -10863 Error

**Issue**: When calling `AudioUnitRender` on the input HAL AU from within the System Audio AU's render callback, we get error `-10863` (`kAudioUnitErr_CannotDoInCurrentContext`).

**Root Cause**: The System Audio unit's render callback runs on the audio I/O thread for a specific device context. Trying to render from an input AU that's configured for a different device violates the audio threading model.

**Known from HANDOFF.md**: This was the exact issue they discovered with the IO proc approach:
- "AudioUnitRender on the input AU from default device's IO proc fails with -10863"

## Next Step: Dispatch-Based Ring Buffer

**Solution**: Instead of calling `AudioUnitRender` from the render callback, use a dedicated dispatch timer source to pull audio into a lock-free ring buffer, and have the render callback read from the buffer.

```
┌──────────────────────┐
│ Dispatch Timer       │
│ (Dedicated thread)   │
│ Pulls every ~2ms    │
└──────────────────────┘
           ↓
┌──────────────────────┐
│ Ring Buffer          │
│ (Lock-free)          │
└──────────────────────┘
           ↑
┌──────────────────────┐
│ Render Callback      │
│ (Audio I/O thread)   │
│ Reads/Mixes         │
└──────────────────────┘
```

## Implementation Plan

1. **Create simple ring buffer** (class SampleBuffer):
   - Thread-safe read/write with atomic indices
   - Handles wraparound on overflow
   - Stores float samples

2. **Add dispatch timer source**:
   - Uses `dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER)`
   - Interval: ~2-5ms (pull more frequently than render callbacks to avoid underruns)
   - Handler: Calls `AudioUnitRender` on the input AU (safe on dedicated thread)
   - Writes samples to ring buffer

3. **Update render callback**:
   - Read from ring buffer instead of calling `AudioUnitRender`
   - Mix samples into output
   - Compute metering

4. **Per-tap cleanup**: Stop dispatch source when tap is destroyed

## Why This Works

- ✅ Ring buffer is accessed from two different contexts safely (atomic ops)
- ✅ `AudioUnitRender` is called from a dedicated thread (not audio callback)
- ✅ Render callback stays lightweight (just buffer reads/mixing)
- ✅ Decouples audio pull timing from render callback timing

## Code Changes Needed

### New Classes/Functions
- `SampleBuffer`: Simple lock-free ring buffer (150-200 lines)
- `_create_audio_pull_dispatcher`: Create dispatch source per tap (50-100 lines)
- `_pull_audio_timer_handler`: Dispatch handler to pull from AU (30-50 lines)

### Modified Functions
- `TapState`: Add ring buffer, dispatch source references
- `_pull_and_mix`: Read from buffer instead of `AudioUnitRender`
- `_create_tap_for_pid`: Create and start dispatcher
- `_cleanup_tap_state`: Stop and release dispatcher

### Total LOC: ~300-400 lines of new/modified code

## Files to Modify
- `finetune_tui/audio/process_tap.py` (main changes)
- Possibly add `finetune_tui/audio/ring_buffer.py` for SampleBuffer class

## Testing

After implementation, run:
```bash
./run_tests.sh com.apple.Music 3
```

Expected output:
- Test should show successful audio capture (non-zero L/R levels)
- VU meter will display audio levels
- Multiple runs should show consistent results
