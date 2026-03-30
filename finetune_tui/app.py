"""FineTuneApp — root Textual application."""

from __future__ import annotations

import logging
import logging.handlers
import os
from pathlib import Path

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.widgets import Footer, Label, TabbedContent, TabPane

from finetune_tui.permissions import (
    PermissionStatus,
    get_terminal_name,
    request_audio_capture_permission_if_needed,
)
from finetune_tui.widgets.app_row import AppRow
from finetune_tui.widgets.device_row import DeviceRow
from finetune_tui.widgets.eq_panel import EQPanel
from finetune_tui.widgets.header_bar import HeaderBar
from finetune_tui.widgets.vu_meter import VUMeter

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------

LOG_DIR = Path.home() / ".local" / "share" / "finetune_tui"
LOG_FILE = LOG_DIR / "finetune.log"


def _setup_logging() -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(
        LOG_FILE, maxBytes=1_000_000, backupCount=3, encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s: %(message)s",
    ))
    root = logging.getLogger("finetune_tui")
    root.setLevel(logging.DEBUG)
    root.addHandler(handler)
    # Log terminal info for permission troubleshooting
    logger.info("Terminal: %s", get_terminal_name())
    logger.info("TERM_PROGRAM=%s", os.environ.get("TERM_PROGRAM", "<unset>"))


# ---------------------------------------------------------------------------
# Permission Banner
# ---------------------------------------------------------------------------


class PermissionBanner(Label):
    """Warning banner shown when audio capture permission is denied."""

    DEFAULT_CSS = """
    PermissionBanner {
        display: none;
        width: 100%;
        height: 3;
        background: #3a1a1a;
        border: solid #e94560;
        color: #ffdd00;
        text-style: bold;
        padding: 0 2;
        content-align: center middle;
    }
    PermissionBanner.visible {
        display: block;
    }
    """

    def __init__(self, **kwargs) -> None:
        super().__init__("", **kwargs)

    def show_denied(self, terminal_name: str) -> None:
        self.update(
            f"\u26a0  Audio Capture permission denied for {terminal_name}. "
            "Grant access in System Settings \u2192 Privacy & Security \u2192 Audio Capture, "
            "then restart. Per-app controls and VU meters are unavailable. "
            "Device volume controls remain functional."
        )
        self.add_class("visible")


# ---------------------------------------------------------------------------
# Main App
# ---------------------------------------------------------------------------


class FineTuneApp(App):
    """FineTune TUI — per-app volume control, output routing, and EQ."""

    CSS_PATH = "app.tcss"
    TITLE = "FineTune TUI"

    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("1", "switch_tab('tab-apps')", "Apps", show=True),
        Binding("2", "switch_tab('tab-devices')", "Devices", show=True),
        Binding("3", "switch_tab('tab-eq')", "EQ", show=True),
        Binding("m", "toggle_mute", "Mute"),
        Binding("r", "reset_eq", "Reset EQ"),
    ]

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.audio_permission: PermissionStatus = PermissionStatus.NOT_DETERMINED
        self._state: dict = {}
        self._known_pids: set[int] = set()

    def compose(self) -> ComposeResult:
        yield PermissionBanner(id="permission-banner")
        yield HeaderBar()
        with TabbedContent():
            with TabPane("Apps", id="tab-apps"):
                yield VerticalScroll(id="app-list")
            with TabPane("Devices", id="tab-devices"):
                yield VerticalScroll(id="device-list")
            with TabPane("EQ", id="tab-eq"):
                yield EQPanel(id="eq-panel")
        yield Footer()

    def on_mount(self) -> None:
        _setup_logging()
        logger.info("FineTune TUI starting")

        # Load persisted state
        from finetune_tui.state import load_state
        self._state = load_state()

        # Request audio capture permission
        self.audio_permission = request_audio_capture_permission_if_needed()
        logger.info("Audio permission: %s", self.audio_permission)

        if self.audio_permission in (PermissionStatus.DENIED, PermissionStatus.RESTRICTED):
            banner = self.query_one("#permission-banner", PermissionBanner)
            banner.show_denied(get_terminal_name())

        # Populate devices immediately
        self._refresh_devices()

        # Register device change callback
        try:
            from finetune_tui.audio.devices import register_device_change_callback
            register_device_change_callback(self._on_device_change)
        except Exception:
            logger.debug("Could not register device change callback", exc_info=True)

        # Start audio refresh loop
        self.set_interval(0.1, self._refresh_audio)

    def _on_device_change(self) -> None:
        """Called from CoreAudio thread when devices change."""
        self.call_from_thread(self._refresh_devices)

    def _refresh_devices(self) -> None:
        """Rebuild the device list and update header."""
        try:
            from finetune_tui.audio.devices import list_output_devices
            devices = list_output_devices()
        except Exception:
            logger.debug("Failed to list devices", exc_info=True)
            devices = []

        container = self.query_one("#device-list", VerticalScroll)
        container.remove_children()
        for i, device in enumerate(devices):
            container.mount(DeviceRow(device, row_index=i))

        # Update header device selector
        try:
            header = self.query_one(HeaderBar)
            header.refresh_devices()
        except Exception:
            pass

    def _refresh_audio(self) -> None:
        """Periodic refresh: poll audio apps, update VU meters."""
        if self.audio_permission not in (PermissionStatus.GRANTED, PermissionStatus.NOT_DETERMINED):
            return

        try:
            from finetune_tui.audio.apps import list_audio_apps, get_app_level
            apps = list_audio_apps()
        except Exception:
            logger.debug("Failed to list audio apps", exc_info=True)
            return

        current_pids = {a.pid for a in apps}

        # Detect new apps
        new_pids = current_pids - self._known_pids
        removed_pids = self._known_pids - current_pids
        self._known_pids = current_pids

        container = self.query_one("#app-list", VerticalScroll)

        if new_pids or removed_pids:
            # Restore persisted state into the backend *before* mounting
            # widgets so that AppRow.on_mount() can read the correct
            # volume/mute values and sync its UI.
            from finetune_tui.audio.apps import restore_app_state
            from finetune_tui.audio.eq import restore_eq_state
            from finetune_tui.state import get_app_state
            for app in apps:
                if app.pid in new_pids and app.bundle_id:
                    saved = get_app_state(self._state, app.bundle_id)
                    if saved:
                        restore_app_state(
                            app.pid,
                            saved.get("volume", 1.0),
                            saved.get("muted", False),
                            saved.get("output_device_uid"),
                            app.bundle_id,
                        )
                        restore_eq_state(
                            app.pid,
                            saved.get("eq_preset", "Flat"),
                            saved.get("eq_bands", [0] * 10),
                        )

            # Rebuild app list (now with backend state already populated)
            container.remove_children()
            for i, app in enumerate(apps):
                row = AppRow(app, row_index=i)
                container.mount(row)
                if self.audio_permission in (PermissionStatus.DENIED, PermissionStatus.RESTRICTED):
                    row.set_permission_denied()

            # Update EQ panel app list
            try:
                eq_panel = self.query_one("#eq-panel", EQPanel)
                eq_panel.refresh_app_list([(a.name, a.pid) for a in apps])
            except Exception:
                pass

        # Update VU meters (only for apps that already have taps)
        if self.audio_permission == PermissionStatus.GRANTED:
            from finetune_tui.audio.apps import get_app_level
            for app in apps:
                try:
                    left, right = get_app_level(app.pid)
                    vu = self.query_one(f"#vu-{app.pid}", VUMeter)
                    vu.set_level(left, right)
                except Exception:
                    pass

    # --- Message handlers ---

    def on_app_row_volume_changed(self, event: AppRow.VolumeChanged) -> None:
        from finetune_tui.audio.apps import set_app_volume
        set_app_volume(event.pid, event.volume)
        self._save_app_state_for_pid(event.pid)

    def on_app_row_mute_toggled(self, event: AppRow.MuteToggled) -> None:
        from finetune_tui.audio.apps import set_app_mute
        set_app_mute(event.pid, event.muted)
        self._save_app_state_for_pid(event.pid)

    def on_app_row_device_changed(self, event: AppRow.DeviceChanged) -> None:
        from finetune_tui.audio.apps import set_app_output_device
        set_app_output_device(event.pid, event.device_id)

    def on_device_row_volume_changed(self, event: DeviceRow.VolumeChanged) -> None:
        from finetune_tui.audio.devices import set_device_volume
        try:
            set_device_volume(event.device_id, event.volume)
        except Exception:
            logger.debug("Failed to set device volume", exc_info=True)

    def on_device_row_mute_toggled(self, event: DeviceRow.MuteToggled) -> None:
        from finetune_tui.audio.devices import set_device_mute
        try:
            set_device_mute(event.device_id, event.muted)
        except Exception:
            logger.debug("Failed to set device mute", exc_info=True)

    def on_device_row_set_default(self, event: DeviceRow.SetDefault) -> None:
        from finetune_tui.audio.devices import set_default_output_device
        try:
            set_default_output_device(event.device_id)
            self._refresh_devices()
        except Exception:
            logger.debug("Failed to set default device", exc_info=True)

    def on_eq_panel_band_changed(self, event: EQPanel.BandChanged) -> None:
        self._save_app_state_for_pid(event.pid)

    def on_eq_panel_preset_changed(self, event: EQPanel.PresetChanged) -> None:
        self._save_app_state_for_pid(event.pid)

    # --- Actions ---

    def action_switch_tab(self, tab_id: str) -> None:
        tabbed = self.query_one(TabbedContent)
        tabbed.active = tab_id

    def action_toggle_mute(self) -> None:
        focused = self.focused
        # Walk up to find AppRow or DeviceRow
        widget = focused
        while widget is not None:
            if isinstance(widget, AppRow):
                btn = widget.query_one(f"#mute-{widget.audio_app.pid}")
                btn.press()
                return
            if isinstance(widget, DeviceRow):
                btn = widget.query_one(f"#devmute-{widget.device.id}")
                btn.press()
                return
            widget = widget.parent

    def action_reset_eq(self) -> None:
        try:
            eq_panel = self.query_one("#eq-panel", EQPanel)
            btn = eq_panel.query_one("#eq-reset-btn")
            btn.press()
        except Exception:
            pass

    # --- State persistence helpers ---

    def _save_app_state_for_pid(self, pid: int) -> None:
        """Persist current state for an app identified by PID."""
        try:
            from finetune_tui.audio.apps import get_app_volume, get_app_mute, get_app_output_device
            from finetune_tui.audio.eq import get_bands, get_preset
            from finetune_tui.state import set_app_state

            # Find the bundle_id for this PID
            from finetune_tui.audio.apps import list_audio_apps
            bundle_id = ""
            for app in list_audio_apps():
                if app.pid == pid:
                    bundle_id = app.bundle_id
                    break
            if not bundle_id:
                return

            # Find device UID if set
            dev_id = get_app_output_device(pid)
            dev_uid = None
            if dev_id is not None:
                from finetune_tui.audio.devices import list_output_devices
                for d in list_output_devices():
                    if d.id == dev_id:
                        dev_uid = d.uid
                        break

            set_app_state(
                self._state,
                bundle_id,
                volume=get_app_volume(pid),
                muted=get_app_mute(pid),
                output_device_uid=dev_uid,
                eq_preset=get_preset(pid),
                eq_bands=get_bands(pid),
            )
        except Exception:
            logger.debug("Failed to save app state for PID %d", pid, exc_info=True)

    def on_unmount(self) -> None:
        from finetune_tui.audio.process_tap import cleanup_all_taps
        cleanup_all_taps()
        logger.info("FineTune TUI shutting down")
