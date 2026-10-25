"""Passive, bounded facts; no authority, acknowledgement or cleanup driver."""
from PySide6.QtCore import QObject
from shiboken6 import isValid

from app.smoke.tts_diagnostics import WorkerDiagnostic


class FirstTrialObserver(QObject):
    def __init__(self,window):
        super().__init__(window)
        self.window=window
        self.tts=window.product_composition.tts
        self.player=window.product_composition.player
        self.counts=dict(generation_accepted=0,generated=0,generation_failed=0,
                         playback_started=0,playback_finished=0,source_released=0,
                         watermark_encode_reported=0)
        self.unknown=False
        self._diagnostic_generation=None
        self._outputs=[]
        self.tts.generation_request_accepted.connect(lambda _:self._count('generation_accepted'))
        self.tts.generation_succeeded.connect(self._generated)
        self.tts.generation_failed.connect(lambda _:self._count('generation_failed'))
        self.tts.worker_diagnostic.connect(self._diagnostic)
        self.player.playback_attempt_started.connect(lambda _:self._count('playback_started'))
        self.player.playback_terminal.connect(self._terminal)
        self.player.source_released.connect(lambda _:self._count('source_released'))
        self.player.source_release_failed.connect(lambda _:self._failed())

    def _count(self,key):
        # Counts are evidence only; existing real admission enforces execution.
        self.counts[key]=min(2,self.counts[key]+1)
        if self.counts[key]>1:self.unknown=True

    def _failed(self):self.unknown=True

    def _generated(self,result):
        self._count('generated')
        if len(self._outputs)<1:self._outputs.append(result.output_path)

    def _terminal(self,event):
        if event.outcome=='completed':self._count('playback_finished')
        else:self.unknown=True

    def _diagnostic(self,event):
        if type(event) is not WorkerDiagnostic or event.event!='watermark_encode_returned':
            self.unknown=True;return
        worker=self.tts._current_worker
        if (type(event.worker_generation) is not int or worker is None
                or event.worker_generation!=worker.generation):
            self.unknown=True;return
        if self._diagnostic_generation is None:self._diagnostic_generation=event.worker_generation
        if event.worker_generation!=self._diagnostic_generation:
            self.unknown=True;return
        self._count('watermark_encode_reported')

    def snapshot(self):
        try:
            root=self.window.product_composition
            startup=root.startup;p=self.window.persistence_product
            return dict(observation='unknown' if self.unknown else 'observed',**self.counts,
                qt_disposed=root.qt_disposed,store_closed=root.store.observe().physically_closed,
                settings_closed=startup.settings_worker.physically_closed,
                persistence_settled=p.shutdown.observe().settled,
                tts_quiet=self.tts.is_quiescent(),player_quiet=self.player.is_quiescent(),
                speech_quiet=self.window.speech_pipeline.is_quiescent(),
                queue_quiet=self.window.audio_playback_queue.is_quiescent(),
                wav_registry_closed=self.tts.owned_wav_registry_closed,
                generated_wavs_deleted=bool(self._outputs) and all(not p.exists() for p in self._outputs),
                activation_retired=root.orchestrator.shutdown_cleanup_complete,
                natives_disposed=all(not isValid(p) for p in (root,self.tts,self.player,self.window)))
        except Exception:
            self.unknown=True
            return dict(observation='unknown',**self.counts)
