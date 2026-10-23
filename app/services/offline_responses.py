"""明示Fake用の固定Responses境界。SDK・credential・通信・資源を持たない。"""

from types import SimpleNamespace


class FakeClient:
    def __init__(self, *, record_requests=True):
        self.responses = self
        self._record_requests = record_requests
        self.calls = []
        self.options = []

    def with_options(self, **options):
        if self._record_requests:
            self.options.append(options)
        return self

    def stream(self, **kwargs):
        if self._record_requests:
            self.calls.append(kwargs)
        return FakeStream()

    def create(self, **kwargs):
        if self._record_requests:
            self.calls.append(kwargs)
        return FakeStream().get_final_response()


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
