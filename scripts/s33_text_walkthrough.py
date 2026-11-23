"""Open the normal Windows GUI for an isolated, HTTP-mock-only walkthrough."""
import argparse
from pathlib import Path
import stat
from unittest.mock import patch

from PySide6.QtWidgets import QFileDialog, QMessageBox

from app.llm.responses import LLMFailure
from app.normal import session_runtime, startup, window
from app.normal.__main__ import main as normal_main
from app.services.store_exclusive import canonical_database_path


REPO = Path(__file__).resolve().parents[1]
RUNS = {"smoke": "s33-windows-native-smoke", "participant": "s33-windows-offline-walkthrough",
        "daily-startup": "s37-windows-normal-startup"}
DIRECTORIES = ("conversation", "backup", "restored")


def scoped_target(root, path):
    """Limit chat stores, copies and backup sources to the three trial folders."""
    allowed = {root / name for name in DIRECTORIES}
    path = Path(path)
    if path not in allowed:
        raise startup.StartupStateError("walkthrough_target_outside_scope")
    selected = canonical_database_path(path)
    if selected not in allowed:
        raise startup.StartupStateError("walkthrough_target_outside_scope")
    return selected


def check_existing_run(root):
    """Reject links before reopening the walkthrough's own saved data."""
    pending = [root]
    while pending:
        path = pending.pop()
        info = path.lstat()
        if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise startup.StartupStateError("walkthrough_link_in_saved_data")
        if stat.S_ISDIR(info.st_mode):
            pending.extend(path.iterdir())
        elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise startup.StartupStateError("walkthrough_link_in_saved_data")


class OfflineRuntime(session_runtime.SessionRuntime):
    def activate(self):
        raise LLMFailure("not_authorized")


class WalkthroughWindow(window.NormalWindow):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.provider_box.removeItem(self.provider_box.findData("openai"))
        for mode in ("worker-offline", "irodori"):
            self.audio_source_box.removeItem(self.audio_source_box.findData(mode))
        mock_index = self.provider_box.findData("http-offline")
        self.provider_box.setItemText(mock_index, "HTTP模擬応答（隔離・通信・課金なし）")


def launch(root):
    class WalkthroughPreferences(startup.StartupPreferences):
        def check_target(self, path):
            super().check_target(scoped_target(root, path))

    preferences = WalkthroughPreferences(root / "startup.json")
    if not preferences.available or preferences.warning:
        raise startup.StartupStateError("walkthrough_startup_unavailable")

    choose_existing = QFileDialog.getExistingDirectory
    choose_new = QFileDialog.getSaveFileName

    def existing(parent, title):
        # Backup verification/restore reads an existing folder and is not covered
        # by the normal app's destination guard.
        return chosen(parent, choose_existing(parent, title, str(root)))

    def new(parent, title, _directory, file_filter, **kwargs):
        selected, selected_filter = choose_new(parent, title, str(root), file_filter, **kwargs)
        selected = chosen(parent, selected)
        return (selected, selected_filter) if selected else ("", "")

    def chosen(parent, selected):
        if not selected:
            return ""
        try:
            return str(scoped_target(root, selected))
        except (ValueError, OSError, RuntimeError):
            QMessageBox.warning(parent, "隔離した保存先を選んでください",
                "試用フォルダー直下の conversation、backup、restored のいずれかを指定してください。")
            return ""

    with (patch.object(startup, "default_startup_path", lambda: preferences.path),
          patch.object(startup, "StartupPreferences", lambda _path: preferences),
          patch.object(session_runtime, "SessionRuntime", OfflineRuntime),
          patch.object(window, "NormalWindow", WalkthroughWindow),
          patch.object(QFileDialog, "getExistingDirectory", existing),
          patch.object(QFileDialog, "getSaveFileName", new)):
        return normal_main(["--mode", "http-offline"])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", choices=RUNS, required=True)
    parser.add_argument("--resume", action="store_true", help="Reopen an existing walkthrough.")
    args = parser.parse_args(argv)
    parent = REPO / "outputs"
    root = parent / RUNS[args.run]
    if canonical_database_path(root) != root or not parent.is_dir():
        parser.error("walkthrough_root_unavailable")
    if args.resume:
        if not root.is_dir():
            parser.error("walkthrough_run_missing")
        check_existing_run(root)
        if not (root / "startup.json").is_file() and any(root.iterdir()):
            parser.error("walkthrough_startup_missing")
    else:
        try:
            root.mkdir()
        except FileExistsError:
            parser.error("walkthrough_root_already_exists")
    return launch(root)


if __name__ == "__main__":
    raise SystemExit(main())
