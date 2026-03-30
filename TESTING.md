# Audio Capture Testing Guide

## Overview

This testing harness lets you verify the audio capture pipeline **without manual listening**. Instead of looping Apple Music and listening for sound, automated tests check:
- Is audio being captured through the tap?
- What are the RMS levels (peak and average)?
- Can the test run repeatedly without failures?

## Quick Start

1. **Make sure the target app is playing audio:**
   ```bash
   # E.g., Apple Music, Spotify, YouTube, etc.
   # Audio must be actively playing during the test
   ```

2. **Run a single test:**
   ```bash
   python test_audio_capture.py com.apple.Music --duration 5
   ```

   Expected output (if working):
   ```
   [PASS] com.apple.Music | Peak: L=0.123 R=0.145 | Avg: L=0.045 R=0.052 | Samples: 25/25
   ```

3. **Run repeated tests (stress test):**
   ```bash
   python test_audio_capture.py com.apple.Music --repeat 10 --duration 5
   ```

   Or use the shell wrapper:
   ```bash
   chmod +x run_tests.sh
   ./run_tests.sh com.apple.Music 10 5  # 10 runs, 5 sec each
   ```

## Test Script Options

### `test_audio_capture.py`

```
usage: python test_audio_capture.py <bundle_id> [options]

Arguments:
  bundle_id             macOS app bundle ID (e.g., com.apple.Music, com.spotify.client)

Options:
  --duration SEC        Test duration in seconds (default: 5)
  --interval SEC        Polling interval in seconds (default: 0.2)
  --threshold LEVEL     RMS threshold to pass (default: 0.01, valid: 0.0-1.0)
  --repeat N            Run test N times (default: 1)
```

## Understanding Results

### PASS
```
[PASS] com.apple.Music | Peak: L=0.150 R=0.160 | Avg: L=0.050 R=0.055 | Samples: 25/25
```
- **Peak**: Highest RMS level captured (0.0-1.0 scale)
- **Avg**: Average RMS level across all samples
- **Samples**: How many metering updates were captured (25 = 5 samples/sec × 5 sec)

The test passes when peak levels exceed the threshold (default: 0.01).

### FAIL (No Audio Captured)
```
[FAIL] com.apple.Music | Peak: L=0.000 R=0.000 | Avg: L=0.000 R=0.000 | Samples: 25/25
```
- The tap was created, but no audio data came through
- **Likely cause**: The audio pipeline blocked (e.g., AudioUnitRender fails, cross-device context issue)
- **Action**: Check log file for errors

### FAIL (App Not Running)
```
  Error: App not running: com.apple.Music
```
- The bundle ID is valid, but no process matched
- **Action**: Verify the app is actually running

## Common Bundle IDs

| App | Bundle ID |
|-----|-----------|
| Apple Music | `com.apple.Music` |
| Spotify | `com.spotify.client` |
| YouTube (browser) | `com.google.Chrome` |
| Safari | `com.apple.Safari` |
| VLC | `org.videolan.vlc` |

## Workflow for Debugging

1. **Check current status:**
   ```bash
   python test_audio_capture.py com.apple.Music --duration 3
   ```
   Note: Peak levels should be > 0 if capture is working.

2. **Try different audio sources:**
   ```bash
   # If one app doesn't work, try another
   python test_audio_capture.py com.spotify.client
   python test_audio_capture.py org.videolan.vlc
   ```

3. **Run stress test to check stability:**
   ```bash
   ./run_tests.sh com.apple.Music 20 3
   ```
   Should see consistent pass/fail pattern. If tests flake, there's a race condition.

4. **Check logs for errors:**
   ```bash
   tail -f ~/.local/share/finetune_tui/finetune.log
   ```
   Look for `AudioUnitRender`, `CreateProcessTap`, aggregate device errors.

5. **Adjust threshold if needed:**
   ```bash
   # If your app produces very quiet audio, lower the threshold
   python test_audio_capture.py com.apple.Music --threshold 0.001
   ```

## What to Report When Filing a Bug

When the test fails, include:

1. **Test output:**
   ```bash
   python test_audio_capture.py com.apple.Music --duration 5 --repeat 3
   ```
   Save the full output (all 3 runs).

2. **System info:**
   ```bash
   sw_vers  # macOS version
   sysctl hw.model  # Mac model
   ```

3. **Log excerpt:**
   ```bash
   tail -100 ~/.local/share/finetune_tui/finetune.log
   ```
   Look for `ERROR` or `DEBUG` lines mentioning AudioUnit, tap, or aggregate device.

## Next Steps After Fix

Once the audio pipeline is working:
1. Metering (VU meters) will work automatically
2. Per-app volume/mute can then be tested manually in the TUI
3. EQ application can be implemented in the render callback
