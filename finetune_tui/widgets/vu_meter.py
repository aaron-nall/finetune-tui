"""Animated 2-channel VU bar widget."""

from __future__ import annotations

from rich.text import Text
from textual.widget import Widget
from textual.reactive import reactive


# Block characters for bar rendering (8 levels)
_BLOCKS = " \u2581\u2582\u2583\u2584\u2585\u2586\u2587\u2588"


def _bar_char(level: float) -> str:
    """Return a block character for a 0.0-1.0 level."""
    idx = int(max(0.0, min(1.0, level)) * 8)
    idx = min(idx, len(_BLOCKS) - 1)
    return _BLOCKS[idx]


def _bar_color(level: float) -> str:
    """Return color based on level: green -> yellow -> red."""
    if level < 0.6:
        return "#00ff88"
    elif level < 0.85:
        return "#ffdd00"
    else:
        return "#ff4444"


class VUMeter(Widget):
    """Two-channel VU meter rendered as vertical block characters."""

    DEFAULT_CSS = """
    VUMeter {
        width: 4;
        height: 1;
        min-width: 4;
    }
    VUMeter.disabled {
        opacity: 0.3;
    }
    """

    level_left: reactive[float] = reactive(0.0)
    level_right: reactive[float] = reactive(0.0)
    disabled: reactive[bool] = reactive(False)

    def __init__(self, pid: int = 0, **kwargs) -> None:
        super().__init__(**kwargs)
        self.pid = pid

    def set_level(self, left: float, right: float) -> None:
        """Update the VU meter levels."""
        self.level_left = left
        self.level_right = right

    def render(self) -> Text:
        if self.disabled:
            return Text("\u2013 \u2013", style="dim")

        l_char = _bar_char(self.level_left)
        r_char = _bar_char(self.level_right)
        l_color = _bar_color(self.level_left)
        r_color = _bar_color(self.level_right)

        text = Text()
        text.append(l_char, style=l_color)
        text.append(" ")
        text.append(r_char, style=r_color)
        return text

    def watch_level_left(self) -> None:
        self.refresh()

    def watch_level_right(self) -> None:
        self.refresh()
