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
from contextlib import closing, nullcontext
from pathlib import Path

from app.models.model_capacity import CAPACITY, CAPACITY_CLOCK
from app.services.openai_chat_service import OpenAIChatServiceError
from app.smoke.budget import RequestBudget
from app.smoke.paths import IsolationError, SmokePaths
from app.smoke.responses_transport import (
    ENDPOINT, PreparedResponsesTransport, ResponsesWirePlan, TrialTransportBinding,
)


LONG_TEXT = "合成試験の設定です。" * 5000  # exactly 50,000 Japanese characters


class TrialPaths(SmokePaths):
    TRIAL_MARKER = ".puella-bounded-trial.json"
    REGISTRATION = ".puella-trial-registration.json"

    def authority(self):
        from app.smoke.authority import OfflineAuthority
        return OfflineAuthority(self)

    def __init__(self, root, *, trial_id, model, max_output_tokens, max_requests=3):
        if type(trial_id) is not str or re.fullmatch("[0-9a-f]{32}", trial_id) is None:
            raise IsolationError("explicit trial id required")
        if model != CAPACITY.model or type(max_output_tokens) is not int or not 16 <= max_output_tokens <= CAPACITY.output_reservation:
            raise IsolationError("exact model and explicit output ceiling within product reservation required")
        CAPACITY_CLOCK.validate(CAPACITY, model=model)
        if type(max_requests) is not int or max_requests not in (1, 3):
            raise IsolationError("one-send or legacy three-send trial required")
        super().__init__(root)
        self.identity = trial_id
        self.quota = self.root / "quota"
        self.contract = dict(format="puella-bounded-trial-v2", trial_id=trial_id, root=str(self.root),
                             authorization_id="offline-fake:" + trial_id,
                             model=model, max_requests=max_requests, max_output_tokens=max_output_tokens,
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
        with self._initialization_directories():
            return self._initialize_fresh()

    def _initialization_directories(self):
        return nullcontext()

    def _initialize_fresh(self):
        from app.smoke.authority import identity
        import subprocess
        import sys
        if self.root.exists():
            raise IsolationError("trial initialization requires a nonexistent root; never reset")
        authority = self.authority()
        authority.begin()
        super().prepare(identity=self.identity)
        (self.characters / "smoke-test.json").write_text(json.dumps(self.character()), encoding="utf-8")
        # Empty explicit INI. Product SettingsWorker owns subsequent writes.
        with self.settings.open("xb") as file:
            file.flush()
            os.fsync(file.fileno())
        RequestBudget.initialize_trial(self)
        RequestBudget._publish(self.root / self.TRIAL_MARKER, self.contract)
        RequestBudget._publish(authority.directory / "prepared-root.json", dict(root_identity=identity(self.root)))
        # 正規Store ownerを隔離環境で起動。親のキー/homeを子へ継承しない。
        environment = self.environment()
        # constructorの保護homeがtrial自身の子にならない合成bootstrap home。
        environment.update(HOME=str(self.root.parent), USERPROFILE=str(self.root.parent),
                           LOCALAPPDATA=str(self.root.parent))
        result = subprocess.run([sys.executable, "-B", "-m", "scripts.bounded_trial_initialize",
            str(self.root), self.identity, str(self.contract["max_output_tokens"])],
            cwd=str(Path(__file__).resolve().parents[2]), env=environment,
            capture_output=True, timeout=30)
        if result.returncode:
            raise IsolationError("trial initialization incomplete; no adoption or repair")
        # 子でREGISTEREDとreadbackを完了済み。親は環境隔離前にQtをimportしない。
        return self

    def reopen(self):
        # Never call base prepare on restart: it can initialize an empty root.
        self.validate_trial()
        RequestBudget(self).inspect_trial()  # budget 0でも登録済みStoreを常時照合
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
        allowed = {self.MARKER, self.TRIAL_MARKER, self.REGISTRATION, "request-budget.sqlite3", "request-budget.sqlite3-journal",
                   "quota", "PuellaPartner", "PuellaPartnerEmergency", "settings.ini", "settings.ini.lock",
                   "settings.ini.product-settings.lock", ".PuellaPartner.conversations.intent.v1",
                   ".PuellaPartner.conversations.guard.v1", "characters", "voices", "assets", "wav",
                   "cache", "tmp", "worker", "diagnostics"}
        if any(p.name not in allowed for p in self.root.iterdir()):
            raise IsolationError("unknown trial root entry")

    @property
    def database(self):
        return self.app / "conversations" / "conversations.sqlite3"

    def filesystem_binding(self):
        from app.smoke.authority import identity
        from app.smoke.paths import _canonical_directory
        paths = (self.root, self.app, self.database.parent, self.database,
                 self.root / ".PuellaPartner.conversations.intent.v1", self.budget)
        if _canonical_directory(self.root) != self.root or _canonical_directory(self.app) != self.app:
            raise IsolationError("trial canonical path changed")
        if ({p.name for p in self.app.iterdir()} != {"conversations"}
                or {p.name for p in self.database.parent.iterdir()} != {self.database.name}):
            raise IsolationError("unknown trial Store artifact")
        return {str(path): identity(path) for path in paths}

    def registration_snapshot(self, *, empty=False):
        """初期化自身が作成したStoreだけを登録。再開でこの値を採用しない。"""
        from app.services import conversation_schema_v2 as schema
        intent = (self.root / ".PuellaPartner.conversations.intent.v1").read_bytes()
        meta = json.loads(intent)
        with closing(sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True)) as connection:
            schema.verify(connection, meta["store_id"], read_only=True)
            conversations = connection.execute("SELECT conversation_id,character_id,state,created_at_us FROM conversations").fetchall()
            if len(conversations) != 1 or conversations[0][1:3] != ("smoke-test", "LIVE"):
                raise IsolationError("unregistered Conversation or Character")
            if empty and connection.execute("SELECT count(*) FROM turns").fetchone() != (0,):
                raise IsolationError("initial Store must have no Turns")
            migrations = connection.execute("SELECT * FROM schema_migrations ORDER BY version").fetchall()
        return dict(filesystem=self.filesystem_binding(), bootstrap=intent.decode(),
                    store_id=meta["store_id"], conversation_id=conversations[0][0], character_id="smoke-test",
                    created_at_us=conversations[0][3], migrations=[list(row) for row in migrations])

    def verify_registration(self, registration):
        # UUIDをコピーした別DBも、SQLを開く前にfilesystem identityで拒否する。
        self.validate_trial()
        if self.filesystem_binding() != registration["binding"]["filesystem"]:
            raise IsolationError("registered root or Store replaced")
        if self.registration_snapshot() != registration["binding"]:
            raise IsolationError("registered Store metadata changed")
        value = self.settings_snapshot()
        if value is None:
            raise IsolationError("registered INI missing")
        exact = (registration["store_id"], "smoke-test", registration["conversation_id"])
        refs = value.mains + ((value.last_conversation,) if value.last_conversation else ())
        if (len(value.mains) != 1 or value.last_character_id not in {None, "smoke-test"}
                or any((r.store_id, r.character_id, r.conversation_id.value) != exact for r in refs)):
            raise IsolationError("unregistered INI reference")

    def store_boundary(self):
        # 既存ownerの排他取得後・READY前。Store threadから他workerを待たない。
        self.authority().registration()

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



class BoundedTrialService(PreparedResponsesTransport):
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
        from app.smoke.authority import OfflineAuthority
        registration = OfflineAuthority(paths).registration()
        # Fake fixture values only. This is not a real authorization or an
        # approved real timeout/cap. Capture once, never narrow/raise at send.
        binding = TrialTransportBinding(paths.identity, str(paths.root), registration["store_id"],
            registration["character_id"], registration["conversation_id"],
            ResponsesWirePlan(max_output_tokens=paths.contract["max_output_tokens"], timeout_seconds=30.0),
            max_requests=paths.contract["max_requests"])
        self._budget_blocked = False
        self._snapshot = ContextVar("bounded_trial_snapshot", default=None)
        super().__init__(binding)
        self._client = FakeClient()
        self._before_send = self._reserve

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
            if self._budget_blocked or self._known_consumed >= self.transport_binding.max_requests:
                raise OpenAIChatServiceError("Trial送信枠がありません。入力を保持します。")
        return result

    def _reserve(self):
        snapshot = self._snapshot.get()
        if snapshot is None or snapshot.policy_version != "recent-pairs-v2":
            raise OpenAIChatServiceError("Trialは永続v2 snapshotだけを受け付けます。")
        if self.store is None or not self.store.store_id:
            raise OpenAIChatServiceError("Trial Store identityが未確定です。")
        store = self.store.store_id
        binding = self.transport_binding
        if (store != binding.store_id or str(self.paths.root) != binding.root
                or self.paths.identity != binding.trial_id
                or self.paths.contract["max_output_tokens"] != binding.wire.max_output_tokens
                or self.paths.contract["max_requests"] != binding.max_requests):
            raise OpenAIChatServiceError("Trial受理済みTransport条件が一致しません。")
        request = sha256((snapshot.conversation_id.value + ":" + snapshot.turn_id.value).encode()).hexdigest()
        try:
            from app.smoke.authority import OfflineAuthority
            registration = OfflineAuthority(self.paths).registration()
            if (snapshot.character_id != registration["character_id"]
                    or snapshot.conversation_id.value != registration["conversation_id"]
                    or store != registration["store_id"]):
                raise OpenAIChatServiceError("Trial request identityが登録と一致しません。")
            slot = self.budget.reserve_trial(request, snapshot.conversation_id.value, store)
        except Exception:
            try:
                spent = len(self.budget.inspect_trial())
                with self._budget_lock:
                    self._known_consumed = max(self._known_consumed, spent)
            except Exception:
                with self._budget_lock:
                    self._budget_blocked = True
            raise OpenAIChatServiceError("Trial認可・消費を確認できません。入力の保存責任は維持します。") from None
        with self._budget_lock:
            self._known_consumed = max(self._known_consumed, slot)

    def stream_snapshot_with_metrics(self, snapshot, **kwargs):
        token = self._snapshot.set(snapshot)
        try:
            return super().stream_snapshot_with_metrics(snapshot, **kwargs)
        finally:
            self._snapshot.reset(token)

    def estimate(self, *, input_usd_per_million, output_usd_per_million):
        """Unapproved rate inputs; conservative local units, not a billing guarantee."""
        from decimal import Decimal
        rates = [Decimal(str(v)) for v in (input_usd_per_million, output_usd_per_million)]
        if any(not v.is_finite() or v < 0 for v in rates):
            raise ValueError("finite nonnegative prices required")
        sends = self.paths.contract["max_requests"]
        return dict(model=CAPACITY.model, sends=sends, product_output_reservation=CAPACITY.output_reservation,
                    wire_output_ceiling=self.paths.contract["max_output_tokens"],
                    estimated_input_ceiling_units=327680 + CAPACITY.estimation_margin,
                    estimated_maximum_usd=str(sends * ((327680 + CAPACITY.estimation_margin) * rates[0]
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
