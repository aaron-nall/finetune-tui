"""One row per audio-producing app: icon, name, VU meter, volume slider, mute, device selector."""

from __future__ import annotations

import hashlib

from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.message import Message
from textual.widget import Widget
from textual.widgets import Button, Label, Select

from finetune_tui.audio.apps import AudioApp
from finetune_tui.widgets.volume_slider import VolumeSlider
from finetune_tui.widgets.vu_meter import VUMeter


def _color_for_bundle(bundle_id: str) -> str:
    """Generate a consistent color from a bundle ID hash."""
    h = hashlib.md5(bundle_id.encode()).hexdigest()
    r = int(h[:2], 16) | 0x40
    g = int(h[2:4], 16) | 0x40
    b = int(h[4:6], 16) | 0x40
    return f"#{r:02x}{g:02x}{b:02x}"


class AppRow(Widget):
    """A row representing one audio-producing application."""

    DEFAULT_CSS = """
    AppRow {
        height: 3;
        padding: 0 1;
    }
    AppRow Horizontal {
        width: 100%;
        height: 100%;
        align: left middle;
    }
    AppRow .app-icon {
        width: 3;
        height: 1;
        content-align: center middle;
        text-style: bold;
    }
    AppRow .app-name {
        width: 18;
        padding: 0 1;
        overflow: hidden;
    }
    AppRow VolumeSlider {
        width: 1fr;
        min-width: 20;
    }
    AppRow .vol-label {
        width: 5;
        content-align: right middle;
    }
    AppRow .mute-btn {
        width: 4;
        min-width: 4;
    }
    AppRow Select {
        width: 20;
    }
    AppRow.muted {
        opacity: 0.5;
    }
    AppRow.permission-denied {
        opacity: 0.4;
    }
    AppRow.row-even {
        background: #16213e;
    }
    AppRow.row-odd {
        background: #1a1a2e;
    }
    """

    class VolumeChanged(Message):
        def __init__(self, pid: int, volume: float) -> None:
            super().__init__()
            self.pid = pid
            self.volume = volume

    class MuteToggled(Message):
        def __init__(self, pid: int, muted: bool) -> None:
            super().__init__()
            self.pid = pid
            self.muted = muted

    class DeviceChanged(Message):
        def __init__(self, pid: int, device_id: int) -> None:
            super().__init__()
            self.pid = pid
            self.device_id = device_id

    def __init__(self, audio_app: AudioApp, row_index: int = 0, **kwargs) -> None:
        super().__init__(**kwargs)
        self.audio_app = audio_app
        self.row_index = row_index
        self._muted = False
        self._initializing = True

    def compose(self) -> ComposeResult:
        color = _color_for_bundle(self.audio_app.bundle_id)
        with Horizontal():
            yield Label(
                self.audio_app.icon_name,
                classes="app-icon",
            )
            yield Label(
                self.audio_app.name[:18],
                classes="app-name",
            )
            yield VUMeter(pid=self.audio_app.pid, id=f"vu-{self.audio_app.pid}")
            yield VolumeSlider(
                min=0, max=200, value=100, step=1,
                id=f"vol-{self.audio_app.pid}",
            )
            yield Label("100%", classes="vol-label", id=f"vol-label-{self.audio_app.pid}")
            yield Button("\U0001f508", classes="mute-btn", id=f"mute-{self.audio_app.pid}")
            yield Select(
                [], allow_blank=True,
                id=f"dev-{self.audio_app.pid}",
            )

    def on_mount(self) -> None:
        self.add_class(f"row-{'even' if self.row_index % 2 == 0 else 'odd'}")
        self._refresh_devices()
        # Set icon color
        try:
            icon = self.query_one(".app-icon", Label)
            color = _color_for_bundle(self.audio_app.bundle_id)
            icon.styles.color = color
        except Exception:
            pass
        # Sync slider and mute button with actual backend state (which may
        # have been populated by restore_app_state before this widget mounted).
        try:
            from finetune_tui.audio.apps import get_app_mute, get_app_volume

            pid = self.audio_app.pid
            vol = get_app_volume(pid)
            muted = get_app_mute(pid)

            slider = self.query_one(f"#vol-{pid}", VolumeSlider)
            slider.value = int(vol * 100)

            label = self.query_one(f"#vol-label-{pid}", Label)
            label.update(f"{int(vol * 100)}%")

            self._muted = muted
            if muted:
                btn = self.query_one(f"#mute-{pid}", Button)
                btn.label = "\U0001f507"
                self.add_class("muted")
        except Exception:
            pass
        # Defer clearing the flag so queued Changed messages from the
        # slider update above are still suppressed (they're async).
        self.call_later(self._finish_init)

    def _finish_init(self) -> None:
        self._initializing = False

    def _refresh_devices(self) -> None:
        try:
            from finetune_tui.audio.devices import list_output_devices
            devices = list_output_devices()
            options = [(d.name, d.id) for d in devices]
            select = self.query_one(f"#dev-{self.audio_app.pid}", Select)
            select.set_options(options)
        except Exception:
            pass

    def on_volume_slider_changed(self, event: VolumeSlider.Changed) -> None:
        if event.slider.id == f"vol-{self.audio_app.pid}":
            volume = event.value / 100.0  # 0-200 -> 0.0-2.0
            try:
                label = self.query_one(f"#vol-label-{self.audio_app.pid}", Label)
                label.update(f"{event.value}%")
            except Exception:
                pass
            if not self._initializing:
                self.post_message(self.VolumeChanged(self.audio_app.pid, volume))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == f"mute-{self.audio_app.pid}":
            self._muted = not self._muted
            event.button.label = "\U0001f507" if self._muted else "\U0001f508"
            if self._muted:
                self.add_class("muted")
            else:
                self.remove_class("muted")
            self.post_message(self.MuteToggled(self.audio_app.pid, self._muted))

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id == f"dev-{self.audio_app.pid}" and event.value is not None:
            self.post_message(self.DeviceChanged(self.audio_app.pid, event.value))

    def set_permission_denied(self) -> None:
        """Grey out all controls when permission is denied."""
        self.add_class("permission-denied")
        for widget in self.query("VolumeSlider, Button, Select"):
            widget.disabled = True
        for vu in self.query(VUMeter):
            vu.disabled = True
