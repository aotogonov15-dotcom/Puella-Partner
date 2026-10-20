"""Current v2 bounded trial: offline only, fixed product custody, no credential IO."""

from contextvars import ContextVar
from hashlib import sha256
import json
import os
import re
import sqlite3
from threading import Lock
from io import BytesIO
import wave

from app.models.model_capacity import CAPACITY, CAPACITY_CLOCK
from app.services.openai_chat_service import OpenAIChatService, OpenAIChatServiceError
from app.smoke.budget import RequestBudget
from app.smoke.paths import IsolationError, SmokePaths


ENDPOINT = "https://api.openai.com/v1/responses"
LONG_TEXT = "合成試験の設定です。" * 5000  # exactly 50,000 Japanese characters


class TrialPaths(SmokePaths):
    TRIAL_MARKER = ".puella-bounded-trial.json"

    def __init__(self, root, *, trial_id, model, max_output_tokens):
        if type(trial_id) is not str or re.fullmatch("[0-9a-f]{32}", trial_id) is None:
            raise IsolationError("explicit trial id required")
        if model != CAPACITY.model or type(max_output_tokens) is not int or not 16 <= max_output_tokens <= CAPACITY.output_reservation:
            raise IsolationError("exact model and explicit output ceiling within product reservation required")
        CAPACITY_CLOCK.validate(CAPACITY, model=model)
        super().__init__(root)
        self.identity = trial_id
        self.quota = self.root / "quota"
        self.contract = dict(format="puella-bounded-trial-v1", trial_id=trial_id, root=str(self.root),
                             model=model, max_requests=3, max_output_tokens=max_output_tokens,
                             capacity_revision=CAPACITY.revision, capacity_expires_at=CAPACITY.expires_at,
                             product_output_reservation=CAPACITY.output_reservation,
                             api="responses", endpoint=ENDPOINT, text_only=True, reasoning="minimal",
                             truncation="disabled", store=False, sdk_retry=0, persistent=True,
                             transport="offline-fake-only", real_api_authorized=False)

    @staticmethod
    def character():
        return dict(character_id="smoke-test", display_name="Smoke Test", first_person="私",
                    personality=["テスト"], speaking_style=["簡潔"], relationship="テスト",
                    response_rules=["合成テスト入力だけを使用する"], voice_profile_id="smoke-voice",
                    detailed_prompt=LONG_TEXT)

    def initialize(self):
        if self.root.exists():
            raise IsolationError("trial initialization requires a nonexistent root; never reset")
        super().prepare(identity=self.identity)
        (self.characters / "smoke-test.json").write_text(json.dumps(self.character()), encoding="utf-8")
        # Empty explicit INI. Product SettingsWorker owns subsequent writes.
        with self.settings.open("xb") as file:
            file.flush()
            os.fsync(file.fileno())
        RequestBudget.initialize_trial(self)
        RequestBudget._publish(self.root / self.TRIAL_MARKER, self.contract)
        return self.reopen()

    def reopen(self):
        # Never call base prepare on restart: it can initialize an empty root.
        self.validate_trial()
        rows = RequestBudget(self).inspect_trial()
        if rows:
            store, conversations = self.database_identity()
            if store != rows[0][3] or conversations != {rows[0][2]}:
                raise IsolationError("trial database identity changed")
            value = self.settings_snapshot()
            refs = value.mains + ((value.last_conversation,) if value.last_conversation else ()) if value else ()
            if (not refs or any((ref.store_id, ref.conversation_id.value) != (store, rows[0][2]) for ref in refs)):
                raise IsolationError("trial settings identity changed")
        return self

    def validate_trial(self, *, check_settings=True):
        self.validate()
        if (self.root / self.TRIAL_MARKER).read_bytes() != RequestBudget._bytes(self.contract):
            raise IsolationError("trial plan changed or unknown")
        marker = json.loads((self.root / self.MARKER).read_text(encoding="utf-8"))
        if marker != dict(format="puella-isolated-smoke-v1", id=self.identity):
            raise IsolationError("trial root identity changed")
        if not self.settings.is_file() or not self.budget.is_file():
            raise IsolationError("trial durable data missing")
        expected = {"smoke-test.json"}
        if {p.name for p in self.characters.iterdir()} != expected:
            raise IsolationError("unknown trial character")
        if (self.characters / "smoke-test.json").read_text(encoding="utf-8") != json.dumps(self.character()):
            raise IsolationError("synthetic Character modified")
        voice = dict(voice_profile_id="smoke-voice", revision=1, neutral=dict(reference_audio="synthetic.wav"))
        if ({p.name for p in self.voices.iterdir()} != {"smoke-voice.json"}
                or json.loads((self.voices / "smoke-voice.json").read_text()) != voice):
            raise IsolationError("unknown trial voice")
        audio = BytesIO()
        with wave.open(audio, "wb") as wav:
            wav.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
            wav.writeframes(b"\0\0" * 2400)
        if ({p.name for p in self.assets.iterdir()} != {"synthetic.wav"}
                or (self.assets / "synthetic.wav").read_bytes() != audio.getvalue()):
            raise IsolationError("unknown synthetic asset")
        if check_settings:
            value = self.settings_snapshot()
            if value:
                refs = value.mains + ((value.last_conversation,) if value.last_conversation else ())
                if (value.last_character_id not in {None, "smoke-test"}
                        or any(ref.character_id != "smoke-test" for ref in refs)):
                    raise IsolationError("foreign Character settings")
        # No new arbitrary top-level configuration/data. Existing product control
        # paths are reused, including its intent, emergency directory and locks.
        allowed = {self.MARKER, self.TRIAL_MARKER, "request-budget.sqlite3", "request-budget.sqlite3-journal",
                   "quota", "PuellaPartner", "PuellaPartnerEmergency", "settings.ini", "settings.ini.lock",
                   "settings.ini.product-settings.lock", ".PuellaPartner.conversations.intent.v1",
                   ".PuellaPartner.conversations.guard.v1", "characters", "voices", "assets", "wav",
                   "cache", "tmp", "worker", "diagnostics"}
        if any(p.name not in allowed for p in self.root.iterdir()):
            raise IsolationError("unknown trial root entry")

    def settings_snapshot(self):
        if self.settings.stat().st_size == 0:
            return None  # initial INI: do not import Qt before environment isolation
        from PySide6.QtCore import QSettings
        from app.services.user_settings import SettingsWorker, decode
        settings = QSettings(str(self.settings), QSettings.Format.IniFormat)
        settings.setFallbacksEnabled(False)
        keys = settings.allKeys()
        if keys not in ([], [SettingsWorker.KEY]):
            raise IsolationError("unknown trial settings")
        if not keys:
            raise IsolationError("nonempty unknown settings")
        return decode(settings.value(SettingsWorker.KEY))

    def database_identity(self):
        database = self.inside(self.app / "conversations" / "conversations.sqlite3")
        connection = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
        try:
            meta = connection.execute("SELECT store_id, schema_version FROM store_meta").fetchall()
            if len(meta) != 1 or meta[0][1] != 2:
                raise IsolationError("trial requires fresh schema 2")
            conversations = {r[0] for r in connection.execute("SELECT conversation_id FROM conversations")}
            return meta[0][0], conversations
        finally:
            connection.close()


class BoundedTrialService(OpenAIChatService):
    """Product capacity reservation stays fixed; explicit trial wire cap may be lower.

    Only immutable persistent v2 snapshots can invoke the offline transport.
    No real client constructor or credential-dependent fallback exists here.
    """
    def __init__(self, paths):
        from app.smoke.fakes import FakeClient
        self.paths = paths
        self.budget = RequestBudget(paths)
        self.store = None
        self._budget_lock = Lock()
        self._known_consumed = len(self.budget.inspect_trial())
        self._budget_blocked = False
        self._snapshot = ContextVar("bounded_trial_snapshot", default=None)
        super().__init__(client=FakeClient(), model_name=CAPACITY.model, store=False,
                         max_output_tokens=CAPACITY.output_reservation, reasoning_effort="minimal",
                         before_send=self._reserve)

    def _acquire_client(self):
        from app.smoke.fakes import FakeClient
        if type(self._client) is not FakeClient:
            raise OpenAIChatServiceError("Trial transportは固定Fakeのみです。")
        return self._client, False

    def _create_client(self):
        raise OpenAIChatServiceError("Real API Not Authorized")

    def admit_content(self, instructions, user):
        result = super().admit_content(instructions, user)
        # Nonblocking UI preflight uses known monotonic facts only. The worker
        # must still perform the serialized durable check for every request.
        with self._budget_lock:
            if self._budget_blocked or self._known_consumed >= 3:
                raise OpenAIChatServiceError("Trial送信枠がありません。入力を保持します。")
        return result

    def _reserve(self):
        snapshot = self._snapshot.get()
        if snapshot is None or snapshot.policy_version != "recent-pairs-v2":
            raise OpenAIChatServiceError("Trialは永続v2 snapshotだけを受け付けます。")
        if self.store is None or not self.store.store_id:
            raise OpenAIChatServiceError("Trial Store identityが未確定です。")
        store = self.store.store_id
        request = sha256((snapshot.conversation_id.value + ":" + snapshot.turn_id.value).encode()).hexdigest()
        try:
            slot = self.budget.reserve_trial(request, snapshot.conversation_id.value, store)
        except Exception:
            try:
                spent = len(self.budget.inspect_trial())
                with self._budget_lock:
                    self._known_consumed = max(self._known_consumed, spent)
            except Exception:
                with self._budget_lock:
                    self._budget_blocked = True
            raise
        with self._budget_lock:
            self._known_consumed = max(self._known_consumed, slot)

    def stream_snapshot_with_metrics(self, snapshot, **kwargs):
        token = self._snapshot.set(snapshot)
        try:
            return super().stream_snapshot_with_metrics(snapshot, **kwargs)
        finally:
            self._snapshot.reset(token)

    def _build_snapshot_create_kwargs(self, snapshot):
        kwargs = super()._build_snapshot_create_kwargs(snapshot)
        # Admission and context calculations still reserve the full product
        # allowance. The narrower wire limit cannot enlarge that contract.
        kwargs["max_output_tokens"] = self.paths.contract["max_output_tokens"]
        return kwargs

    def estimate(self, *, input_usd_per_million, output_usd_per_million):
        """Unapproved rate inputs; conservative local units, not a billing guarantee."""
        from decimal import Decimal
        rates = [Decimal(str(v)) for v in (input_usd_per_million, output_usd_per_million)]
        if any(not v.is_finite() or v < 0 for v in rates):
            raise ValueError("finite nonnegative prices required")
        return dict(model=CAPACITY.model, sends=3, product_output_reservation=CAPACITY.output_reservation,
                    wire_output_ceiling=self.paths.contract["max_output_tokens"],
                    estimated_input_ceiling_units=327680 + CAPACITY.estimation_margin,
                    estimated_maximum_usd=str(3 * ((327680 + CAPACITY.estimation_margin) * rates[0]
                        + self.paths.contract["max_output_tokens"] * rates[1]) / 1000000),
                    availability="UNVERIFIED", price_approval="REQUIRED", real_api_authorized=False)


def compose_trial(app, paths):
    from scripts.isolated_smoke import compose_smoke
    paths.reopen()
    service = BoundedTrialService(paths)
    graph = compose_smoke(app, paths, model=CAPACITY.model, max_output_tokens=CAPACITY.output_reservation,
                          trial_service=service)
    service.store = graph[0].conversation_binding.store
    return graph
