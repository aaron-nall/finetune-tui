"""Custom horizontal volume slider widget for Textual."""

from __future__ import annotations

from rich.text import Text
from textual.message import Message
from textual.reactive import reactive
from textual.widget import Widget


# Full/empty block characters
_FULL = "\u2588"
_HALF = "\u258c"
_EMPTY = "\u2500"


class VolumeSlider(Widget, can_focus=True):
    """A horizontal volume slider rendered with block characters."""

    DEFAULT_CSS = """
    VolumeSlider {
        width: 1fr;
        min-width: 10;
        height: 1;
    }
    VolumeSlider:focus {
        text-style: bold;
    }
    """

    class Changed(Message):
        def __init__(self, slider: VolumeSlider, value: int) -> None:
            super().__init__()
            self.slider = slider
            self.value = value

    value: reactive[int] = reactive(100)
    min_value: int = 0
    max_value: int = 100
    step: int = 1

    def __init__(
        self,
        min: int = 0,
        max: int = 100,
        value: int = 100,
        step: int = 1,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self.min_value = min
        self.max_value = max
        self.value = value
        self.step = step

    def render(self) -> Text:
        width = max(self.size.width, 1)
        ratio = (self.value - self.min_value) / max(self.max_value - self.min_value, 1)
        filled_exact = ratio * width
        filled = int(filled_exact)
        remainder = filled_exact - filled

        text = Text()
        # Color based on position
        if ratio < 0.6:
            color = "#00cc66"
        elif ratio < 0.85:
            color = "#ccaa00"
        else:
            color = "#cc4444"

        track_color = "#333344"
        text.append(_FULL * filled, style=color)
        if remainder >= 0.5 and filled < width:
            text.append(_HALF, style=color)
            empty = width - filled - 1
        else:
            empty = width - filled
        text.append(_EMPTY * max(empty, 0), style=track_color)
        return text

    def watch_value(self, old_value: int, new_value: int) -> None:
        if old_value != new_value:
            self.post_message(self.Changed(self, new_value))

    def _adjust(self, delta: int) -> None:
        new = max(self.min_value, min(self.max_value, self.value + delta))
        self.value = new

    def on_key(self, event) -> None:
        if event.key == "left":
            self._adjust(-self.step)
            event.stop()
        elif event.key == "right":
            self._adjust(self.step)
            event.stop()
        elif event.key == "home":
            self.value = self.min_value
            event.stop()
        elif event.key == "end":
            self.value = self.max_value
            event.stop()

    def on_mouse_down(self, event) -> None:
        self._set_from_x(event.x)

    def on_mouse_move(self, event) -> None:
        if event.button != 0:
            self._set_from_x(event.x)

    def _set_from_x(self, x: int) -> None:
        width = max(self.size.width, 1)
        ratio = max(0.0, min(1.0, x / width))
        self.value = int(self.min_value + ratio * (self.max_value - self.min_value))
