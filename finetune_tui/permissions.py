"""Audio capture permission check and request for macOS.

The permission dialog is attributed to the terminal emulator running this
process, not to Python itself.  Each terminal app needs its own grant in
System Settings -> Privacy & Security -> Audio Capture.
"""

from __future__ import annotations

import enum
import logging
import os
import threading

logger = logging.getLogger(__name__)


class PermissionStatus(enum.Enum):
    GRANTED = "granted"
    DENIED = "denied"
    RESTRICTED = "restricted"
    NOT_DETERMINED = "not_determined"


# AVAuthorizationStatus constants (from AVFoundation)
_AV_AUTH_NOT_DETERMINED = 0
_AV_AUTH_RESTRICTED = 1
_AV_AUTH_DENIED = 2
_AV_AUTH_AUTHORIZED = 3

_STATUS_MAP = {
    _AV_AUTH_NOT_DETERMINED: PermissionStatus.NOT_DETERMINED,
    _AV_AUTH_RESTRICTED: PermissionStatus.RESTRICTED,
    _AV_AUTH_DENIED: PermissionStatus.DENIED,
    _AV_AUTH_AUTHORIZED: PermissionStatus.GRANTED,
}


def _get_av_capture_device():
    """Import and return AVCaptureDevice class, or None if unavailable."""
    try:
        from AVFoundation import AVCaptureDevice  # type: ignore[import-untyped]
        return AVCaptureDevice
    except ImportError:
        logger.warning("pyobjc-framework-AVFoundation not available")
        return None


def check_audio_capture_permission() -> PermissionStatus:
    """Check current audio capture authorization status."""
    cls = _get_av_capture_device()
    if cls is None:
        return PermissionStatus.DENIED

    try:
        from AVFoundation import AVMediaTypeAudio  # type: ignore[import-untyped]
        raw = cls.authorizationStatusForMediaType_(AVMediaTypeAudio)
        status = _STATUS_MAP.get(raw, PermissionStatus.DENIED)
        logger.debug("Audio capture permission status: %s (raw=%d)", status, raw)
        return status
    except Exception:
        logger.exception("Failed to check audio capture permission")
        return PermissionStatus.DENIED


def request_audio_capture_permission_if_needed() -> PermissionStatus:
    """Request audio capture permission if not yet determined.

    Blocks until the user responds to the system dialog (or returns
    immediately if permission was already granted/denied).
    """
    status = check_audio_capture_permission()
    if status != PermissionStatus.NOT_DETERMINED:
        return status

    cls = _get_av_capture_device()
    if cls is None:
        return PermissionStatus.DENIED

    event = threading.Event()
    result: list[bool] = []

    def callback(granted: bool) -> None:
        result.append(granted)
        event.set()

    try:
        logger.info("Requesting audio capture permission...")
        from AVFoundation import AVMediaTypeAudio  # type: ignore[import-untyped]
        cls.requestAccessForMediaType_completionHandler_(AVMediaTypeAudio, callback)
        event.wait(timeout=120)  # generous timeout for user interaction
    except Exception:
        logger.exception("Failed to request audio capture permission")
        return PermissionStatus.DENIED

    if result and result[0]:
        return PermissionStatus.GRANTED

    return check_audio_capture_permission()


def get_terminal_name() -> str:
    """Return the name of the terminal emulator running this process."""
    term = os.environ.get("TERM_PROGRAM")
    if term:
        return term
    # Fallback: try to get parent process name
    try:
        import subprocess
        ppid = os.getppid()
        out = subprocess.check_output(
            ["ps", "-p", str(ppid), "-o", "comm="],
            text=True,
        ).strip()
        if out:
            return os.path.basename(out)
    except Exception:
        pass
    return "your terminal"
