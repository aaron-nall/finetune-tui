"""10-band EQ panel with preset selector and per-band sliders."""

from __future__ import annotations

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.widget import Widget
from textual.widgets import Button, Label, Select

from finetune_tui.widgets.volume_slider import VolumeSlider

from finetune_tui.audio.eq import (
    DEFAULT_BANDS,
    NUM_BANDS,
    PRESET_NAMES,
    apply_preset,
    get_bands,
    get_preset,
    set_band,
    reset_eq,
)


def _freq_label(freq: int) -> str:
    """Format frequency for display."""
    if freq >= 1000:
        return f"{freq // 1000}k"
    return str(freq)


class EQPanel(Widget):
    """10-band equalizer with app selector and preset selector."""

    DEFAULT_CSS = """
    EQPanel {
        layout: vertical;
        height: 1fr;
        padding: 1 2;
    }
    EQPanel .eq-top-bar {
        height: 3;
        padding: 0 0 1 0;
    }
    EQPanel .eq-top-bar Label {
        padding: 0 1;
        content-align: left middle;
    }
    EQPanel .eq-top-bar Select {
        width: 25;
    }
    EQPanel .eq-top-bar Button {
        width: 10;
    }
    EQPanel .eq-bands {
        height: 1fr;
    }
    EQPanel .eq-band {
        width: 1fr;
        height: 100%;
        align: center middle;
    }
    EQPanel .eq-band VolumeSlider {
        width: 1fr;
        height: 1;
    }
    EQPanel .eq-band .band-freq {
        width: auto;
        height: 1;
        content-align: center middle;
        color: #808090;
    }
    EQPanel .eq-band .band-gain {
        width: auto;
        height: 1;
        content-align: center middle;
        color: #c0c0d0;
    }
    """

    class BandChanged(Message):
        def __init__(self, pid: int, band_idx: int, gain_db: float) -> None:
            super().__init__()
            self.pid = pid
            self.band_idx = band_idx
            self.gain_db = gain_db

    class PresetChanged(Message):
        def __init__(self, pid: int, preset: str) -> None:
            super().__init__()
            self.pid = pid
            self.preset = preset

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._current_pid: int | None = None

    def compose(self) -> ComposeResult:
        with Horizontal(classes="eq-top-bar"):
            yield Label("App:")
            yield Select([], id="eq-app-select", allow_blank=True)
            yield Label("Preset:")
            yield Select(
                [(name, name) for name in PRESET_NAMES],
                id="eq-preset-select",
                value="Flat",
                allow_blank=False,
            )
            yield Button("Reset", id="eq-reset-btn")

        with Horizontal(classes="eq-bands"):
            for i, freq in enumerate(DEFAULT_BANDS):
                with Vertical(classes="eq-band"):
                    yield Label("+12", classes="band-gain", id=f"eq-gain-{i}")
                    yield VolumeSlider(
                        min=0, max=240, value=120, step=1,
                        id=f"eq-slider-{i}",
                    )
                    yield Label(_freq_label(freq), classes="band-freq")

    def refresh_app_list(self, apps: list[tuple[str, int]]) -> None:
        """Update the app selector with current audio apps."""
        try:
            select = self.query_one("#eq-app-select", Select)
            select.set_options(apps)
            if self._current_pid is None and apps:
                select.value = apps[0][1]
                self._current_pid = apps[0][1]
        except Exception:
            pass

    def _update_sliders_from_pid(self) -> None:
        """Sync slider positions with current app's EQ bands."""
        if self._current_pid is None:
            return
        bands = get_bands(self._current_pid)
        preset = get_preset(self._current_pid)
        for i, gain in enumerate(bands):
            try:
                slider = self.query_one(f"#eq-slider-{i}", VolumeSlider)
                # Map -12..+12 dB to 0..240 slider range
                slider.value = int((gain + 12) * 10)
                label = self.query_one(f"#eq-gain-{i}", Label)
                label.update(f"{gain:+.0f}")
            except Exception:
                pass
        try:
            preset_select = self.query_one("#eq-preset-select", Select)
            preset_select.value = preset
        except Exception:
            pass

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id == "eq-app-select":
            if event.value is not None:
                self._current_pid = event.value
                self._update_sliders_from_pid()
        elif event.select.id == "eq-preset-select":
            if event.value is not None and self._current_pid is not None:
                apply_preset(event.value, self._current_pid)
                self._update_sliders_from_pid()
                self.post_message(self.PresetChanged(self._current_pid, event.value))

    def on_volume_slider_changed(self, event: VolumeSlider.Changed) -> None:
        for i in range(NUM_BANDS):
            if event.slider.id == f"eq-slider-{i}":
                # Map 0..240 slider range to -12..+12 dB
                gain_db = (event.value / 10.0) - 12.0
                try:
                    label = self.query_one(f"#eq-gain-{i}", Label)
                    label.update(f"{gain_db:+.0f}")
                except Exception:
                    pass
                if self._current_pid is not None:
                    set_band(self._current_pid, i, gain_db)
                    # Update preset to Custom
                    try:
                        preset_select = self.query_one("#eq-preset-select", Select)
                        preset_select.value = "Custom"
                    except Exception:
                        pass
                    self.post_message(self.BandChanged(self._current_pid, i, gain_db))
                break

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "eq-reset-btn" and self._current_pid is not None:
            reset_eq(self._current_pid)
            self._update_sliders_from_pid()
