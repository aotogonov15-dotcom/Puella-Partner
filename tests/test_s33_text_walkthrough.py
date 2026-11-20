"""The offline launcher confines the normal entry before any UI can act."""
import os
from pathlib import Path

import pytest

from scripts import s33_text_walkthrough as walkthrough


def test_offline_entry_pins_mode_preferences_and_gui_file_sources(tmp_path, monkeypatch):
    root = tmp_path / "run"
    root.mkdir()
    out_of_scope = tmp_path / "outside"
    existing = iter((root / "backup", out_of_scope, root / "backup" / "nested"))
    save = iter((root / "restored", out_of_scope))
    file_dialog = walkthrough.QFileDialog
    warnings = []

    def existing_picker(_parent, _title, directory):
        assert Path(directory) == root
        return str(next(existing))

    def save_picker(_parent, _title, directory, _file_filter):
        assert Path(directory) == root
        return str(next(save)), ""

    def entry(argv):
        assert argv == ["--mode", "http-offline"]
        launch_path = walkthrough.startup.default_startup_path()
        assert launch_path == root / "startup.json"
        preferences = walkthrough.startup.StartupPreferences(launch_path)
        preferences.check_target(root / "conversation")
        for bad in (out_of_scope, root / "startup.json", Path("conversation")):
            with pytest.raises(walkthrough.startup.StartupStateError):
                preferences.check_target(bad)
        assert file_dialog.getExistingDirectory(None, "") == str(root / "backup")
        assert file_dialog.getExistingDirectory(None, "") == ""
        assert file_dialog.getExistingDirectory(None, "") == ""
        assert file_dialog.getSaveFileName(None, "", "", "") == (str(root / "restored"), "")
        assert file_dialog.getSaveFileName(None, "", "", "") == ("", "")
        runtime = walkthrough.session_runtime.SessionRuntime()
        with pytest.raises(walkthrough.LLMFailure, match="not_authorized"):
            runtime.activate()
        assert not runtime.enabled
        assert walkthrough.window.NormalWindow is walkthrough.WalkthroughWindow
        return 0

    real_startup = walkthrough.startup.StartupPreferences
    monkeypatch.setattr(file_dialog, "getExistingDirectory", existing_picker)
    monkeypatch.setattr(file_dialog, "getSaveFileName", save_picker)
    monkeypatch.setattr(walkthrough.QMessageBox, "warning", lambda *_: warnings.append(True))
    monkeypatch.setattr(walkthrough, "normal_main", entry)
    assert walkthrough.launch(root) == 0
    assert walkthrough.startup.StartupPreferences is real_startup
    assert len(warnings) == 3


def test_invalid_selection_is_rejected_before_filesystem_lookup(tmp_path, monkeypatch):
    def forbidden(_path):
        pytest.fail("out-of-scope pathname was passed to a filesystem lookup")
    monkeypatch.setattr(walkthrough, "canonical_database_path", forbidden)
    with pytest.raises(walkthrough.startup.StartupStateError):
        walkthrough.scoped_target(tmp_path, tmp_path.parent / "outside")


def test_fresh_run_cannot_reuse_existing_files_and_resume_rejects_hard_links(tmp_path, monkeypatch):
    monkeypatch.setattr(walkthrough, "REPO", tmp_path)
    out = tmp_path / "outputs"
    out.mkdir()
    root = out / walkthrough.RUNS["smoke"]
    launches = []
    monkeypatch.setattr(walkthrough, "launch", lambda p: launches.append(p) or 0)
    assert walkthrough.main(["--run", "smoke"]) == 0
    with pytest.raises(SystemExit):
        walkthrough.main(["--run", "smoke"])
    # A participant may quit at the first launcher without selecting a store.
    assert walkthrough.main(["--run", "smoke", "--resume"]) == 0
    (root / "conversation").mkdir()
    with pytest.raises(SystemExit):
        walkthrough.main(["--run", "smoke", "--resume"])
    (root / "startup.json").write_text("{}", encoding="ascii")
    assert walkthrough.main(["--run", "smoke", "--resume"]) == 0
    outside = tmp_path / "fixture"
    outside.write_text("synthetic", encoding="ascii")
    os.link(outside, root / "aliased-file")
    with pytest.raises(walkthrough.startup.StartupStateError, match="walkthrough_link_in_saved_data"):
        walkthrough.main(["--run", "smoke", "--resume"])
    assert launches == [root, root, root]
    assert outside.read_text(encoding="ascii") == "synthetic"
