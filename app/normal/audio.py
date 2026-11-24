"""Fake speech on the normal path, independent of LLM and text persistence.

Factories are resource-free callables. synthesizer_factory() returns an object
with prepare(character_id), generate(text, output_path), close(); these operations
belong exclusively to one Python worker. Optional prepare_cancellable(character_id,
cancel_event) and generate_cancellable(text, output_path, cancel_event) replace the
corresponding legacy method only on that worker. A method's return or exception
must mean its writer and command processing have physically returned, including
cancelled work. close() succeeds only after all backend resources (including any
process and pipe threads) have returned; an acknowledgement alone is insufficient.
A failed close retains the same backend for explicit cleanup retry. Optional
ready: bool is observed only on the worker; losing readiness never replays old
work and requires preparation before a later operation can generate.

player_factory(parent=...) returns a GUI adapter with play/stop/poll/is_quiescent/
shutdown/retry_cleanup and the cleanup properties used by _QtPlayer below.
An adapter can bind an output at enable time with arm_output() and report a
failure through output_problem. An explicit output_factory owns its own route policy. This
module keeps the confirmation-tone default and has no real model, credential,
network, or backend launch entry.
"""
from collections import deque
from dataclasses import dataclass, field
from hashlib import sha256
import math
import os
from pathlib import Path
from queue import Empty, Queue
import stat
import struct
from threading import Event, Thread, get_ident
from time import monotonic
from uuid import uuid4
import wave

from app.services.streaming_text_chunker import StreamingTextChunker
from app.services.trial_wav import inspect_wave
from .tts_worker import AudioReturnUnconfirmed, close_failure_code

MAX_TEXT_BYTES = 32768
# 30 s of 44.1 kHz mono FLOAT32 is about 5.3 MB. Keep realistic
# Irodori segments finite without inheriting S8's short-tone-only bound.
MAX_WAV_BYTES = 8 * 1024 * 1024
OUTPUT_LOST = "音声出力の切断または変更を検知しました。会話は続けられます。出力先を確認し、音声をもう一度有効にしてください。"
OUTPUT_UNAVAILABLE = "音声出力先を確認できません。出力先を確認し、音声をもう一度有効にしてください。"
PLAYBACK_FAILED = "音声の再生に失敗したため無効にしました。会話は続けられます。出力先を確認し、音声をもう一度有効にしてください。"
DISABLED = "音声：無効"
DISABLED_WAITING = "音声：無効（終了確認中）"


class FakeSynthesizer:
    """A quiet confirmation tone, not synthesized speech or an Irodori model."""
    def prepare(self, character_id):
        self.character_id = character_id

    def generate(self, text, output_path):
        rate, frames = 24000, 3600
        tone = 440 + (sum(text.encode("utf-8")) % 5) * 55
        data = bytearray()
        for i in range(frames):
            envelope = min(1, i / 240, (frames - 1 - i) / 240)
            data.extend(struct.pack("<h", int(900 * envelope * math.sin(2 * math.pi * tone * i / rate))))
        with wave.open(str(output_path), "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(rate)
            output.writeframes(data)

    def close(self):
        pass


def _inspect(path):
    before = path.lstat()
    if (not stat.S_ISREG(before.st_mode) or path.is_symlink() or before.st_nlink != 1
            or getattr(before, "st_file_attributes", 0) & 0x400
            or not 44 <= before.st_size <= MAX_WAV_BYTES):
        raise ValueError("audio_artifact_invalid")
    with path.open("rb") as source:
        opened = os.fstat(source.fileno())
        if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
            raise ValueError("audio_artifact_changed")
        def read_at(offset, size):
            source.seek(offset)
            value = source.read(size)
            if len(value) != size:
                raise ValueError("audio_artifact_short")
            return value
        inspect_wave(read_at, opened.st_size)
        source.seek(0)
        checksum = sha256(source.read(MAX_WAV_BYTES + 1)).hexdigest()
    after = path.lstat()
    identity = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns)
    if identity(before) != identity(after):
        raise ValueError("audio_artifact_changed")
    return identity(after), checksum


class _Worker:
    def __init__(self, factory):
        self.commands, self.events = Queue(), Queue()
        self.resources_closed = False
        self.thread = Thread(target=self._run, args=(factory,), name="PuellaFakeAudio", daemon=False)
        self.thread.start()

    def _run(self, factory):
        synth = None
        try:
            synth = factory()
        except Exception:
            # Factory contract: construction does not acquire external resources.
            self.events.put(("prepare_failed", None))
            self.resources_closed = True
            return
        prepared = None
        while True:
            command = self.commands.get()
            kind, value = command
            if kind == "prepare":
                ticket = value
                prepared = None
                outcome = "prepare_discarded"
                try:
                    if not ticket.cancelled.is_set():
                        prepare = getattr(synth, "prepare_cancellable", None)
                        if callable(prepare):
                            prepare(ticket.character, ticket.cancelled)
                        else:
                            synth.prepare(ticket.character)
                        if not ticket.cancelled.is_set():
                            if self._backend_ready(synth):
                                outcome = "ready"
                                prepared = ticket
                            else:
                                outcome = "prepare_failed"
                except Exception as error:
                    if isinstance(error, AudioReturnUnconfirmed):
                        self.events.put(("return_unconfirmed", close_failure_code(error)))
                    if not ticket.cancelled.is_set():
                        outcome = "prepare_failed"
                finally:
                    ticket.settled.set()
                    self.events.put((outcome, ticket))
            elif kind == "generate":
                ticket = value
                outcome = "discarded"
                try:
                    if not ticket.cancelled.is_set():
                        generate = getattr(synth, "generate_cancellable", None)
                        if callable(generate):
                            generate(ticket.text, ticket.path, ticket.cancelled)
                        else:
                            synth.generate(ticket.text, ticket.path)
                        if not ticket.cancelled.is_set():
                            ticket.fingerprint = _inspect(ticket.path)
                            outcome = "generated"
                except Exception as error:
                    if isinstance(error, AudioReturnUnconfirmed):
                        self.events.put(("return_unconfirmed", close_failure_code(error)))
                    if not ticket.cancelled.is_set():
                        outcome = "generation_failed"
                # Readiness must be invalidated before releasing the GUI's job
                # slot; otherwise it could dispatch a new job to a closed peer.
                if prepared is not None and not self._backend_ready(synth):
                    self.events.put(("readiness_lost", (prepared, ticket)))
                    prepared = None
                    if outcome == "generated":
                        outcome = "generation_failed"
                self.events.put((outcome, ticket))
            elif kind == "close":
                try:
                    synth.close()
                except Exception as error:
                    self.events.put(("close_failed", close_failure_code(error)))
                else:
                    self.resources_closed = True
                    self.events.put(("closed", None))
                    return


    @staticmethod
    def _backend_ready(synth):
        try:
            return getattr(synth, "ready", True) is True
        except Exception:
            return False


@dataclass(frozen=True, eq=False)
class _Preparation:
    """Exact preparation identity; Events change without changing its identity."""
    epoch: int
    character: str
    revision: str
    worker: _Worker
    cancelled: Event = field(default_factory=Event)
    settled: Event = field(default_factory=Event)


@dataclass
class _Operation:
    generation: str
    character: str
    mode: str = "active"
    raw: str = ""
    quote: str | None = None
    reference_close: str | None = None
    malformed: bool = False
    finished: bool = False
    pending: deque = field(default_factory=deque)
    clips: deque = field(default_factory=deque)
    next_seq: int = 0


@dataclass
class _Clip:
    operation: _Operation
    seq: int
    text: str
    path: Path
    id: str = field(default_factory=lambda: uuid4().hex)
    cancelled: Event = field(default_factory=Event)
    fingerprint: object = None


class _QtPlayer:
    """Lazy AudioPlayer adapter. Qt objects never belong to the Python worker."""
    def __init__(self, *, parent=None, output_factory=None):
        self.parent = parent
        self.output_factory = output_factory
        self._owner_id = get_ident()
        self.player = None
        self.events = deque()
        self._shutdown = False
        self._destroy_requested = False
        self._release_failed = False
        self._monitor = self._output = None
        self._device_id = b""
        self._output_problem = ""

    def arm_output(self):
        if self.output_factory is not None:
            return True
        from PySide6.QtMultimedia import QMediaDevices
        self._monitor = QMediaDevices(self.parent)
        self._monitor.destroyed.connect(self._monitor_destroyed)
        self._device_id = bytes(self._monitor.defaultAudioOutput().id())
        self._monitor.audioOutputsChanged.connect(self._output_changed)
        return self._check_device() is not None

    def _check_device(self):
        if self._shutdown or self._output_problem:
            return None
        try:
            monitor = self._monitor
            selected = bytes(monitor.defaultAudioOutput().id())
            matches = [device for device in monitor.audioOutputs()
                       if bytes(device.id()) == self._device_id]
            if (selected and selected == self._device_id and len(matches) == 1
                    and (self._output is None or bytes(self._output.device().id()) == selected)):
                return matches[0]
        except Exception:
            # Unobservable output identity means the armed route is no longer safe.
            pass
        self._output_problem = OUTPUT_LOST
        return None

    @property
    def output_problem(self):
        if self._monitor is not None:
            self._check_device()
        return self._output_problem

    def _monitor_destroyed(self, *args):
        self._monitor = None
        if not self._shutdown:
            self._output_changed()

    def _output_changed(self):
        # Notifications can reach the GUI after the same endpoint has returned.
        if not self._shutdown and not self._output_problem:
            self._output_problem = OUTPUT_LOST
            if self.player is not None and get_ident() == self._owner_id:
                try:
                    self.player.stop()
                except Exception:
                    # The pipeline still owns cleanup and will retry shutdown.
                    self._release_failed = True

    def _ensure(self):
        if self.player is not None:
            return True
        from PySide6.QtCore import QCoreApplication
        from PySide6.QtMultimedia import QAudioOutput
        from app.services.audio_player import AudioPlayer
        parent = self.parent or QCoreApplication.instance()
        if parent is None:
            raise RuntimeError("audio_gui_required")
        if self.output_factory is not None:
            output = self.output_factory()
        else:
            device = self._check_device()
            if device is None:
                return False
            # The monitor also owns an output whose player construction fails.
            output = self._output = QAudioOutput(device, self._monitor)
            output.deviceChanged.connect(self._output_changed)
            if self.output_problem:
                return False
        output.setVolume(0.05)
        self.player = AudioPlayer(audio_output=output, parent=parent)
        output.setParent(self.player)
        self.player.playback_attempt_started.connect(
            lambda e: self.events.append(("started", e.playback_id, "")))
        self.player.playback_terminal.connect(self._terminal)
        self.player.source_released.connect(
            lambda e: self.events.append(("released", e.playback_id, "")))
        self.player.source_release_failed.connect(self._release_failure)
        self.player.destroyed.connect(self._on_destroyed)
        return True

    def _terminal(self, event):
        # A backend can report a disconnected sink even while the device list
        # still looks intact. Only explicit re-enablement can open a new route.
        if (self.output_factory is None and not self._shutdown and not self._output_problem
                and event.outcome == "failed"):
            self._output_problem = PLAYBACK_FAILED
        self.events.append(("terminal", event.playback_id, event.outcome))

    def _release_failure(self, event):
        self._release_failed = True
        self.events.append(("release_failed", event.playback_id, ""))

    def _on_destroyed(self, *args):
        self.player = None
        self._output = None
        if self.output_factory is None and not self._shutdown:
            self._output_changed()

    def play(self, path, *, playback_id, start_authorized):
        def authorized():
            return not self._shutdown and not self.output_problem and start_authorized()

        if not authorized():
            return False
        try:
            if not self._ensure():
                return False
        except Exception:
            if self.output_factory is None and not self._output_problem:
                self._output_problem = PLAYBACK_FAILED
            raise
        if not authorized():
            return False
        return self.player.play(path, playback_id=playback_id, start_authorized=authorized)

    def stop(self):
        if self.player is not None:
            self.player.stop()

    def unplayed_pcm(self, playback_id):
        return None if self.player is None else self.player.unplayed_pcm(playback_id)

    def poll(self):
        if self._shutdown and self.player is not None and self.player.is_quiescent():
            self._release_failed = False
            if not self._destroy_requested:
                self._destroy_requested = True
                self.player.deleteLater()
        events = tuple(self.events)
        self.events.clear()
        return events

    def is_quiescent(self):
        return self.player is None or self.player.is_quiescent()

    def shutdown(self):
        if not self._shutdown:
            self._shutdown = True
            if self._monitor is not None:
                self._monitor.deleteLater()
        if self.player is not None:
            self.player.shutdown()

    def retry_cleanup(self):
        if self.player is not None:
            self.player.retry_pending_releases()
            if self.player.is_quiescent():
                self._release_failed = False

    @property
    def cleanup_unconfirmed(self):
        return self._release_failed

    @property
    def can_retry_cleanup(self):
        return self._release_failed and self.player is not None

    @property
    def physically_closed(self):
        return self._shutdown and self.player is None and self._monitor is None


class AudioPipeline:
    def __init__(self, root, *, parent=None, synthesizer_factory=None,
                 player_factory=None, max_clips=2):
        if type(max_clips) is not int or not 1 <= max_clips <= 8:
            raise ValueError("audio_clip_limit")
        self.root = Path(root).absolute()
        self.parent = parent
        self.synthesizer_factory = synthesizer_factory or FakeSynthesizer
        self._synthesizer_revision = "default-fake"
        self.player_factory = player_factory or _QtPlayer
        self.max_clips = max_clips
        self._owner_id = get_ident()
        self._worker = self._player = self._job = self._playing = None
        self._current = None
        self._drains = []
        self._clips = {}
        self._garbage = set()
        self._session = None
        self._enabled = self._ready = self._preparing = False
        self._character = None
        self._prepare_epoch = 0
        self._preparation = None
        self._prepare_jobs = {}
        self._worker_closing = self._closing = False
        self._worker_cleanup = self._retry_pending = False
        self.last_close_failure = None
        self._player_unknown = False
        self._format_warning = ""
        self._wait_started = None
        self._revision = 0
        self._message = "音声：無効（Fake確認音）"
        self._warning = ""
        self._output_notice = ""

    def _owner(self):
        if get_ident() != self._owner_id:
            raise RuntimeError("audio actions require the GUI owner")

    def _touch(self, message=None):
        self._revision += 1
        if message is not None:
            self._message = message

    @property
    def synthesizer_revision(self):
        return self._synthesizer_revision

    def configure_synthesizer(self, factory, revision):
        """Replace a resource-free factory only after explicit physical release.

        The caller owns the conversation's idle boundary and its immutable config
        snapshot. This method does not enable audio or construct a backend. A
        repeated revision is a no-op, subject to the same release requirements.
        """
        self._owner()
        if (self._closing or self._enabled or not callable(factory)
                or not isinstance(revision, str) or not revision or "\x00" in revision):
            return False
        self.poll()
        if self.busy or not self.physically_closed:
            return False
        if revision == self._synthesizer_revision:
            return True
        self.synthesizer_factory = factory
        self._synthesizer_revision = revision
        self._character = self._preparation = None
        self._ready = False
        self._touch()
        return True

    @property
    def enabled(self):
        return self._enabled

    @property
    def ready(self):
        return (self._enabled and self._ready and not self._worker_closing
                and not self._closing and not self._player_unknown)

    def ready_for(self, character_id):
        return self.ready and self._character == character_id

    @property
    def can_stop(self):
        return bool(self._prepare_jobs or self._job or self._playing or self._clips or
                    (self._current and self._current.mode == "active"
                     and (not self._current.finished or self._current.pending)))

    @property
    def busy(self):
        return (self._preparing or self.can_stop or bool(self._drains)
                or self._worker_closing or self._player_unknown
                or (not self._enabled and not self.physically_closed))

    @property
    def revision(self):
        return self._revision

    @property
    def message(self):
        warnings = [w for w in (self._format_warning, self._warning) if w]
        suffix = (" / " + " / ".join(warnings)) if warnings else ""
        if self.cleanup_unconfirmed:
            message = "音声の終了未確認：処理・再生参照の帰還を待っています。"
        else:
            message = self._message
        notice = ("\n" + self._output_notice) if self._output_notice else ""
        return message + notice + suffix

    @property
    def cleanup_faulted(self):
        # Read the player first so a failed observation is included immediately.
        player_unconfirmed = self._player_flag("cleanup_unconfirmed")
        return bool(self._worker_cleanup or self._player_unknown or player_unconfirmed)

    @property
    def cleanup_unconfirmed(self):
        return bool(self.cleanup_faulted or
                    (self._wait_started is not None and monotonic() - self._wait_started >= 2
                     and (self._job or self._worker_closing or self._playing
                          or self._cancelled_preparation_pending())))

    @property
    def can_retry_cleanup(self):
        return bool((self._worker_cleanup and self._worker is not None
                     and self._worker.thread.is_alive()) or self._player_unknown or
                    self._player_flag("can_retry_cleanup") or self._garbage)

    @property
    def physically_closed(self):
        worker = self._worker
        worker_closed = worker is None or (not worker.thread.is_alive() and worker.resources_closed)
        player_closed = self._player is None or self._player_flag("physically_closed")
        return bool(worker_closed and player_closed and not self._player_unknown
                    and not self._prepare_jobs and self._job is None and not self._playing)

    def _player_flag(self, name):
        if self._player is None:
            return False
        try:
            return bool(getattr(self._player, name))
        except Exception:
            self._player_unknown = True
            return False

    def _player_quiet(self):
        try:
            return self._player is None or bool(self._player.is_quiescent())
        except Exception:
            self._player_unknown = True
            self._touch("再生資源の状態を確認できません。")
            return False

    def _session_dir(self):
        if self._session is not None:
            return self._session
        parent = self.root / "audio"
        for path in (parent, *parent.parents):
            if path.exists() and (path.is_symlink() or
                    getattr(path.stat(), "st_file_attributes", 0) & 0x400):
                raise ValueError("audio_namespace_invalid")
        parent.mkdir(exist_ok=True)
        session = parent / uuid4().hex
        session.mkdir()
        self._session = session
        return session

    def _cancelled_preparation_pending(self):
        return any(ticket.cancelled.is_set() for ticket in self._prepare_jobs.values())

    def _cancel_preparation(self, *, invalidate=False):
        waiting = False
        for ticket in self._prepare_jobs.values():
            if not ticket.cancelled.is_set():
                ticket.cancelled.set()
                waiting = True
        current = self._preparation
        if current is not None and (invalidate or current.cancelled.is_set()):
            current.cancelled.set()
            self._preparation = None
            self._ready = self._preparing = False
        if waiting:
            self._wait_started = monotonic()

    def _prepare(self, character_id):
        self._cancel_preparation(invalidate=True)
        self._prepare_epoch += 1
        ticket = _Preparation(self._prepare_epoch, character_id,
                              self._synthesizer_revision, self._worker)
        self._preparation = ticket
        self._prepare_jobs[ticket.epoch] = ticket
        self._character = character_id
        self._ready, self._preparing = False, True
        self._worker.commands.put(("prepare", ticket))

    def enable(self, character_id):
        self._owner()
        self.poll()
        if self._closing or not isinstance(character_id, str) or not character_id:
            return False
        if self.ready and self._character == character_id:
            return True
        if self.busy or (self._worker is not None and not self._worker.resources_closed
                         and not self._worker.thread.is_alive()):
            return False
        try:
            self._session_dir()
            if self._player is None or self._player_flag("physically_closed"):
                self._player = self.player_factory(parent=self.parent)
                arm = getattr(self._player, "arm_output", None)
                if arm is not None and not arm():
                    self._disable(output_notice=OUTPUT_UNAVAILABLE)
                    return False
            if self._worker is None:
                self._worker = _Worker(self.synthesizer_factory)
            self._output_notice = ""
            self._enabled = True
            self._prepare(character_id)
            self._touch("Fake確認音を準備しています。")
            return True
        except Exception:
            self._disable()
            self._touch("Fake音声の準備に失敗しました。テキスト会話は利用できます。")
            return False

    def _cancel_operation(self, operation):
        if operation is None or operation.mode == "cancelled":
            return
        operation.mode = "cancelled"
        operation.pending.clear()
        operation.quote = None
        for clip in tuple(operation.clips):
            self._release_clip(clip)
        operation.clips.clear()
        if self._job and self._job.operation is operation:
            self._job.cancelled.set()
            self._wait_started = monotonic()
        if self._playing and self._playing.operation is operation:
            self._wait_started = monotonic()
            try:
                self._player.stop()
            except Exception:
                self._player_unknown = True
                self._touch("音声の再生停止を確認できません。")

    def _cancel_operations(self):
        self._cancel_preparation()
        self._cancel_operation(self._current)
        for operation in self._drains:
            self._cancel_operation(operation)
        self._drains.clear()
        self._current = None
        self._format_warning = ""
        self._touch("音声を停止しました。")

    def cancel(self):
        self._owner()
        self._cancel_operations()
        self.poll()

    def _close_worker(self):
        if self._worker is not None and not self._worker_closing:
            self._worker_closing = True
            self._worker.commands.put(("close", None))
            self._wait_started = monotonic()

    def _shutdown_player(self):
        if self._player is not None:
            try:
                self._player.shutdown()
            except Exception:
                self._player_unknown = True
                self._touch("音声の再生資源終了を確認できません。")

    def _disable(self, *, output_notice=""):
        self._enabled = self._ready = False
        self._cancel_operations()
        self._close_worker()
        self._shutdown_player()
        self._output_notice = output_notice
        self._touch(DISABLED if self.physically_closed else DISABLED_WAITING)

    def disable(self):
        self._owner()
        self._disable()
        self.poll()

    def begin_close(self):
        self._owner()
        self._closing = True
        self.disable()

    def accepted(self, generation, character_id):
        self._owner()
        self._check_output()
        # A character switch cancels all audio; a new turn in the same
        # character freezes only the already inspected clips for draining.
        changed = character_id != self._character
        if changed:
            self._cancel_operation(self._current)
            for operation in self._drains:
                self._cancel_operation(operation)
            self._drains.clear()
        elif self._current is not None and self._current.mode == "active":
            old = self._current
            old.mode = "drain"
            old.pending.clear()
            old.quote = None
            if self._job and self._job.operation is old:
                self._job.cancelled.set()
            self._drains.append(old)
        self._current = None
        self._format_warning = ""
        if (self._enabled and not self._closing and not self._worker_closing
                and self._worker is not None and not self._player_unknown):
            self._current = _Operation(generation, character_id)
            if changed or self._preparation is None:
                self._prepare(character_id)
                self._touch("選択キャラクターのFake確認音を準備しています。")
            else:
                self._touch("Fake音声：セリフを待っています。")
        self.poll()

    def _operation(self, generation):
        operation = self._current
        return operation if operation and operation.generation == generation and operation.mode == "active" else None

    @staticmethod
    def _speech_chunks(text):
        chunker = StreamingTextChunker(min_chars=1)
        chunks = chunker.feed(text) + chunker.finish()
        return [c.speech_text for c in chunks if c.is_speakable and c.speech_text]

    def _extract(self, operation, text):
        for char in text:
            if operation.malformed:
                break
            if operation.reference_close is not None:
                # Skip quoted material, checking the boundaries of any inner 「…」.
                if char == operation.reference_close:
                    operation.reference_close = "』" if char == "」" else None
                elif char == "「" and operation.reference_close == "』":
                    operation.reference_close = "」"
                elif char in "「」『』":
                    operation.reference_close = None
                    operation.malformed = True
            elif operation.quote is None:
                if char == "「":
                    operation.quote = ""
                elif char == "『":
                    operation.reference_close = "』"
                elif char in "」』":
                    operation.malformed = True
            elif char in "「『』":
                operation.malformed = True
                operation.quote = None
            elif char == "」":
                operation.pending.extend(self._speech_chunks(operation.quote))
                operation.quote = None
            else:
                operation.quote += char
        if operation.malformed:
            self._format_warning = "セリフ記法を確認できないため、以後の音声抽出を停止しました。"
            self._touch()

    def delta(self, generation, text):
        self._owner()
        operation = self._operation(generation)
        if operation is None or operation.finished:
            return
        try:
            if not isinstance(text, str) or "\x00" in text:
                raise ValueError()
            value = operation.raw + text
            if len(value.encode("utf-8")) > MAX_TEXT_BYTES:
                raise ValueError()
            operation.raw = value
            self._extract(operation, text)
            self.poll()
        except Exception:
            self._cancel_operation(operation)
            self._touch("音声抽出に失敗しました。テキスト本文・保存は維持します。")

    def complete(self, generation, canonical_text):
        self._owner()
        operation = self._operation(generation)
        if operation is None or operation.finished:
            return
        if not operation.raw:
            # The provider may send a final without any text deltas.
            self.delta(generation, canonical_text)
            if self._operation(generation) is not operation:
                return
        if canonical_text != operation.raw:
            self._cancel_operation(operation)
            self._touch("完成本文が途中表示と異なるため、この返答の音声を停止しました。")
        else:
            operation.finished = True
            if operation.quote is not None or operation.reference_close is not None:
                operation.quote = None
                operation.reference_close = None
                operation.malformed = True
                self._format_warning = "閉じていない台詞・引用を読み飛ばしました。確認済み音声だけを再生します。"
                self._touch()
            self.poll()

    def complete_speech(self, generation, speech):
        """Accept only the typed observer's complete speech segments."""
        self._owner()
        operation = self._operation(generation)
        if operation is None or operation.finished:
            return
        try:
            chunks = [chunk for text in speech for chunk in self._speech_chunks(text)]
        except ValueError:
            self._cancel_operation(operation)
            self._touch("音声抽出に失敗しました。テキスト本文・保存は維持します。")
            return
        self._complete_speech_chunks(generation, chunks)

    def _complete_speech_chunks(self, generation, chunks):
        """Queue the exact clips for the active, unfinished generation."""
        self._owner()
        operation = self._operation(generation)
        if operation is None or operation.finished:
            return False
        operation.finished = True
        operation.pending.extend(chunks)
        self.poll()
        return True

    def failed(self, generation):
        self._owner()
        operation = self._operation(generation)
        if operation is not None:
            self._cancel_operation(operation)
            self._touch("LLM失敗のため、この返答の音声を停止しました。")
        self.poll()

    def _release_clip(self, clip):
        self._clips.pop(clip.id, None)
        try:
            clip.path.unlink(missing_ok=True)
            self._garbage.discard(clip.path)
        except OSError:
            self._garbage.add(clip.path)
            self._warning = "補助音声を削除できませんでした（再生・保存の終了とは別です）。"
        self._touch()

    def _worker_events(self):
        if self._worker is None:
            return
        while True:
            try:
                kind, value = self._worker.events.get_nowait()
            except Empty:
                break
            if kind in ("ready", "prepare_failed", "prepare_discarded"):
                ticket = value
                if ticket is None:
                    # Resource-free factory construction failed before commands
                    # could run. Its return settles every unstarted preparation.
                    for pending in self._prepare_jobs.values():
                        pending.cancelled.set()
                        pending.settled.set()
                    self._prepare_jobs.clear()
                    self._ready = self._preparing = False
                    self._preparation = None
                    self._worker_closing = True
                    self._cancel_operation(self._current)
                    self._touch("Fake音声の準備に失敗しました。テキスト会話は利用できます。")
                    continue
                if (ticket.worker is not self._worker or not ticket.settled.is_set()
                        or self._prepare_jobs.get(ticket.epoch) is not ticket):
                    continue
                del self._prepare_jobs[ticket.epoch]
                if ticket is not self._preparation:
                    continue
                self._preparing = False
                valid = (not ticket.cancelled.is_set() and self._enabled
                         and not self._worker_closing and not self._closing
                         and ticket.revision == self._synthesizer_revision)
                if kind == "ready" and valid:
                    self._ready = True
                    self._touch("Fake確認音：READY（実TTSではありません）。")
                elif kind == "prepare_failed" and valid:
                    self._ready = False
                    self._cancel_operation(self._current)
                    self._touch("Fake音声の準備に失敗しました。テキスト会話は利用できます。")
            elif kind == "readiness_lost":
                preparation, job = value
                if preparation is self._preparation:
                    self._preparation = None
                    self._ready = self._preparing = False
                    operation = self._current
                    if (self._enabled and not self._closing and not self._worker_closing
                            and operation is not None and operation.mode == "active"
                            and operation is not job.operation):
                        self._prepare(operation.character)
                        self._touch("音声生成資源を次の返答に向けて準備し直しています。")
                    else:
                        self._touch("音声生成資源の準備が失われました。テキスト会話は維持します。")
            elif kind in ("generated", "generation_failed", "discarded"):
                ticket = value
                if self._job is ticket:
                    self._job = None
                operation = ticket.operation
                valid = (kind == "generated" and not ticket.cancelled.is_set()
                         and operation is self._current and operation.mode == "active"
                         and self.ready)
                if valid:
                    for old in self._drains:
                        self._cancel_operation(old)
                    self._drains.clear()
                    operation.clips.append(ticket)
                    self._touch("Fake確認音を生成・検査しました。")
                else:
                    self._release_clip(ticket)
                    if kind == "generation_failed" and operation.mode == "active":
                        self._cancel_operation(operation)
                        self._touch("Fake音声の生成・検査に失敗しました。テキスト会話は維持します。")
            elif kind in ("close_failed", "return_unconfirmed"):
                if kind == "return_unconfirmed":
                    # The worker still owns the old peer/lease. Do not queue a
                    # fresh prepare or silently retry an uncertain return.
                    self._enabled = self._ready = False
                    self._worker_closing = True
                    self._cancel_operations()
                    self._shutdown_player()
                self.last_close_failure = value
                self._worker_cleanup = True
                self._retry_pending = False
                self._touch("音声生成資源の終了を確認できません。")
            elif kind == "closed":
                self._worker_cleanup = self._preparing = self._retry_pending = False
                self._touch()
        if not self._worker.thread.is_alive() and not self._worker.resources_closed:
            if not self._worker_cleanup:
                self._worker_cleanup = True
                self._touch("生成workerの終了を確認できません。")
        if (not self._worker.thread.is_alive() and self._worker.resources_closed
                and self._job is None and not self._prepare_jobs):
            self._worker = None
            self._worker_closing = False
            self._preparing = False

    def _player_events(self):
        if self._player is None:
            return
        try:
            events = self._player.poll()
            for kind, identity, outcome in events:
                clip = self._playing
                if clip is None or clip.id != identity:
                    continue
                if kind == "released":
                    self._playing = None
                    self._release_clip(clip)
                elif kind == "terminal" and outcome not in ("completed", "cancelled"):
                    self._cancel_operation(clip.operation)
                    self._touch("Fake音声を再生できませんでした。テキスト会話は維持します。")
                elif kind == "release_failed":
                    self._touch("再生参照の解放を確認できません。")
                elif kind == "started" and clip.operation.mode != "cancelled" and self._enabled and not self._closing:
                    self._touch("Fake確認音を再生中です。")
        except Exception:
            self._player_unknown = True
            self._touch("再生資源の状態を確認できません。")

    def _pump(self):
        if self._closing or not self._enabled or self._player_unknown:
            return
        operation = self._current
        if (self.ready and self._job is None and operation is not None
                and operation.mode == "active" and operation.pending
                and len(self._clips) < self.max_clips and len(self._garbage) < 32):
            text = operation.pending.popleft()
            clip = _Clip(operation, operation.next_seq, text,
                         self._session_dir() / (uuid4().hex + ".wav"))
            operation.next_seq += 1
            self._clips[clip.id] = clip
            self._job = clip
            self._worker.commands.put(("generate", clip))
            self._touch("Fake確認音を順次生成しています。")
        if self._playing is not None or self._player is None or not self._player_quiet():
            return
        candidates = [*self._drains, self._current]
        for operation in candidates:
            if operation is None or operation.mode == "cancelled" or not operation.clips:
                continue
            clip = operation.clips[0]
            try:
                if _inspect(clip.path) != clip.fingerprint:
                    raise ValueError("audio_artifact_changed")
                operation.clips.popleft()
                self._playing = clip
                accepted = self._player.play(
                    clip.path, playback_id=clip.id,
                    start_authorized=lambda item=clip: (
                        self._playing is item and item.operation.mode in ("active", "drain")
                        and not self._closing and self._enabled))
                if accepted is False and self._playing is clip and self._player_quiet():
                    self._playing = None
                    self._release_clip(clip)
                    self._cancel_operation(operation)
                    self._touch("Fake音声の再生開始を確認できませんでした。")
            except Exception:
                if self._playing is clip and self._player_quiet():
                    self._playing = None
                    self._release_clip(clip)
                self._cancel_operation(operation)
                self._touch("Fake音声を再生できませんでした。テキスト会話は維持します。")
            break

    def poll(self):
        self._owner()
        self._check_output()
        self._worker_events()
        self._player_events()
        self._drains = [o for o in self._drains if o.clips or
                        (self._playing is not None and self._playing.operation is o)]
        if (self._job is None and self._playing is None and not self._worker_closing
                and not self._cancelled_preparation_pending()):
            self._wait_started = None
        self._pump()
        self._check_output()
        operation = self._current
        if (self.ready and self._playing is None and self._job is None and not self._clips
                and not self._drains and operation is not None and operation.mode == "active"
                and not operation.pending and self._message in (
                    "Fake確認音を再生中です。", "Fake確認音を生成・検査しました。",
                    "Fake確認音を順次生成しています。")):
            self._touch("Fake音声：再生完了・READY。" if operation.finished else
                        "Fake音声：次のセリフを待っています。")
        if not self._enabled and self.physically_closed:
            if self._player is not None:
                self._player = None
                self._touch()
            if self._message == DISABLED_WAITING:
                self._touch(DISABLED)

    def _check_output(self):
        problem = getattr(self._player, "output_problem", "") if self._enabled else ""
        if problem:
            # Audio is the only authority revoked here. Text still owns the turn.
            self._disable(output_notice=problem)

    def retry_cleanup(self):
        self._owner()
        if self._worker_cleanup and not self._retry_pending and self._worker is not None:
            self._retry_pending = True
            self._worker.commands.put(("close", None))
        if self._player is not None and (self._player_unknown or self._player_flag("can_retry_cleanup")):
            try:
                self._player.retry_cleanup()
                if self._player_quiet():
                    if not self._enabled:
                        self._player.shutdown()
                    self._player_unknown = False
            except Exception:
                self._player_unknown = True
                self._touch("再生資源の終了を再確認できません。")
        for path in tuple(self._garbage):
            try:
                path.unlink(missing_ok=True)
                self._garbage.remove(path)
            except OSError:
                pass
        if not self._garbage:
            self._warning = ""
        self.poll()
