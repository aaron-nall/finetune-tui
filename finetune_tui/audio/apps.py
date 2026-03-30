"""Discover running apps that are producing audio and control per-app volume."""

from __future__ import annotations

import ctypes
import ctypes.util
import logging
import struct
from dataclasses import dataclass, field

from finetune_tui.audio import core_audio as ca

logger = logging.getLogger(__name__)


@dataclass
class AudioApp:
    pid: int
    name: str
    bundle_id: str
    icon_name: str  # first letter fallback


# ---------------------------------------------------------------------------
# Per-app volume/mute/routing state  (managed in-process via process taps)
# ---------------------------------------------------------------------------

@dataclass
class _AppState:
    volume: float = 1.0
    muted: bool = False
    output_device_id: int | None = None


_app_states: dict[int, _AppState] = {}


def _ensure_state(pid: int) -> _AppState:
    if pid not in _app_states:
        _app_states[pid] = _AppState()
    return _app_states[pid]


# ---------------------------------------------------------------------------
# AudioHardwareCreateProcessTap constants (macOS 14+)
# ---------------------------------------------------------------------------

try:
    from CoreAudio import (  # type: ignore[import-untyped]
        kAudioHardwarePropertyProcessObjectList,
        kAudioProcessPropertyPID,
    )
except ImportError:
    import struct as _struct
    def _fourcc(s: str) -> int:
        return _struct.unpack(">I", s.encode("ascii"))[0]
    kAudioHardwarePropertyProcessObjectList = _fourcc("pro#")
    kAudioProcessPropertyPID = _fourcc("ppid")

# CATapDescription constants
kAudioHardwarePropertyTapList = 0x74617023             # 'tap#'


def _get_audio_process_ids() -> list[int]:
    """Get AudioObject IDs representing audio processes (macOS 14+)."""
    try:
        size = ca.get_property_size(
            ca.kAudioObjectSystemObject,
            kAudioHardwarePropertyProcessObjectList,
        )
        if size == 0:
            return []
        raw = ca.get_property(
            ca.kAudioObjectSystemObject,
            kAudioHardwarePropertyProcessObjectList,
            size=size,
        )
        count = size // 4
        return list(struct.unpack(f"<{count}I", raw))
    except OSError:
        return []


def _get_process_pid(process_object_id: int) -> int:
    """Get the PID from an AudioProcessObject."""
    try:
        return ca.get_property_u32(process_object_id, kAudioProcessPropertyPID)
    except OSError:
        return 0


def list_audio_apps() -> list[AudioApp]:
    """Return a list of apps currently producing audio."""
    apps: list[AudioApp] = []
    seen_pids: set[int] = set()

    # Try macOS 14+ AudioProcessObject API
    for proc_obj in _get_audio_process_ids():
        pid = _get_process_pid(proc_obj)
        if pid <= 0 or pid in seen_pids:
            continue
        seen_pids.add(pid)

        # Look up app info via AppKit
        app_info = _get_app_info(pid)
        if app_info:
            apps.append(app_info)

    # If no process objects, fallback to NSWorkspace enumeration
    if not apps:
        apps = _list_apps_via_nsworkspace()

    return apps


def _get_app_info(pid: int) -> AudioApp | None:
    """Get app info for a PID via AppKit."""
    try:
        from AppKit import NSRunningApplication  # type: ignore[import-untyped]
        app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
        if app is None:
            return None
        name = str(app.localizedName() or f"PID {pid}")
        bundle_id = str(app.bundleIdentifier() or "")
        icon_name = name[0].upper() if name else "?"
        return AudioApp(pid=pid, name=name, bundle_id=bundle_id, icon_name=icon_name)
    except Exception:
        logger.debug("Could not get app info for PID %d", pid)
        return None


def _list_apps_via_nsworkspace() -> list[AudioApp]:
    """Fallback: list running apps via NSWorkspace (no audio filtering)."""
    try:
        from AppKit import NSWorkspace  # type: ignore[import-untyped]
        workspace = NSWorkspace.sharedWorkspace()
        running = workspace.runningApplications()
        apps: list[AudioApp] = []
        for app in running:
            # Only include regular apps (not background agents)
            if app.activationPolicy() == 0:  # NSApplicationActivationPolicyRegular
                pid = app.processIdentifier()
                name = str(app.localizedName() or f"PID {pid}")
                bundle_id = str(app.bundleIdentifier() or "")
                icon_name = name[0].upper() if name else "?"
                apps.append(AudioApp(
                    pid=pid, name=name, bundle_id=bundle_id, icon_name=icon_name,
                ))
        return apps
    except Exception:
        logger.exception("Failed to list apps via NSWorkspace")
        return []


# ---------------------------------------------------------------------------
# Per-app volume / mute / routing API
# ---------------------------------------------------------------------------

def get_app_volume(pid: int) -> float:
    """Get app volume (0.0-2.0)."""
    return _ensure_state(pid).volume


def set_app_volume(pid: int, volume: float) -> None:
    """Set app volume (0.0-2.0).  Creates a tap on first call."""
    _ensure_state(pid).volume = max(0.0, min(2.0, volume))
    from finetune_tui.audio.process_tap import ensure_tap, update_tap_volume
    ensure_tap(pid)
    update_tap_volume(pid, _ensure_state(pid).volume, _ensure_state(pid).muted)


def get_app_mute(pid: int) -> bool:
    """Get app mute state."""
    return _ensure_state(pid).muted


def set_app_mute(pid: int, muted: bool) -> None:
    """Set app mute state.  Creates a tap on first call."""
    _ensure_state(pid).muted = muted
    from finetune_tui.audio.process_tap import ensure_tap, update_tap_volume
    ensure_tap(pid)
    update_tap_volume(pid, _ensure_state(pid).volume, _ensure_state(pid).muted)


def get_app_output_device(pid: int) -> int | None:
    """Get per-app output device override (None = system default)."""
    return _ensure_state(pid).output_device_id


def set_app_output_device(pid: int, device_id: int | None) -> None:
    """Set per-app output device override."""
    _ensure_state(pid).output_device_id = device_id


def get_app_level(pid: int) -> tuple[float, float]:
    """Get L/R RMS levels for VU meter."""
    from finetune_tui.audio.process_tap import get_tap_levels
    return get_tap_levels(pid)


def restore_app_state(pid: int, volume: float, muted: bool,
                      output_device_uid: str | None, bundle_id: str) -> None:
    """Restore persisted state for an app.

    Only stores the values in memory.  The process tap (which mutes the
    original audio) is created lazily the first time the user interacts
    with a control, avoiding a system-wide audio cut on startup.
    """
    state = _ensure_state(pid)
    state.volume = volume
    state.muted = muted
    # Device UID -> ID resolution would happen here
    logger.debug("Restored state for %s (pid=%d): vol=%.2f muted=%s",
                 bundle_id, pid, volume, muted)


def get_app_pids_by_bundle(bundle_id: str) -> list[int]:
    """Get PIDs of running apps matching the given bundle ID.

    Args:
        bundle_id: macOS app bundle ID (e.g., 'com.apple.Music')

    Returns:
        List of PIDs, or empty list if no matching app found.
    """
    apps = list_audio_apps()
    return [app.pid for app in apps if app.bundle_id == bundle_id]
