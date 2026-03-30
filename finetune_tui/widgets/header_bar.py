"""Top header bar with title and global device quick-switch."""

from __future__ import annotations

from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.widget import Widget
from textual.widgets import Label, Select


class HeaderBar(Widget):
    """Top bar: title on the left, output device selector on the right."""

    DEFAULT_CSS = """
    HeaderBar {
        dock: top;
        height: 3;
        background: #0f3460;
        padding: 0 2;
    }
    HeaderBar Horizontal {
        width: 100%;
        height: 100%;
        align: center middle;
    }
    HeaderBar .title {
        width: 1fr;
        content-align: left middle;
        color: #e0e0ff;
        text-style: bold;
    }
    HeaderBar .device-label {
        width: auto;
        padding: 0 1;
        content-align: right middle;
        color: #a0a0c0;
    }
    HeaderBar Select {
        width: 30;
    }
    """

    def compose(self) -> ComposeResult:
        with Horizontal():
            yield Label("\U0001f39b  FineTune TUI", classes="title")
            yield Label("Output:", classes="device-label")
            yield Select([], id="global-device-select", allow_blank=True)

    def on_mount(self) -> None:
        self._refresh_devices()

    def _refresh_devices(self) -> None:
        """Populate device selector."""
        try:
            from finetune_tui.audio.devices import list_output_devices
            devices = list_output_devices()
            options = [(d.name, d.id) for d in devices]
            default = next((d.id for d in devices if d.is_default), None)
            select = self.query_one("#global-device-select", Select)
            select.set_options(options)
            if default is not None:
                select.value = default
        except Exception:
            pass

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id == "global-device-select" and event.value is not None:
            try:
                from finetune_tui.audio.devices import set_default_output_device
                set_default_output_device(event.value)
            except Exception:
                pass

    def refresh_devices(self) -> None:
        """Public method to re-populate the device list."""
        self._refresh_devices()
