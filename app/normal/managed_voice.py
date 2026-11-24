"""Bind a registered reference to the existing worker on its owning lane."""

from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
import re

from app.services.windows_read_lease import WindowsReadLease

from .irodori_launch import LaunchSpec, VoiceSnapshot
from .reference_audio import _path, reference_audio
from .tts_worker import AudioReturnUnconfirmed, TtsWorkerError, WorkerSynthesizer


@dataclass(frozen=True)
class ManagedVoiceConnection:
    """Typed composition input. The supplied peer owns its own launch admission."""

    launch: LaunchSpec
    peer_factory: Callable
    voice_options: VoiceSnapshot = field(default_factory=VoiceSnapshot, repr=False)
    store_id: str | None = field(default=None, kw_only=True)

    def __post_init__(self):
        if (type(self.launch) is not LaunchSpec or not callable(self.peer_factory)
                or type(self.voice_options) is not VoiceSnapshot or self.voice_options.reference is not None
                or self.voice_options.lora is not None):
            raise ValueError("managed_voice_connection_refused")
        if self.store_id is not None and (type(self.store_id) is not str
                or re.fullmatch(r"[0-9a-f]{32}", self.store_id) is None):
            raise ValueError("managed_voice_store_refused")

    def matches_target(self, root, store_id):
        output, expected = Path(self.launch.output_root), root / "audio"
        if self.store_id is None:
            return output == expected
        # Windows path equality folds case even where the directory does not.
        return self.store_id == store_id and str(output) == str(expected)

    def factory(self, root, *, store_id=None):
        if not self.matches_target(root, store_id):
            raise ValueError("managed_voice_output_refused")
        return partial(_ManagedVoiceSynthesizer, self, root)


class _ManagedVoiceSynthesizer:
    def __init__(self, connection, root):
        self._connection = connection
        self._root = root
        self._lease = None
        self._worker = None
        self._character = None
        self._identity = None
        self._return_unconfirmed = False

    @property
    def ready(self):
        return self._worker is not None and self._worker.ready

    def prepare_cancellable(self, character_id, cancel_event):
        if self._return_unconfirmed:
            raise AudioReturnUnconfirmed()
        if self._character == character_id and self.ready:
            return
        self.close()
        if cancel_event is not None and cancel_event.is_set():
            raise TtsWorkerError("audio_cancelled")
        try:
            # Check availability before opening any platform handles, then
            # verify the exact file again while its pathname and bytes are held.
            if reference_audio(self._root, character_id) is None:
                raise TtsWorkerError("audio_voice_unavailable")
            path = _path(self._root, character_id)
            launch = self._connection.launch
            if any(path.is_relative_to(base) for base in (Path(launch.output_root), Path(launch.work_root))):
                raise TtsWorkerError("audio_voice_unavailable")
            self._lease = WindowsReadLease()
            self._lease.acquire(path)
            reference = reference_audio(self._root, character_id, confirm=True)
            if reference is None:
                raise TtsWorkerError("audio_voice_unavailable")
            voice = VoiceSnapshot(self._connection.voice_options.settings,
                                  reference={"files": [str(path)]}, revision=reference.digest)
            self._worker = WorkerSynthesizer(model_id=launch.model_id, output_dir=launch.output_root,
                voices={character_id: voice}, peer_factory=lambda _: self._connection.peer_factory(launch),
                prepared_reference_only=True)
            self._worker.prepare_cancellable(character_id, cancel_event)
            self._character, self._identity = character_id, reference.identity
        except Exception:
            self.close()
            raise

    def generate_cancellable(self, text, output_path, cancel_event):
        if not self.ready:
            raise TtsWorkerError("audio_worker_not_ready")
        try:
            reference = reference_audio(self._root, self._character)
            if reference is None or reference.identity != self._identity:
                raise TtsWorkerError("audio_voice_unavailable")
            self._worker.generate_cancellable(text, output_path, cancel_event)
        except Exception:
            self.close()
            raise

    def close(self):
        self._character = self._identity = None
        try:
            if self._worker is not None:
                self._worker.close()
                self._worker = None
            if self._lease is not None:
                self._lease.close()
                self._lease = None
        except Exception:
            self._return_unconfirmed = True
            raise AudioReturnUnconfirmed() from None
        self._return_unconfirmed = False
