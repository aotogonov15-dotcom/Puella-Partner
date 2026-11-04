"""Normal conversation navigation; persistence stays on the single DB owner."""
from uuid import uuid4


class ConversationControls:
    def _conversation_init(self):
        self._conversation_job = None
        self._conversation_destination = None
        self._conversation_unconfirmed = False

    @property
    def selected_character_id(self):
        snapshot = self.snapshot
        if snapshot is None:
            return ""
        return getattr(snapshot, "character_id", "") or next(
            (item.character_id for item in snapshot.conversations if item.id == snapshot.selected), "")

    @property
    def selected_conversation(self):
        if self.snapshot is None:
            return None
        return next((item for item in self.snapshot.conversations if item.id == self.snapshot.selected), None)

    @property
    def conversation_busy(self):
        return self._conversation_job is not None or self._conversation_destination is not None

    @property
    def can_manage_conversations(self):
        return bool(self.idle_boundary() and not self.conversation_busy
            and not self._conversation_unconfirmed and self._memory_database_available
            and not self.shutdown_unconfirmed)

    @property
    def can_navigate_conversations(self):
        return bool(self.snapshot is not None and not self.closing
            and not self._conversation_unconfirmed and self._conversation_job is None
            and self.state not in ("unsaved", "pending", "failed", "starting", "data_protection")
            and not self.protection_busy and self._memory_database_available
            and (not self.memory_busy or self.memory_preparing))

    def _conversation_submit(self, operation, *args):
        self._memory_switch()
        self._audio_call("cancel")
        self._conversation_job = (operation, self.storage.submit(operation, *args))
        self._announce("conversation_change", "会話の保存状態を確認しています。")
        return True

    def select_character(self, character_id):
        self._owner()
        if (not self.can_navigate_conversations
                or character_id not in {item[0] for item in self.characters}):
            return False
        if character_id == self.selected_character_id and self._conversation_destination is None:
            return True
        self._conversation_destination = character_id
        self._next_selection = None
        self._memory_switch()
        self._audio_call("cancel")
        if self.active or self.memory_preparing:
            self.stop("conversation_switched")
        self._dispatch_character_selection()
        return True

    def _dispatch_character_selection(self):
        if (self._conversation_destination is not None and self.idle_boundary()
                and self._conversation_job is None and not self._conversation_unconfirmed):
            character_id = self._conversation_destination
            self._conversation_destination = None
            self._conversation_submit("select_character", character_id)

    def create_main(self):
        self._owner()
        if not self.can_manage_conversations or not self.selected_character_id:
            return False
        if any(item.character_id == self.selected_character_id and getattr(item, "role", "") == "MAIN"
               for item in self.snapshot.conversations):
            return False
        return self._conversation_submit("create_main", self.selected_character_id, "", uuid4().hex)

    def create_sub(self, title):
        self._owner()
        if not self.can_manage_conversations or not self.selected_character_id:
            return False
        return self._conversation_submit("create_sub", self.selected_character_id, title, uuid4().hex)

    def adopt_main(self):
        self._owner()
        item = self.selected_conversation
        if (not self.can_manage_conversations or item is None or getattr(item, "role", "") != "LEGACY"
                or any(c.character_id == item.character_id and getattr(c, "role", "") == "MAIN"
                       for c in self.snapshot.conversations)):
            return False
        return self._conversation_submit("adopt_main", item.character_id, item.id, uuid4().hex)

    def open_main(self):
        item = next((c for c in self.snapshot.conversations
            if c.character_id == self.selected_character_id and getattr(c, "role", "") == "MAIN"), None) if self.snapshot else None
        return False if item is None else self.switch(item.id)

    def reconcile_conversations(self):
        self._owner()
        if (not self._conversation_unconfirmed or self._conversation_job is not None
                or self._pending is not None or self.active is not None):
            return False
        return self._conversation_submit("reconcile_conversations")

    def _poll_conversations(self):
        job = self._conversation_job
        if job is not None and job[1].done():
            self._conversation_job = None
            try:
                result = job[1].result()
                if job[0] == "conversation_status" and result is False:
                    self._conversation_unconfirmed = False
                    self.changed.emit()
                    return
                from .conversations import ConversationResult, NormalSnapshot
                if isinstance(result, ConversationResult):
                    outcome, snapshot = result.outcome, result.snapshot
                elif isinstance(result, NormalSnapshot):
                    outcome, snapshot = "committed", result
                else:
                    raise ValueError()
                if outcome in ("committed", "absent", "conflict") and snapshot is not None:
                    self.snapshot = snapshot
                    self._conversation_unconfirmed = False
                    self.notice = (snapshot.warning or ("会話を開きました。" if outcome == "committed" else
                        "会話の変更は完了しませんでした。保存状態を確認してから操作してください。"))
                    if not self.closing:
                        self._announce("idle", self.notice)
                else:
                    raise ValueError()
            except Exception:
                self._conversation_unconfirmed = True
                self.notice = "会話の変更結果は未確認です。新規作成や切替を保留し、保存状態を再確認してください。"
                if not self.closing:
                    self._announce("conversation_pending", self.notice)
            self.changed.emit()
        self._dispatch_character_selection()
