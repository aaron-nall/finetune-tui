Build a Python/Textual TUI application called "FineTune TUI" that replicates the core
functionality of the FineTune macOS menu bar app (per-app volume control, output device
routing, and a 10-band EQ). Target: macOS 14+ (Sonoma). Use Python 3.11+, Textual for
the TUI, and pyobjc / CoreAudio bindings for audio control.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
PROJECT STRUCTURE
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

finetune_tui/
├── pyproject.toml          # Poetry project (python ^3.11)
├── README.md
├── finetune_tui/
│   ├── __init__.py
│   ├── main.py             # Entry point, launches the Textual app
│   ├── app.py              # FineTuneApp(App) — root Textual application
│   ├── audio/
│   │   ├── __init__.py
│   │   ├── core_audio.py   # Low-level CoreAudio via pyobjc + ctypes
│   │   ├── process_tap.py  # macOS AudioProcessTap abstraction
│   │   ├── devices.py      # Enumerate output devices, get/set default
│   │   ├── apps.py         # Discover running apps that are producing audio
│   │   └── eq.py           # 10-band parametric EQ via AVAudioUnitEQ
│   ├── widgets/
│   │   ├── __init__.py
│   │   ├── app_row.py      # One row per audio-producing app: icon name,
│   │   │                   #   volume slider, mute toggle, device selector
│   │   ├── device_row.py   # One row per output device: volume, mute
│   │   ├── vu_meter.py     # Animated 2-channel VU bar widget
│   │   ├── eq_panel.py     # 10-band EQ panel with preset selector
│   │   └── header_bar.py   # Top bar: title, global device quick-switch
│   └── state.py            # Persistent JSON state (~/.config/finetune_tui/state.json)

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
DEPENDENCIES (pyproject.toml)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

[tool.poetry.dependencies]
python = "^3.11"
textual = ">=0.70"        # latest stable
pyobjc-core = ">=10.0"
pyobjc-framework-CoreAudio = ">=10.0"
pyobjc-framework-AVFoundation = ">=10.0"
pyobjc-framework-AppKit = ">=10.0"   # for running app list / icons
rich = ">=13"

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
PERMISSIONS CHECK  (permissions.py)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Create finetune_tui/permissions.py with the following responsibilities:

check_audio_capture_permission() -> PermissionStatus
  - Call AVCaptureDevice.authorizationStatusForMediaType_("snd") via
    pyobjc AVFoundation.
  - Return one of: GRANTED, DENIED, RESTRICTED, NOT_DETERMINED

request_audio_capture_permission_if_needed() -> PermissionStatus
  - If status is NOT_DETERMINED, call
    AVCaptureDevice.requestAccessForMediaType_completionHandler_("snd", cb)
    and block until the callback fires (use threading.Event).
  - Return the resulting PermissionStatus.

IMPORTANT — TCC / terminal context:
  - The permission dialog will appear attributed to whichever terminal
    application (iTerm2, Ghostty, Terminal.app, etc.) is running this
    Python process. The entitlement is granted to the terminal app, not
    to the Python binary or this script.
  - Document this clearly in README.md: "Audio Capture permission will be
    requested for your terminal emulator. Grant it when prompted. If you
    later run the app from a different terminal, that terminal must also
    be granted permission separately in System Settings → Privacy &
    Security → Audio Capture."
  - If status is DENIED or RESTRICTED after the prompt (or if the user
    previously denied it for this terminal), surface a clear, visible
    banner in the TUI — do NOT silently fail deep in the audio layer.

Integrate into app startup (app.py on_mount):
  1. Call request_audio_capture_permission_if_needed() before any
     CoreAudio calls are made.
  2. Store the result on the app instance as self.audio_permission.
  3. If DENIED or RESTRICTED, mount a PermissionBanner widget at the top
     of the layout (above the tabs) that reads:
       "⚠  Audio Capture permission denied for [terminal name].
        Grant access in System Settings → Privacy & Security → Audio Capture,
        then restart. Per-app controls and VU meters are unavailable.
        Device volume controls remain functional."
     where [terminal name] is read from os.environ.get("TERM_PROGRAM") or
     the parent process name via psutil.
  4. In the DENIED/RESTRICTED state:
       - Disable AppRow controls (grey them out, ignore input).
       - Hide VU meters.
       - Keep DeviceRow and EQPanel functional where possible (device-level
         volume still works without a tap).
  5. If GRANTED, proceed normally and never show the banner.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
AUDIO LAYER  (finetune_tui/audio/)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

core_audio.py
  - Wrap the relevant kAudioHardware* / kAudioDevice* selectors using
    pyobjc's CoreAudio bindings plus ctypes for AudioObjectGetPropertyData /
    AudioObjectSetPropertyData where pyobjc doesn't expose them.
  - Expose thin Python helpers:
      get_property(obj_id, selector, scope, elem) -> bytes
      set_property(obj_id, selector, scope, elem, data: bytes)

devices.py
  - list_output_devices() -> list[AudioDevice]
      AudioDevice: id, name, uid, channel_count, is_default
  - get_default_output_device() -> AudioDevice
  - set_default_output_device(device_id)
  - get_device_volume(device_id) -> float   # 0.0–1.0
  - set_device_volume(device_id, volume)
  - get_device_mute(device_id) -> bool
  - set_device_mute(device_id, muted)
  - register_device_change_callback(cb)     # fires when devices change

apps.py
  - Use NSWorkspace.sharedWorkspace().runningApplications() (AppKit via
    pyobjc) to enumerate running apps.
  - Cross-reference with CoreAudio process tap availability to filter to
    apps currently producing audio.
  - AudioApp: pid, name, bundle_id, icon_name (use first letter as fallback)
  - list_audio_apps() -> list[AudioApp]
  - get_app_volume(pid) -> float    # 0.0–2.0 (supports 200% boost)
  - set_app_volume(pid, volume)
  - get_app_mute(pid) -> bool
  - set_app_mute(pid, muted)
  - get_app_output_device(pid) -> device_id | None
  - set_app_output_device(pid, device_id)
  - get_app_level(pid) -> tuple[float, float]   # L/R RMS for VU meter

process_tap.py
  - AudioProcessTap abstraction using macOS 14 AudioHardwareCreateProcessTap
    (available via pyobjc-framework-CoreAudio >= 10.0 / ctypes fallback).
  - One tap per app pid; start/stop tap; read RMS for VU meter.
  - Guard every tap creation with a permission check: if
    check_audio_capture_permission() != GRANTED, skip tap creation
    entirely and return a NullTap stub that always yields 0.0 levels.
  - If a tap can't be created for any other reason (permission denied,
    sandboxed app, etc.), degrade gracefully and return 0.0 levels.

eq.py
  - Implement a 10-band EQ using AVAudioEngine + AVAudioUnitEQ (pyobjc
    AVFoundation). Insert the EQ node in the tap's audio graph.
  - EQBand: frequency (Hz), gain (dB, -12..+12), bandwidth (octaves)
  - DEFAULT_BANDS = [32, 64, 125, 250, 500, 1000, 2000, 4000, 8000, 16000]
  - PRESETS dict: 20 presets across 5 categories:
      Flat, Bass Boost, Bass Cut, Treble Boost, Treble Cut,
      V-Shape, Anti-V, Vocal Boost, Podcast, Classical,
      Rock, Pop, Jazz, Electronic, Hip-Hop,
      Late Night, Acoustic, Gaming, Cinema, Custom
  - apply_preset(preset_name, pid) — sets gains for that app's EQ
  - set_band(pid, band_idx, gain_db)
  - get_bands(pid) -> list[float]   # 10 gain values

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
STATE  (state.py)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

- Load/save JSON to ~/.config/finetune_tui/state.json on every change.
- Schema:
  {
    "apps": {
      "<bundle_id>": {
        "volume": 1.0,
        "muted": false,
        "output_device_uid": null,
        "eq_preset": "Flat",
        "eq_bands": [0,0,0,0,0,0,0,0,0,0]
      }
    },
    "devices": {
      "<device_uid>": { "volume": 1.0, "muted": false }
    },
    "default_output_uid": null
  }
- Restore persisted settings when an app is detected on launch.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
TUI LAYOUT  (Textual widgets)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

app.py  — FineTuneApp(App)
  CSS_PATH = "app.tcss"
  - compose():
      yield PermissionBanner()   # hidden by default; shown if DENIED
      yield HeaderBar()
      yield TabbedContent:
          TabPane("Apps",    id="tab-apps")    -> AppList
          TabPane("Devices", id="tab-devices") -> DeviceList
          TabPane("EQ",      id="tab-eq")      -> EQPanel

  - on_mount():
      1. Call request_audio_capture_permission_if_needed()
      2. If DENIED/RESTRICTED: show PermissionBanner, disable app-level
         controls
      3. Start set_interval(0.1, self.refresh_audio) worker
  - refresh_audio(): poll list_audio_apps(), post AppListChanged message,
    update VU meters, detect new/removed apps

header_bar.py — HeaderBar(Widget)
  - Title "🎛  FineTune TUI" on the left
  - "Output: [device name]" Select widget on the right for global quick-switch
  - On device select change: call set_default_output_device()

app_row.py — AppRow(Widget):
  Parameters: audio_app: AudioApp
  Layout (horizontal, one row):
    [Icon/letter] [App name 18ch] [VUMeter] [────────slider────────] [vol%]  [🔇] [device Select]
  - Icon: a 2×1 Label with the app's first letter, styled with a color
    derived from the bundle_id hash so each app has a consistent color.
  - VUMeter: VUMeter widget (see below)
  - Slider: Textual Slider, min=0, max=2.0, step=0.01 (supports 200% boost)
    → on_slider_changed: set_app_volume(pid, value); update vol% label
  - Mute toggle Button "🔇"/"🔈": toggles mute, dims the row when muted
  - Device Select: populated with list_output_devices(); calls
    set_app_output_device(pid, device_id) on change
  - When self.app.audio_permission != GRANTED: set all interactive widgets
    to disabled=True and add CSS class "permission-denied" (renders grey).

vu_meter.py — VUMeter(Widget):
  Parameters: pid: int
  - Renders two narrow vertical bars (L / R channels) using Rich bar chars
    (▁▂▃▄▅▆▇█) or Textual ProgressBar.
  - Color: green → yellow → red as level approaches 1.0 (clipping).
  - Updated by the parent refresh_audio() loop via VUMeter.set_level(l, r).
  - When audio_permission != GRANTED: render as two dark/empty bars with
    a "–" label; do not attempt to read levels.

device_row.py — DeviceRow(Widget):
  Parameters: device: AudioDevice
  Layout: [★ default] [Device name] [────────slider────────] [vol%] [🔇]
  - ★ marks default; clicking it calls set_default_output_device()
  - Slider: 0.0–1.0 → set_device_volume()
  - Mute button → set_device_mute()
  - Device controls remain enabled regardless of audio_permission status.

eq_panel.py — EQPanel(Widget):
  - Top: app Select (pick which app's EQ to edit) + preset Select (20 presets)
  - Body: 10 vertical Slider widgets side by side, each labeled with its
    frequency (32Hz … 16kHz) and current gain in dB (-12 to +12).
  - On preset select: apply_preset(); update all sliders to match.
  - On any slider move: set_band(); set preset to "Custom".
  - Reset button: zero all bands.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
STYLING  (app.tcss)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

- Dark theme. Background #1a1a2e, surface #16213e, accent #0f3460,
  highlight #e94560.
- AppRow: alternate row shading; muted rows get opacity 0.5.
- AppRow.permission-denied: all children opacity 0.4, cursor: not-allowed.
- PermissionBanner: background #3a1a1a, border #e94560, bold yellow text,
  full width, 3 rows tall. Hidden (display: none) by default.
- VUMeter bars: green (#00ff88) → yellow (#ffdd00) → red (#ff4444).
- EQ sliders: accent color ticks; frequency labels in dim white.
- Tabs: custom underline style.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
KEYBINDINGS
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

q / Ctrl+C  — quit
1 / 2 / 3   — switch to Apps / Devices / EQ tab
m           — mute/unmute focused app row
r           — reset focused app's EQ to Flat
↑ / ↓       — navigate rows
← / →       — adjust focused slider by 1%
Tab         — move focus between widgets within a row

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
ERROR HANDLING & GRACEFUL DEGRADATION
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

- Never silently swallow audio permission failures. Always surface them
  in the UI as described in the PERMISSIONS CHECK section above.
- If a process tap fails for a non-permission reason (sandboxed app,
  system audio, etc.), show the AppRow in a "limited" state: grey icon,
  empty VU bars, volume slider still functional via device volume.
- All CoreAudio calls wrapped in try/except; errors logged to
  ~/.local/share/finetune_tui/finetune.log (rotating, 1 MB max, 3 backups).
- Log the terminal emulator name (TERM_PROGRAM env var or psutil parent
  process name) at startup so permission troubleshooting is easier.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
README.md  (required sections)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Include the following sections in README.md:

## Permissions
Audio Capture permission will be requested for whichever terminal
emulator (iTerm2, Ghostty, Terminal.app, etc.) is running this script.
The permission is granted to the terminal app, not to Python or this
script specifically. If you later run FineTune TUI from a different
terminal, that terminal must be granted permission separately in:
  System Settings → Privacy & Security → Audio Capture

If you denied the prompt, re-enable it manually in System Settings and
restart the app.

## Requirements
- macOS 14.0 (Sonoma) or later
- Python 3.11+
- Poetry
- Audio Capture permission granted for your terminal emulator

## Install & Run
  git clone ...
  cd finetune_tui
  poetry install
  poetry run finetune-tui

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
ENTRY POINT
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

main.py:
  from finetune_tui.app import FineTuneApp
  def run():
      app = FineTuneApp()
      app.run()
  if __name__ == "__main__":
      run()

pyproject.toml scripts section:
  [tool.poetry.scripts]
  finetune-tui = "finetune_tui.main:run"

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
IMPLEMENTATION ORDER
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

1. Scaffold pyproject.toml + directory structure
2. Implement permissions.py + smoke test (print status to stdout)
3. Implement audio/core_audio.py (thin CoreAudio wrapper + smoke test)
4. Implement audio/devices.py + audio/apps.py (enumerate + get/set volume)
5. Implement audio/process_tap.py (tap creation + RMS level read;
   NullTap stub when permission not granted)
6. Implement audio/eq.py (AVAudioEngine graph + presets)
7. Implement state.py (load/save/restore)
8. Build Textual widgets: PermissionBanner → VUMeter → AppRow →
   DeviceRow → EQPanel → HeaderBar
9. Wire everything in app.py + app.tcss; integrate permission check
   into on_mount startup sequence
10. Add keybindings, logging, README
11. End-to-end test: run from iTerm2, verify permission prompt appears
    attributed to iTerm2, grant it, confirm VU meters and per-app
    sliders work; then test denied path by revoking in System Settings
    and confirming the banner appears and controls disable correctly.
