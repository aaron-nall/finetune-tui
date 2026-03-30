"""10-band parametric EQ using AVAudioEngine + AVAudioUnitEQ.

Provides 20 presets across 5 categories and per-app EQ control.
Band gains are applied to the AVAudioUnitEQ node that lives inside the
process tap's AVAudioEngine (see process_tap.py).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# EQ Band definition
# ---------------------------------------------------------------------------

DEFAULT_BANDS = [32, 64, 125, 250, 500, 1000, 2000, 4000, 8000, 16000]
NUM_BANDS = len(DEFAULT_BANDS)


@dataclass
class EQBand:
    frequency: float  # Hz
    gain: float = 0.0  # dB, -12..+12
    bandwidth: float = 1.0  # octaves


# ---------------------------------------------------------------------------
# Presets — 20 across 5 categories
# ---------------------------------------------------------------------------

# Gains indexed by band: [32, 64, 125, 250, 500, 1k, 2k, 4k, 8k, 16k]
PRESETS: dict[str, list[float]] = {
    # --- Neutral ---
    "Flat":           [0, 0, 0, 0, 0, 0, 0, 0, 0, 0],
    # --- Bass ---
    "Bass Boost":     [8, 6, 4, 2, 0, 0, 0, 0, 0, 0],
    "Bass Cut":       [-8, -6, -4, -2, 0, 0, 0, 0, 0, 0],
    # --- Treble ---
    "Treble Boost":   [0, 0, 0, 0, 0, 0, 2, 4, 6, 8],
    "Treble Cut":     [0, 0, 0, 0, 0, 0, -2, -4, -6, -8],
    # --- Shape ---
    "V-Shape":        [6, 4, 2, 0, -2, -2, 0, 2, 4, 6],
    "Anti-V":         [-4, -2, 0, 2, 4, 4, 2, 0, -2, -4],
    # --- Voice ---
    "Vocal Boost":    [-2, -1, 0, 2, 4, 4, 3, 1, 0, -1],
    "Podcast":        [-3, -2, 0, 3, 5, 5, 3, 1, 0, -2],
    # --- Genre ---
    "Classical":      [0, 0, 0, 0, 0, 0, -1, -2, -2, -4],
    "Rock":           [5, 4, 2, 0, -1, 0, 2, 4, 5, 5],
    "Pop":            [-1, 1, 3, 4, 3, 0, -1, 1, 2, 3],
    "Jazz":           [3, 2, 0, 2, -1, -1, 0, 2, 3, 4],
    "Electronic":     [6, 5, 2, 0, -2, 0, 2, 4, 5, 6],
    "Hip-Hop":        [7, 6, 4, 2, 0, 0, 1, 0, 2, 3],
    # --- Situational ---
    "Late Night":     [4, 3, 1, 0, -1, -1, 0, -2, -3, -4],
    "Acoustic":       [2, 1, 0, 1, 2, 2, 1, 2, 3, 2],
    "Gaming":         [5, 4, 1, 0, -1, 0, 3, 5, 4, 3],
    "Cinema":         [6, 5, 3, 1, 0, 0, 1, 3, 4, 5],
    "Custom":         [0, 0, 0, 0, 0, 0, 0, 0, 0, 0],
}

PRESET_NAMES = list(PRESETS.keys())

# ---------------------------------------------------------------------------
# Per-app EQ state (band gains + preset name; the actual AVAudioUnitEQ node
# lives in the process tap — see process_tap.TapState.eq_node)
# ---------------------------------------------------------------------------


@dataclass
class _AppEQ:
    bands: list[float] = field(default_factory=lambda: [0.0] * NUM_BANDS)
    preset: str = "Flat"


_app_eqs: dict[int, _AppEQ] = {}


def _ensure_eq(pid: int) -> _AppEQ:
    if pid not in _app_eqs:
        _app_eqs[pid] = _AppEQ()
    return _app_eqs[pid]


def _apply_eq_to_node(pid: int, eq_state: _AppEQ) -> None:
    """Push current band gains to the audio pipeline.

    TODO: Implement EQ processing in the IO proc callback (biquad filters).
    Currently a no-op — gains are stored but not applied to audio.
    """
    pass


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def apply_preset(preset_name: str, pid: int) -> None:
    """Set gains for an app's EQ from a preset."""
    gains = PRESETS.get(preset_name)
    if gains is None:
        logger.warning("Unknown preset: %s", preset_name)
        return

    eq_state = _ensure_eq(pid)
    eq_state.bands = list(gains)
    eq_state.preset = preset_name
    _apply_eq_to_node(pid, eq_state)
    logger.debug("Applied preset '%s' to PID %d", preset_name, pid)


def set_band(pid: int, band_idx: int, gain_db: float) -> None:
    """Set a single EQ band gain for an app."""
    gain_db = max(-12.0, min(12.0, gain_db))
    eq_state = _ensure_eq(pid)
    if 0 <= band_idx < NUM_BANDS:
        eq_state.bands[band_idx] = gain_db
        eq_state.preset = "Custom"
        _apply_eq_to_node(pid, eq_state)


def get_bands(pid: int) -> list[float]:
    """Get the 10 gain values for an app's EQ."""
    return list(_ensure_eq(pid).bands)


def get_preset(pid: int) -> str:
    """Get the current preset name for an app's EQ."""
    return _ensure_eq(pid).preset


def reset_eq(pid: int) -> None:
    """Reset an app's EQ to flat."""
    apply_preset("Flat", pid)


def restore_eq_state(pid: int, preset: str, bands: list[float]) -> None:
    """Restore persisted EQ state for an app."""
    eq_state = _ensure_eq(pid)
    eq_state.preset = preset
    eq_state.bands = bands[:NUM_BANDS] + [0.0] * max(0, NUM_BANDS - len(bands))
    _apply_eq_to_node(pid, eq_state)
