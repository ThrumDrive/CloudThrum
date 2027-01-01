"""Import-safe application entry point for CloudThrum."""

from __future__ import annotations

import argparse
import os
import secrets
import stat
import sys
import tempfile
from pathlib import Path

from cloudthrum.core.controller import MonitorController
from cloudthrum.core.locking import InstanceLock, LockAcquisitionError
from cloudthrum.core.process_check import PgrepProcessInspector
from cloudthrum.core.profile import ProfileConfig, default_personal_profile


def configure_application_metadata(app) -> None:
    """Set CloudThrum-owned Qt application metadata consistently."""
    app.setApplicationName("CloudThrum")
    app.setApplicationDisplayName("CloudThrum")
    app.setOrganizationName("ThrumDrive")
    app.setDesktopFileName("cloudthrum")


def build_duplicate_instance_dialog(parent=None):
    """Build the branded duplicate-instance warning dialog."""
    from PyQt6.QtWidgets import QMessageBox

    dialog = QMessageBox(parent)
    dialog.setIcon(QMessageBox.Icon.Warning)
    dialog.setWindowTitle("CloudThrum — Already Running")
    dialog.setText("Another CloudThrum instance is already active for this user.")
    dialog.setStandardButtons(QMessageBox.StandardButton.Ok)
    return dialog


def build_application(
    argv: list[str] | None = None,
    profile: ProfileConfig | None = None,
    auto_start: bool = True,
):
    """Construct QApplication, acquire InstanceLock, and build CloudThrumWindow."""
    from PyQt6.QtWidgets import QApplication, QMessageBox

    from cloudthrum.qt.main_window import CloudThrumWindow
    from cloudthrum.qt.process_adapter import QtBackendProcess
    from cloudthrum.qt.theme import WARM_NEUTRAL_STYLESHEET

    qt_args = argv if argv is not None else sys.argv
    app = QApplication(qt_args)
    configure_application_metadata(app)
    app.setQuitOnLastWindowClosed(False)
    app.setStyleSheet(WARM_NEUTRAL_STYLESHEET)

    active_profile = profile if profile is not None else default_personal_profile()
    lock = InstanceLock(active_profile.lock_file)

    try:
        acquired = lock.acquire()
    except LockAcquisitionError as exc:
        QMessageBox.critical(None, "CloudThrum", str(exc))
        return app, None, lock, 1

    if not acquired:
        build_duplicate_instance_dialog().exec()
        return app, None, lock, 1

    backend = QtBackendProcess()
    inspector = PgrepProcessInspector()
    window_holder: list[CloudThrumWindow] = []

    controller = MonitorController(
        profile=active_profile,
        process_inspector=inspector,
        backend=backend,
        on_state_changed=lambda snap: (
            window_holder[0].apply_state(snap) if window_holder else None
        ),
        on_line_logged=lambda line: (
            window_holder[0].append_output_line(line) if window_holder else None
        ),
    )
    backend.bind_callbacks(
        on_started=controller.on_backend_started,
        on_output=controller.on_backend_output,
        on_finished=controller.on_backend_finished,
        on_error=controller.on_backend_error,
    )

    window = CloudThrumWindow(
        controller=controller,
        instance_lock=lock,
        auto_start=auto_start,
    )
    window_holder.append(window)

    def _on_about_to_quit() -> None:
        # aboutToQuit cannot defer event loop exit; only perform final cleanup if idle.
        controller.close_logger()
        if controller.can_close_immediately():
            lock.release()

    app.aboutToQuit.connect(_on_about_to_quit)
    return app, window, lock, 0


def read_sync_list_snapshot(config_dir: Path) -> tuple[str, ...]:
    """Safely read existing sync_list rules read-only without touching backend DB or locks."""
    sync_list = config_dir / "sync_list"
    if not sync_list.exists() and not sync_list.is_symlink():
        return ()
    lst = os.lstat(sync_list)
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode) or lst.st_nlink != 1:
        return ()
    uid = os.getuid() if hasattr(os, "getuid") else None
    if uid is not None and lst.st_uid != uid:
        return ()
    if lst.st_size > 1_048_576:
        return ()
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    fd = os.open(sync_list, flags)
    try:
        fst = os.fstat(fd)
        if (fst.st_dev, fst.st_ino) != (lst.st_dev, lst.st_ino) or not stat.S_ISREG(fst.st_mode):
            return ()
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > 1_048_576:
                return ()
            chunks.append(chunk)
        text = b"".join(chunks).decode("utf-8", errors="replace")
    finally:
        os.close(fd)
    return tuple(
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    )


def run_loopback_probe(
    url_opener=None,
    timeout_seconds: float = 30.0,
) -> tuple[bool, str]:
    """Run a credential-free loopback browser reachability probe."""
    from cloudthrum.core.oauth_callback import LoopbackOAuthListener

    probe_state = secrets.token_urlsafe(16)
    listener = LoopbackOAuthListener(expected_state=probe_state, callback_path="/callback")
    listener.start()
    try:
        probe_url = f"{listener.redirect_uri}?code=loopback-probe-ok&state={probe_state}"
        if url_opener is None:
            from PyQt6.QtCore import QUrl
            from PyQt6.QtGui import QDesktopServices
            from PyQt6.QtWidgets import QApplication

            app = QApplication.instance() or QApplication([])
            configure_application_metadata(app)
            opened = bool(QDesktopServices.openUrl(QUrl(probe_url)))
        else:
            opened = bool(url_opener(probe_url))
        if not opened:
            return False, "LOOPBACK PROBE: HOLD (system browser failed to launch)"
        res = listener.wait_for_callback(timeout_seconds=timeout_seconds)
        if res.ok and res.state == probe_state:
            return True, "LOOPBACK PROBE: PASS (browser reached 127.0.0.1 loopback listener)"
        return False, f"LOOPBACK PROBE: HOLD ({res.error or 'callback did not complete'})"
    finally:
        listener.stop()


def build_readonly_qualification_dialog(
    config_dir: Path | None = None,
    state_dir: Path | None = None,
    client_id: str | None = None,
):
    """Build the production SelectiveSyncDialog in isolated read-only mode (no backend)."""
    from PyQt6.QtWidgets import QApplication

    from cloudthrum.core.graph_auth import (
        GraphAuthManager,
        PrivateTokenStore,
        resolve_graph_client_id,
    )
    from cloudthrum.qt.selective_sync_dialog import SelectiveSyncDialog
    from cloudthrum.qt.theme import WARM_NEUTRAL_STYLESHEET

    app = QApplication.instance() or QApplication([])
    configure_application_metadata(app)
    app.setStyleSheet(WARM_NEUTRAL_STYLESHEET)

    resolved_config_dir = config_dir or (Path.home() / ".config" / "onedrive")
    current_rules = read_sync_list_snapshot(resolved_config_dir)
    if state_dir is None:
        raise ValueError("An explicit temporary state_dir is required for isolated qualification.")

    resolved_client_id = client_id or resolve_graph_client_id(state_dir)
    auth_manager = (
        GraphAuthManager(
            client_id=resolved_client_id,
            token_store=PrivateTokenStore(state_dir),
        )
        if resolved_client_id
        else None
    )
    dialog = SelectiveSyncDialog(
        discovery_provider=None,
        current_rules=current_rules,
        operational_apply_enabled=False,
        state_dir=state_dir,
        auth_manager=auth_manager,
        client_id=resolved_client_id,
    )
    return app, dialog


def main(argv: list[str] | None = None) -> int:
    """Launch CloudThrum GUI safely."""
    parser = argparse.ArgumentParser(prog="cloudthrum", add_help=True)
    parser.add_argument(
        "--read-only-qualification",
        action="store_true",
        help="Open M2 folder discovery in isolated read-only mode without starting the sync backend.",
    )
    parser.add_argument(
        "--loopback-probe",
        action="store_true",
        help="Run a credential-free browser-to-loopback reachability probe.",
    )
    parser.add_argument(
        "--config-dir",
        type=Path,
        default=None,
        help="Optional read-only OneDrive config directory for --read-only-qualification.",
    )
    args, remaining = parser.parse_known_args(argv if argv is not None else sys.argv[1:])

    if args.loopback_probe:
        ok, msg = run_loopback_probe()
        print(msg)
        return 0 if ok else 1

    if args.read_only_qualification:
        with tempfile.TemporaryDirectory(prefix="cloudthrum-c5-qual-") as tmp_dir:
            tmp_state = Path(tmp_dir)
            tmp_state.chmod(0o700)
            _app, dialog = build_readonly_qualification_dialog(
                config_dir=args.config_dir,
                state_dir=tmp_state,
            )
            dialog.exec()
        return 0

    qt_argv = [sys.argv[0], *remaining]
    app, window, lock, status = build_application(argv=qt_argv)
    if status != 0 or window is None:
        lock.release()
        return status
    window.show()
    try:
        return int(app.exec())
    finally:
        lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
