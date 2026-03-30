"""One row per output device: default marker, name, volume slider, mute."""

from __future__ import annotations

from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.message import Message
from textual.widget import Widget
from textual.widgets import Button, Label

from finetune_tui.audio.devices import AudioDevice
from finetune_tui.widgets.volume_slider import VolumeSlider


class DeviceRow(Widget):
    """A row representing one audio output device."""

    DEFAULT_CSS = """
    DeviceRow {
        height: 3;
        padding: 0 1;
    }
    DeviceRow Horizontal {
        width: 100%;
        height: 100%;
        align: left middle;
    }
    DeviceRow .default-star {
        width: 3;
        content-align: center middle;
        min-width: 3;
    }
    DeviceRow .default-star.is-default {
        color: #ffdd00;
    }
    DeviceRow .device-name {
        width: 25;
        padding: 0 1;
        overflow: hidden;
    }
    DeviceRow VolumeSlider {
        width: 1fr;
        min-width: 20;
    }
    DeviceRow .vol-label {
        width: 5;
        content-align: right middle;
    }
    DeviceRow .mute-btn {
        width: 4;
        min-width: 4;
    }
    DeviceRow.row-even {
        background: #16213e;
    }
    DeviceRow.row-odd {
        background: #1a1a2e;
    }
    """

    class VolumeChanged(Message):
        def __init__(self, device_id: int, volume: float) -> None:
            super().__init__()
            self.device_id = device_id
            self.volume = volume

    class MuteToggled(Message):
        def __init__(self, device_id: int, muted: bool) -> None:
            super().__init__()
            self.device_id = device_id
            self.muted = muted

    class SetDefault(Message):
        def __init__(self, device_id: int) -> None:
            super().__init__()
            self.device_id = device_id

    def __init__(self, device: AudioDevice, row_index: int = 0, **kwargs) -> None:
        super().__init__(**kwargs)
        self.device = device
        self.row_index = row_index
        self._muted = False

    def compose(self) -> ComposeResult:
        with Horizontal():
            star_cls = "default-star is-default" if self.device.is_default else "default-star"
            yield Button(
                "\u2605" if self.device.is_default else "\u2606",
                classes=star_cls,
                id=f"star-{self.device.id}",
            )
            yield Label(self.device.name[:25], classes="device-name")
            yield VolumeSlider(
                min=0, max=100, value=100, step=1,
                id=f"devvol-{self.device.id}",
            )
            yield Label("100%", classes="vol-label", id=f"devvol-label-{self.device.id}")
            yield Button("\U0001f508", classes="mute-btn", id=f"devmute-{self.device.id}")

    def on_mount(self) -> None:
        self.add_class(f"row-{'even' if self.row_index % 2 == 0 else 'odd'}")
        # Read current device volume
        try:
            from finetune_tui.audio.devices import get_device_volume, get_device_mute
            vol = get_device_volume(self.device.id)
            muted = get_device_mute(self.device.id)
            slider = self.query_one(f"#devvol-{self.device.id}", VolumeSlider)
            slider.value = int(vol * 100)
            label = self.query_one(f"#devvol-label-{self.device.id}", Label)
            label.update(f"{int(vol * 100)}%")
            self._muted = muted
            if muted:
                btn = self.query_one(f"#devmute-{self.device.id}", Button)
                btn.label = "\U0001f507"
        except Exception:
            pass

    def on_volume_slider_changed(self, event: VolumeSlider.Changed) -> None:
        if event.slider.id == f"devvol-{self.device.id}":
            volume = event.value / 100.0
            try:
                label = self.query_one(f"#devvol-label-{self.device.id}", Label)
                label.update(f"{event.value}%")
            except Exception:
                pass
            self.post_message(self.VolumeChanged(self.device.id, volume))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == f"devmute-{self.device.id}":
            self._muted = not self._muted
            event.button.label = "\U0001f507" if self._muted else "\U0001f508"
            self.post_message(self.MuteToggled(self.device.id, self._muted))
        elif event.button.id == f"star-{self.device.id}":
            self.post_message(self.SetDefault(self.device.id))
