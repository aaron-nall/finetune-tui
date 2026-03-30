"""Persistent JSON state at ~/.config/finetune_tui/state.json."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

STATE_DIR = Path.home() / ".config" / "finetune_tui"
STATE_FILE = STATE_DIR / "state.json"

_DEFAULT_STATE: dict[str, Any] = {
    "apps": {},
    "devices": {},
    "default_output_uid": None,
}


def _ensure_dir() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)


def load_state() -> dict[str, Any]:
    """Load state from disk, returning default state if not found."""
    try:
        if STATE_FILE.exists():
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            # Merge with defaults for forward compatibility
            merged = dict(_DEFAULT_STATE)
            merged.update(data)
            return merged
    except Exception:
        logger.exception("Failed to load state from %s", STATE_FILE)
    return dict(_DEFAULT_STATE)


def save_state(state: dict[str, Any]) -> None:
    """Save state to disk."""
    try:
        _ensure_dir()
        STATE_FILE.write_text(
            json.dumps(state, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    except Exception:
        logger.exception("Failed to save state to %s", STATE_FILE)


def get_app_state(state: dict[str, Any], bundle_id: str) -> dict[str, Any]:
    """Get persisted state for an app by bundle ID."""
    return state.get("apps", {}).get(bundle_id, {})


def set_app_state(
    state: dict[str, Any],
    bundle_id: str,
    volume: float = 1.0,
    muted: bool = False,
    output_device_uid: str | None = None,
    eq_preset: str = "Flat",
    eq_bands: list[float] | None = None,
) -> None:
    """Update persisted state for an app and save."""
    if "apps" not in state:
        state["apps"] = {}
    state["apps"][bundle_id] = {
        "volume": volume,
        "muted": muted,
        "output_device_uid": output_device_uid,
        "eq_preset": eq_preset,
        "eq_bands": eq_bands or [0] * 10,
    }
    save_state(state)


def get_device_state(state: dict[str, Any], device_uid: str) -> dict[str, Any]:
    """Get persisted state for a device by UID."""
    return state.get("devices", {}).get(device_uid, {})


def set_device_state(
    state: dict[str, Any],
    device_uid: str,
    volume: float = 1.0,
    muted: bool = False,
) -> None:
    """Update persisted state for a device and save."""
    if "devices" not in state:
        state["devices"] = {}
    state["devices"][device_uid] = {
        "volume": volume,
        "muted": muted,
    }
    save_state(state)
