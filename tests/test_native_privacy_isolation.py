"""合成privacyだけを差し替え、Recovery/identity/排他の実処理を通す。"""

from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest

from app.services import emergency_files
from synthetic_windows_privacy import SYNTHETIC_SID, privacy_for_root
from test_product_composition import product, select, wait_for


def test_synthetic_constructor_never_calls_original_and_bounds_paths(tmp_path, monkeypatch):
    forbidden = Mock(side_effect=AssertionError("original privacy constructor"))
    monkeypatch.setattr(emergency_files.WindowsPrivacy, "__init__", forbidden)
    root = tmp_path / "synthetic"
    privacy = privacy_for_root(root)()
    assert privacy.sid == SYNTHETIC_SID
    privacy.directory(root)
    privacy.check(root, directory=True)
    for outside in (tmp_path / "other", root / ".." / "other"):
        with pytest.raises(OSError):
            privacy.directory(outside)
        assert not outside.exists()
    forbidden.assert_not_called()


def test_synthetic_privacy_retains_type_link_and_exact_file_identity_checks(tmp_path, monkeypatch):
    root = tmp_path / "private"
    kind = privacy_for_root(root)
    privacy = kind()
    privacy.directory(root)
    target = root / "record"
    target.write_bytes(b"synthetic")
    privacy.check(target)
    with pytest.raises(OSError):
        privacy.check(target, directory=True)
    target.rename(root / "old-object")
    target.write_bytes(b"replacement")
    with pytest.raises(OSError):
        kind().check(target)  # Shared identity evidence across scan/file instances.
    # No native link/permission changes. Inject the ambiguous-link observation
    # and exercise the same rejection before file acceptance.
    from types import SimpleNamespace
    stat = Path.stat
    def multiple_links(path, *args, **kwargs):
        info = stat(path, *args, **kwargs)
        if path.name == "old-object":
            fields = {name: getattr(info, name) for name in dir(info) if name.startswith("st_")}
            return SimpleNamespace(**{**fields, "st_nlink": 2})
        return info
    monkeypatch.setattr(Path, "stat", multiple_links)
    with pytest.raises(OSError):
        kind().check(root / "old-object")


def test_real_inventory_scan_mutex_and_record_digest_remain_active(tmp_path, monkeypatch):
    root = tmp_path / "emergency"
    monkeypatch.setattr(emergency_files, "WindowsPrivacy", privacy_for_root(root))
    files = emergency_files.EmergencyFiles(root)
    entry = dict(key="editor:1", kind="editor", target=None, request=dict(revision=1),
                 user="synthetic draft", assistant=None, initial=None, terminal=None, state="UNSENT")
    checkpoint = files.publish(uuid4().hex, 1, [entry])
    assert files.read(checkpoint)["entries"] == [entry]
    context = files.identity_context()
    assert context.observation.complete and context.observation.issues == 0
    records, issues = files.scan(uuid4().hex)
    assert len(records) == 1 and issues == 0
    native_checkpoint = Path(emergency_files._native_path(checkpoint))
    native_checkpoint.write_bytes(native_checkpoint.read_bytes()[:-1])
    context = files.identity_context()
    assert not context.observation.complete and context.observation.issues > 0
    records, issues = files.scan(uuid4().hex)
    assert records == () and issues > 0  # Fake privacy cannot bless damaged evidence.


def test_product_recovery_ready_requires_real_scan_and_rejects_unknown_inventory(product):
    env = product()
    select(env)
    backup = env.p.emergency
    assert backup._scan_complete and backup.identity_observation.complete and backup.scan_issues == 0
    assert backup.recovery_ready and env.p.binding.selection is not None
    unknown = Path(backup._files_root) / "untrusted.partial"
    unknown.write_bytes(b"synthetic incomplete checkpoint")
    backup.rescan()
    wait_for(lambda: backup._scan_complete and backup.scan_issues > 0)
    assert not backup.recovery_ready and not backup.identity_observation.complete
    env.close.request_close()
    assert not env.quit_calls and unknown.read_bytes() == b"synthetic incomplete checkpoint"
