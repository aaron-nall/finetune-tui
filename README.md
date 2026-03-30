# FineTune TUI

Per-app volume control, output device routing, and a 10-band EQ for macOS — in
your terminal.

## Requirements

- macOS 14.0 (Sonoma) or later
- Python 3.11+
- Poetry
- Audio Capture permission granted for your terminal emulator

## Permissions

Audio Capture permission will be requested for whichever terminal emulator
(iTerm2, Ghostty, Terminal.app, etc.) is running this script. The permission is
granted to the **terminal app**, not to Python or this script specifically.

If you later run FineTune TUI from a different terminal, that terminal must be
granted permission separately in:

> **System Settings → Privacy & Security → Audio Capture**

If you denied the prompt, re-enable it manually in System Settings and restart
the app.

When permission is denied, the TUI will display a prominent banner and disable
per-app controls (volume, mute, VU meters). Device-level volume controls remain
functional.

## Install & Run

```sh
git clone <repo-url>
cd finetune-tui
poetry install
poetry run finetune-tui
```

## Keybindings

| Key        | Action                          |
|------------|---------------------------------|
| `q`        | Quit                            |
| `1` `2` `3`| Switch to Apps / Devices / EQ  |
| `m`        | Mute/unmute focused row         |
| `r`        | Reset focused app's EQ to Flat  |
| `↑` `↓`   | Navigate rows                   |
| `←` `→`   | Adjust focused slider by 1%     |
| `Tab`      | Move focus between widgets      |

## Architecture

```
finetune_tui/
├── main.py              # Entry point
├── app.py               # FineTuneApp — root Textual application
├── app.tcss             # Dark theme CSS
├── permissions.py       # macOS audio capture permission handling
├── state.py             # Persistent JSON state
├── audio/
│   ├── core_audio.py    # Low-level CoreAudio via ctypes
│   ├── devices.py       # Output device enumeration & control
│   ├── apps.py          # Audio-producing app discovery & per-app control
│   ├── process_tap.py   # macOS 14 AudioProcessTap abstraction
│   └── eq.py            # 10-band EQ via AVAudioEngine
└── widgets/
    ├── header_bar.py    # Title + global device quick-switch
    ├── app_row.py       # Per-app row: icon, name, VU, slider, mute, device
    ├── device_row.py    # Per-device row: default star, name, slider, mute
    ├── vu_meter.py      # Animated 2-channel VU bar
    └── eq_panel.py      # 10-band EQ with 20 presets
```
