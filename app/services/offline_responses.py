"""明示Fake用の固定Responses境界。SDK・credential・通信・資源を持たない。"""

from types import SimpleNamespace
from threading import Lock


class FakeClient:
    def __init__(self, *, record_requests=True, first_tts_trial=False):
        if type(first_tts_trial) is not bool:
            raise ValueError('explicit fixed Fake response required')
        self.responses = self
        self._record_requests = record_requests
        self._first_tts_trial = first_tts_trial
        self._trial_consumed = False
        self._trial_lock = Lock()
        self.calls = []
        self.options = []

    def with_options(self, **options):
        if self._record_requests:
            self.options.append(options)
        return self

    def stream(self, **kwargs):
        if self._record_requests:
            self.calls.append(kwargs)
        return self._response()

    def create(self, **kwargs):
        if self._record_requests:
            self.calls.append(kwargs)
        return self._response().get_final_response()

    def _response(self):
        if not self._first_tts_trial:return FakeStream()
        with self._trial_lock:
            if self._trial_consumed:raise RuntimeError('fixed Fake trial already consumed')
            self._trial_consumed=True # No retry/refund, including consumer failure.
        return FirstTtsTrialStream()


class FakeStream:
    TEXT = "これは隔離した合成Smoke応答です。音声と保存の終了を確認します。"

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def __iter__(self):
        yield SimpleNamespace(type="response.output_text.delta", delta=self.TEXT)

    def get_final_response(self):
        return SimpleNamespace(status="completed", error=None, incomplete_details=None,
                               output_text=self.TEXT)


class FirstTtsTrialStream(FakeStream):
    # One sentence/one existing chunk, fixed in source; never private input.
    TEXT = 'こんにちは、音声の接続を確認します。'
