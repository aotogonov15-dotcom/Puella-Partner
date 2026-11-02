"""S2 behavior through the actual Qt owner, SQLite thread and Responses thread."""
from dataclasses import replace
from threading import Event, get_ident

import pytest
from PySide6.QtWidgets import QMessageBox

from app.models.llm_settings import LLMSettings
from app.llm.offline import synthetic_events
from app.s1.model import InitialWrite, TerminalWrite
from app.s1.storage import Sandbox, StorageWorker
from app.s1.window import ConversationWindow
from app.s2.composition import create_controller, synthetic_profiles
from test_s1_gui import wait


class Stream:
    def __init__(self, events, *, gate=None, entered=None, close_gate=None, close_entered=None, fail_close=None):
        self.iterator = iter(events)
        self.gate, self.entered = gate, entered
        self.close_gate, self.close_entered = close_gate, close_entered
        self.fail_close = fail_close
        self.threads, self.close_calls = [], 0

    def __iter__(self):
        return self

    def __next__(self):
        self.threads.append(get_ident())
        event = next(self.iterator)
        if self.gate and event.get("type") == "response.completed":
            self.entered.set()
            assert self.gate.wait(4)
        if isinstance(event, Exception):
            raise event
        return event

    def close(self):
        self.threads.append(get_ident())
        self.close_calls += 1
        if self.close_gate:
            self.close_entered.set()
            assert self.close_gate.wait(4)
        if self.fail_close and self.fail_close[0]:
            raise OSError("synthetic private close detail")


    retry_close = close


class Client:
    def __init__(self, stream, *, create_error=None, fail_close=None, close_gate=None, close_entered=None):
        self.responses = self
        self.stream, self.create_error, self.fail_close = stream, create_error, fail_close
        self.close_gate, self.close_entered = close_gate, close_entered
        self.calls, self.threads, self.close_calls = [], [], 0

    def bind_control(self, control):
        self.control = control

    def create(self, **payload):
        self.threads.append(get_ident())
        self.calls.append(payload)
        if self.create_error:
            raise self.create_error
        return self.stream

    def close(self):
        self.threads.append(get_ident())
        self.close_calls += 1
        if self.close_gate:
            self.close_entered.set()
            assert self.close_gate.wait(4)
        if self.fail_close and self.fail_close[0]:
            raise OSError("synthetic private client detail")


    retry_close = close


@pytest.fixture
def s2(qapp, tmp_path):
    controllers, clients, workers, gates, faults = [], [], [], [], []
    def make(*, hook=None, profiles=None, settings=None, client_builder=None, target=None):
        target = target or Sandbox.prepare(tmp_path / ("s2-" + str(len(controllers))), create=True)
        storage = StorageWorker(target, hook=hook)
        def factory(options):
            client = client_builder() if client_builder else Client(Stream(synthetic_events("合成の最終本文\n🙂")))
            client.options = options
            clients.append(client)
            return client
        controller = create_controller(target, storage=storage, client_factory=factory,
            profiles=profiles, settings=settings, close_timeout=.05)
        original = controller.generation_factory
        def track(request):
            worker = original(request)
            workers.append(worker)
            return worker
        controller.generation_factory = track
        controllers.append(controller)
        wait(qapp, lambda: controller.can_send)
        return controller
    make.clients, make.workers, make.gates, make.faults = clients, workers, gates, faults
    yield make
    for gate in gates:
        gate.set()
    for fault in faults:
        fault[0] = False
    for worker in workers:
        worker.stop()
        worker.retry_cleanup()
    for worker in workers:
        wait(qapp, lambda: worker.physically_finished, timeout=5)
    for controller in controllers:
        controller.timer.stop()
        controller.storage._store.hook = lambda *args: None
        if not controller.storage.physically_closed:
            if controller.storage._closing:
                wait(qapp, lambda: controller.storage.physically_closed)
            else:
                future = controller.storage.submit("close")
                wait(qapp, future.done)
                wait(qapp, lambda: controller.storage.physically_closed)


def close(qapp, controller):
    controller.begin_close()
    wait(qapp, lambda: controller.state == "closed")
    assert controller.storage.physically_closed


def test_request_is_frozen_before_commit_and_successful_history_survives_restart(qapp, s2):
    entered, release = Event(), Event()
    s2.gates.append(release)
    commands = []
    def hook(stage, command, connection):
        if isinstance(command, InitialWrite) and stage == "before_commit":
            commands.append(command)
            entered.set()
            assert release.wait(4)
    profiles = synthetic_profiles()
    profiles['s1-akari'] = replace(profiles['s1-akari'], detailed_prompt="詳細指示\n" + "あ🙂" * 10000)
    settings = LLMSettings(model="offline-model-a", max_output_tokens=1234)
    controller = s2(hook=hook, profiles=profiles, settings=settings)
    user = "  合成入力\n改行 🙂  "
    assert controller.send(user)
    wait(qapp, entered.is_set)
    assert not s2.clients
    frozen = controller.active.request
    profiles['s1-akari'].personality.append("後から変更した設定")
    controller.llm_settings = replace(settings, model="offline-model-b")
    release.set()
    wait(qapp, lambda: controller.can_send)
    payload = s2.clients[0].calls[0]
    assert payload['instructions'] == frozen.persona
    assert "後から変更" not in payload['instructions'] and "詳細指示" in payload['instructions']
    assert payload['input'] == [{'role':'user', 'content':user}]
    assert payload['model'] == 'offline-model-a' and payload['max_output_tokens'] == 1234
    assert controller.snapshot.turns[-1].assistant == "合成の最終本文\n🙂"
    assert controller.send("次の合成入力")
    wait(qapp, lambda: controller.can_send)
    next_payload = s2.clients[1].calls[0]
    assert next_payload['model'] == 'offline-model-b'
    assert "後から変更" in next_payload['instructions']
    assert next_payload['input'] == [
        {'role':'user','content':user}, {'role':'assistant','content':"合成の最終本文\n🙂"},
        {'role':'user','content':"次の合成入力"}]
    for client in s2.clients:
        assert len(client.calls) == 1 and client.close_calls == 1
        assert set(client.threads + client.stream.threads) == {client.threads[0]}
        assert client.threads[0] != get_ident()
        assert client.options.max_retries == 0 and not client.options.trust_env
    target = controller.storage.target
    close(qapp, controller)
    count = len(s2.clients)
    restarted = s2(target=Sandbox.prepare(target.root))
    assert len(restarted.snapshot.turns) == 2 and len(s2.clients) == count
    close(qapp, restarted)


@pytest.mark.parametrize('outcome', ['incomplete','failed','error','stream_ended','timeout','authentication','rate_limit','connection'])
def test_partial_errors_never_become_success_and_are_body_free(qapp, s2, outcome, capsys):
    secret = 'synthetic-sensitive-provider-body'
    events = list(synthetic_events('途中の合成delta'))
    if outcome == 'stream_ended':
        events.pop()
    elif outcome in ('incomplete','failed'):
        events[-1]['type'] = 'response.' + outcome
        events[-1]['response']['status'] = outcome
        events[-1]['response']['error'] = {'message': secret}
    elif outcome == 'error':
        events[-1] = {'type':'error','sequence_number':events[-1]['sequence_number'], 'code':'unrecognized','message':secret}
    class HttpError(Exception):
        def __init__(self, status):
            self.status_code = status
            super().__init__(secret)
    errors = {'timeout':TimeoutError(secret), 'authentication':HttpError(401),
              'rate_limit':HttpError(429), 'connection':ConnectionError(secret)}
    controller = s2(client_builder=lambda: Client(Stream(events), create_error=errors.get(outcome)))
    window = ConversationWindow(controller)
    assert controller.send('失敗時の合成入力')
    wait(qapp, lambda: controller.can_send)
    assert controller.snapshot.turns[-1].status == 'FAILED'
    assert controller.snapshot.turns[-1].assistant is None and not controller.unsaved_text
    assert secret not in controller.message and secret not in window.status.text()
    notice = controller.message
    for _ in range(5):controller.poll()
    assert controller.message == notice
    assert len(s2.clients) == 1 and len(s2.clients[0].calls) == 1
    assert s2.clients[0].close_calls == 1
    captured = capsys.readouterr()
    assert secret not in captured.out + captured.err
    close(qapp, controller)
    window.close()


@pytest.mark.parametrize('operation', ['stop','resume','switch'])
def test_cancel_before_late_final_blocks_reuse_until_physical_return(qapp, s2, operation):
    entered, release = Event(), Event()
    s2.gates.append(release)
    controller = s2(client_builder=lambda: Client(Stream(synthetic_events('遅延した合成完成文'),gate=release,entered=entered)))
    assert controller.send('取消前の合成入力')
    wait(qapp, entered.is_set)
    old_conversation = controller.snapshot.selected
    destination = controller.snapshot.conversations[-1].id
    if operation == 'switch':
        assert controller.switch(destination)
    elif operation == 'resume':
        controller.interrupt_resume()
    else:
        controller.stop()
    wait(qapp, lambda: controller.active.terminal_saved)
    assert not controller.can_send and not s2.workers[-1].physically_finished
    assert controller.snapshot.selected == old_conversation
    release.set()
    wait(qapp, lambda: controller.can_send)
    assert len(s2.clients) == 1
    if operation == 'switch':
        assert controller.snapshot.selected == destination and not controller.snapshot.turns
        controller.switch(old_conversation)
        wait(qapp, lambda: controller.can_send)
    assert controller.snapshot.turns[-1].status == 'CANCELLED'
    assert controller.snapshot.turns[-1].assistant is None
    close(qapp, controller)


def test_accepted_final_survives_stop_while_close_is_blocking(qapp, s2):
    entered, release = Event(), Event()
    s2.gates.append(release)
    controller = s2(client_builder=lambda: Client(Stream(synthetic_events('保存する合成完成文')),
                                                   close_gate=release,close_entered=entered))
    window = ConversationWindow(controller)
    assert controller.send('完成優先の合成入力')
    wait(qapp, entered.is_set)
    wait(qapp, lambda: controller.active.terminal_saved)
    assert controller.active.terminal.status == 'SUCCEEDED'
    controller.stop()
    window.close()
    wait(qapp, lambda: controller.shutdown_unconfirmed)
    assert not controller.storage.physically_closed and not s2.workers[-1].physically_finished
    assert '終了未確認' in window.status.text()
    for _ in range(5):controller.poll()
    assert '終了未確認' in window.status.text()
    release.set()
    wait(qapp, lambda: controller.state == 'closed')
    assert controller.storage.physically_closed and s2.workers[-1].physically_finished
    restarted = s2(target=Sandbox.prepare(controller.storage.target.root))
    assert restarted.snapshot.turns[-1].assistant == '保存する合成完成文'
    assert restarted.snapshot.turns[-1].status == 'SUCCEEDED'
    close(qapp, restarted)


@pytest.mark.parametrize('resolution', ['retry','discard'])
def test_completed_save_failure_resolves_without_second_llm_call(qapp, s2, monkeypatch, resolution):
    failures = [1]
    def hook(stage, command, connection):
        if isinstance(command, TerminalWrite) and command.status == 'SUCCEEDED' and stage == 'before_commit' and failures[0]:
            failures[0] -= 1
            raise OSError('synthetic-save-failure')
    controller = s2(hook=hook)
    window = ConversationWindow(controller)
    assert controller.send('再保存を検証する合成入力')
    wait(qapp, lambda: controller.state == 'unsaved')
    assert controller.unsaved_text == '合成の最終本文\n🙂'
    window.copy_button.click()
    assert qapp.clipboard().text() == controller.unsaved_text
    assert not controller.send('拒否する次の入力')
    assert not controller.switch(controller.snapshot.conversations[-1].id)
    if resolution == 'retry':
        window.retry_button.click()
    else:
        monkeypatch.setattr(QMessageBox,'question',lambda *args:QMessageBox.Yes)
        window.discard_button.click()
    wait(qapp, lambda: controller.can_send)
    assert len(s2.clients) == 1 and len(s2.clients[0].calls) == 1
    assert controller.snapshot.turns[-1].status == ('SUCCEEDED' if resolution == 'retry' else 'CANCELLED')
    qapp.clipboard().clear()
    close(qapp, controller)
    window.close()


@pytest.mark.parametrize('resource', ['stream','client'])
def test_close_failure_keeps_owner_until_same_thread_cleanup_retry(qapp, s2, resource):
    fault = [True]
    s2.faults.append(fault)
    def builder():
        stream = Stream(synthetic_events('close再試行前に保存する合成本文'), fail_close=fault if resource=='stream' else None)
        return Client(stream,fail_close=fault if resource=='client' else None)
    controller = s2(client_builder=builder)
    window = ConversationWindow(controller)
    assert controller.send('close障害の合成入力')
    wait(qapp, lambda: controller.state == 'cleanup_unconfirmed')
    assert controller.active.terminal_saved and controller.active.terminal.status == 'SUCCEEDED'
    assert not controller.can_send and controller.can_retry_cleanup and window.retry_button.isEnabled()
    worker = s2.workers[-1]
    controller.begin_close()
    wait(qapp, lambda: controller.shutdown_unconfirmed)
    assert not worker.physically_finished and not controller.storage.physically_closed
    fault[0] = False
    window.retry_button.click()
    wait(qapp, lambda: controller.state == 'closed')
    client = s2.clients[0]
    assert len(client.calls) == 1 and worker.physically_finished
    assert set(client.threads + client.stream.threads) == {client.threads[0]}
    assert (client.stream.close_calls,client.close_calls) == ((2,1) if resource=='stream' else (1,2))


def test_invalid_settings_reject_before_save_or_client_creation(qapp, s2):
    controller = s2(settings=LLMSettings(model=''))
    assert not controller.send('未受付の合成入力')
    assert controller.snapshot.turns == () and not s2.clients and controller.active is None
    close(qapp, controller)


def test_gui_persists_canonical_final_instead_of_provisional_delta(qapp, s2):
    events = list(synthetic_events("暫定deltaの合成文"))
    events[-1]['response']['output'][0]['content'][0]['text'] = "正規の完成全文\n🙂"
    controller = s2(client_builder=lambda: Client(Stream(events)))
    assert controller.send("正本確認の合成入力")
    wait(qapp, lambda: controller.can_send)
    assert controller.snapshot.turns[-1].assistant == "正規の完成全文\n🙂"
    close(qapp, controller)
