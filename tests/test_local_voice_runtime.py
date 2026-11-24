from hashlib import sha256
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.normal.irodori_launch import canonical, synthetic_launch_spec
from app.normal.local_voice_runtime import PROFILE_SCHEMA, _LocalPeer, installed_voice_runtime, load_profile
from app.normal.storage import NormalTarget
from app.normal.tts_worker import TtsWorkerError


def candidate_profile(tmp_path, monkeypatch):
    from app.normal import local_voice_runtime as runtime

    profile = tmp_path / "registered-voice" / "runtime.json"
    profile.parent.mkdir()
    assets = tmp_path / "assets"
    assets.mkdir()
    launch = synthetic_launch_spec(output_root=tmp_path / "template" / "audio").record()
    files = []
    for name in ("interpreter", "checkpoint", "codec"):
        path = assets / name
        payload = name.encode("ascii")
        path.write_bytes(payload)
        identity = path.stat()
        launch[name] = str(path)
        files.append(dict(path=str(path), bytes=len(payload), sha256=sha256(payload).hexdigest(),
                          device=identity.st_dev, inode=identity.st_ino, mtime_ns=identity.st_mtime_ns))
    for path in ("work_root", "output_root"):
        del launch[path]
    data = dict(schema=PROFILE_SCHEMA, launch=launch, settings={}, files=files,
                gpu=dict(name="mock", uuid="mock", pci_bus_id="mock"))
    raw = canonical(data) + b"\n"
    profile.write_bytes(raw)
    monkeypatch.setattr(runtime, "PROFILE_SHA256", sha256(raw).hexdigest())
    return profile, assets


def test_installed_profile_binds_selected_store_without_starting_any_worker(tmp_path, monkeypatch):
    from app.normal import native_peer

    def denied(*_args, **_kwargs):
        pytest.fail("the real backend must never be reached")

    monkeypatch.setattr(native_peer, "_load_win32_primitives", denied)
    startup = tmp_path / "startup.json"
    assert installed_voice_runtime(startup) is None
    profile, _ = candidate_profile(tmp_path, monkeypatch)
    runtime = installed_voice_runtime(startup)
    original = NormalTarget.prepare(tmp_path / "original", create=True)
    restored = NormalTarget.prepare(tmp_path / "other", create=True)
    for target in (original, restored):
        connection = runtime.bind(target)
        assert connection.matches_target(target.root, target.store_id)
        assert connection.launch.output_root == str(target.root / "audio")
        assert not (target.root / "audio").exists()
    assert not runtime.bind(restored).matches_target(original.root, original.store_id)
    assert not (profile.parent / "voice-work").exists()
    profile.write_bytes(profile.read_bytes() + b" ")
    with pytest.raises(TtsWorkerError, match="daily_voice_profile_not_reviewed"):
        installed_voice_runtime(startup)


def test_changed_runtime_file_is_refused_before_native_start(tmp_path, monkeypatch):
    profile, assets = candidate_profile(tmp_path, monkeypatch)
    reviewed = load_profile(profile)
    reviewed.verify_runtime()
    (assets / "codec").write_bytes(b"different")
    with pytest.raises(TtsWorkerError, match="daily_voice_runtime_changed"):
        reviewed.verify_runtime()


@pytest.mark.skipif(os.name != "nt", reason="Windows private profile installation")
def test_profile_installation_preserves_existing_startup_and_refuses_overwrite(tmp_path, monkeypatch):
    from app.services.emergency_files import WindowsPrivacy
    from scripts import prepare_s52_local_voice_profile as installer

    source, _ = candidate_profile(tmp_path, monkeypatch)
    monkeypatch.setattr(installer, "PROFILE_PATH", source)
    startup = tmp_path / "preferences" / "startup.json"
    startup.parent.mkdir()
    startup.write_bytes(b"keep the startup settings")
    target = installer.install_profile(startup)
    privacy = WindowsPrivacy(strict_release=True)
    privacy._check_path_acl(target.parent, directory=True)
    privacy._check_path_acl(target)
    assert installer.install_profile(startup) == target
    assert target.read_bytes() == source.read_bytes()
    target.write_bytes(b"another profile")
    with pytest.raises(TtsWorkerError, match="s52_install_location_occupied"):
        installer.install_profile(startup)
    assert target.read_bytes() == b"another profile" and startup.read_bytes() == b"keep the startup settings"


def test_workspace_stays_owned_until_native_return(tmp_path, monkeypatch):
    from app.normal import local_voice_runtime as runtime

    profile_path = tmp_path / "profile" / "runtime.json"
    base = profile_path.parent / "voice-work"
    work = base / ("a" * 32)
    work.mkdir(parents=True)
    (work / "launch.json").write_bytes(b"synthetic")
    neighbor = base / "preserved.txt"
    neighbor.write_bytes(b"preserved")
    events = []

    class Lease:
        def __exit__(self, *args):
            events.append("release-workspace")

    peer = _LocalPeer(SimpleNamespace(path=profile_path), None, store_id="b" * 32)
    stat = work.lstat()
    peer._lease, peer._workspace = Lease(), (work, stat.st_dev, stat.st_ino)
    peer._peer = SimpleNamespace(returned=False, close=lambda: events.append("close-native"))
    with pytest.raises(TtsWorkerError, match="audio_worker_return_unknown"):
        peer.close()
    assert not peer.returned and work.exists() and events == ["close-native"]
    peer._peer.returned = True

    def busy(_path):
        raise PermissionError("scratch busy")

    with monkeypatch.context() as patch:
        patch.setattr(runtime.shutil, "rmtree", busy)
        with pytest.raises(PermissionError, match="scratch busy"):
            peer.close()
    assert not peer.returned and work.exists()
    peer.close()
    assert peer.returned and not work.exists() and Path(neighbor).read_bytes() == b"preserved"
    assert events == ["close-native", "close-native", "release-workspace", "close-native"]
    with pytest.raises(TtsWorkerError, match="daily_voice_worker_unavailable"):
        peer.request({})
