"""PREPARINGからの一度限りの新規Store作成。既存DBの採用・再開処理は持たない。"""

import os
import sys
from uuid import uuid4


def finish(paths):
    from app.smoke.authority import identity
    from app.smoke.budget import RequestBudget
    from app.smoke.paths import IsolationError
    authority = paths.authority()
    authority.preparation()
    if (authority.registered.exists() or (paths.root / paths.REGISTRATION).exists()
            or paths.app.exists() or paths.settings.stat().st_size != 0
            or any(paths.root.glob(".PuellaPartner.*"))):
        raise IsolationError("initial inventory is not new; never adopt")
    prepared = dict(root_identity=identity(paths.root))
    if (authority.directory / "prepared-root.json").read_bytes() != RequestBudget._bytes(prepared):
        raise IsolationError("prepared root replaced")
    paths.validate_trial()
    from PySide6.QtCore import QCoreApplication
    from app.services.conversation_store import ConversationStore, Admission
    from app.models.conversation import ConversationId
    from app.models.conversation_create import CreateConversationCommand, AttemptDurability
    from app.services.user_settings import SettingsWorker, ConversationRef
    app = QCoreApplication.instance() or QCoreApplication([])
    first = True
    def fresh_guard():
        nonlocal first
        if identity(paths.root) != prepared["root_identity"]:
            raise IsolationError("initial root replaced")
        if first:
            if (paths.app.exists() or (paths.root / ".PuellaPartner.conversations.intent.v1").exists()
                    or paths.settings.stat().st_size != 0):
                raise IsolationError("Store appeared after inventory; never adopt")
            first = False
    store = ConversationStore(app_root=paths.app, startup_guard=fresh_guard)
    settings = None
    try:
        started = store.start().result(10)
        if (not started.ready or started.stages != (Admission.NEW_STORE_ALLOWED, Admission.CURRENT_BOOTSTRAP_CONTINUES)):
            raise IsolationError("new Store did not become READY")
        conversation = ConversationId(uuid4().hex)
        result = store.create_conversation(CreateConversationCommand(store.store_id, conversation, "smoke-test", 1)).future.result(10)
        if result.attempt_durability is not AttemptDurability.COMMITTED:
            raise IsolationError("new Conversation COMMIT unconfirmed")
        settings = SettingsWorker(ini_path=paths.settings, store=store)
        settings.submit("reserve_main", ConversationRef(store.store_id, "smoke-test", conversation)).result(10)
    finally:
        if settings is not None:
            settings.close()
            settings._thread.join(10)
            if not settings.physically_closed:
                raise IsolationError("initial settings owner not returned")
        store.close()
        if not store.observe().physically_closed or not store.dispose_qt_resources():
            raise IsolationError("initial Store owner not returned")
    # QSettings ownerのsync/readbackに加え、新規INIのdurable flushを確認する。
    with paths.settings.open("r+b") as file:
        os.fsync(file.fileno())
    binding = paths.registration_snapshot(empty=True)
    registered = dict(kind=authority.kind, state="REGISTERED", real_api_authorized=False, contract=paths.contract,
        authority_identity=identity(authority.directory), external_budget_identity=identity(authority.external.budget),
        binding=binding, store_id=binding["store_id"], conversation_id=binding["conversation_id"], character_id="smoke-test")
    RequestBudget._publish(authority.registered, registered)
    RequestBudget._publish(paths.root / paths.REGISTRATION, registered)
    paths.reopen()


if __name__ == "__main__":
    try:
        from scripts.bounded_real_llm_trial import offline_guard
        offline_guard()
        from app.smoke.trial import TrialPaths
        # A real preparation domain can only have been created past the source
        # seal. A marker/CLI change cannot create its fixed registry entry.
        from pathlib import Path
        import json
        marker = json.loads((Path(sys.argv[1]) / TrialPaths.TRIAL_MARKER).read_bytes())
        path_type = TrialPaths
        if marker.get("transport") == "sealed-real-responses-v1":
            from app.smoke.live_execution import PreparedRealTrialPaths
            from app.smoke.scoped_activation import require_scoped_conditions
            from app.smoke.live_execution import _require_real_issuance
            _require_real_issuance()
            scope = require_scoped_conditions()
            path_type = PreparedRealTrialPaths
        options = dict(scope=scope) if path_type is not TrialPaths else {}
        paths = path_type(sys.argv[1], trial_id=sys.argv[2], model=marker["model"],
                          max_output_tokens=int(sys.argv[3]), **options)
        environment = paths.environment()
        os.environ.clear()
        os.environ.update(environment)
        import tempfile
        tempfile.tempdir = str(paths.temp)
        finish(paths)
    except Exception:
        sys.exit(2)
