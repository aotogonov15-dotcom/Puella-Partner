"""A new explicitly selected normal-chat namespace; same S1 DB owner and schema."""
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import re

from app.services.store_exclusive import canonical_database_path
from app.s1.model import StoreProblem, Turn, identifier, now_us
from app.services import conversation_schema_v2 as schema
from app.s1.storage import Store, StorageWorker, conversation_title
from .memory import MemoryStoreMixin, MEMORY_DDL
from .conversations import (CONVERSATION_DDL, NormalConversation, NormalSnapshot, ConversationResult, extension_ddl, verify_conversations)


@dataclass(frozen=True)
class NormalTarget:
    root: Path
    store_id: str
    new: bool=False

    @property
    def database(self):
        return self.root/"conversations"/"conversations.sqlite3"

    @classmethod
    def prepare(cls, root, *, create=False):
        target=Path(os.path.abspath(root))
        canonical_database_path(target/"conversations"/"conversations.sqlite3")
        marker=target/"normal-chat.json"
        if create:
            target.mkdir(parents=False,exist_ok=False)
            record={"type":"puella-normal-chat","version":1,"store_id":identifier()}
            with marker.open("x",encoding="utf-8") as output:
                json.dump(record,output)
                output.flush()
                os.fsync(output.fileno())
            return cls(target,record["store_id"],True)
        try:
            record=json.loads(marker.read_text(encoding="utf-8"))
            if (set(record)!={"type","version","store_id"} or record["type"]!="puella-normal-chat"
                    or type(record["version"]) is not int or record["version"]!=1
                    or type(record["store_id"])is not str or re.fullmatch("[0-9a-f]{32}",record["store_id"])is None):
                raise ValueError()
            if not (target/"conversations"/"conversations.sqlite3").is_file():
                raise ValueError()
        except (OSError,ValueError,TypeError):
            raise StoreProblem("normal_store_unidentified") from None
        return cls(target,record["store_id"])


class NormalStore(MemoryStoreMixin, Store):
    def __init__(self, *args, **kwargs):
        self._conversation_pending = None
        self._conversation_initialized = False
        self._legacy_selected = ""
        super().__init__(*args, **kwargs)

    def _verify_schema(self, connection, *, read_only=False):
        extension = extension_ddl(connection, MEMORY_DDL, allow_partial_memory=True)
        schema.verify(connection, self.target.store_id, read_only=read_only, additional_ddl=extension)
        if set(CONVERSATION_DDL) <= extension.keys():
            verify_conversations(connection, self.target.store_id)

    def _ready(self):
        super()._ready()
        if self._conversation_pending is not None:
            raise StoreProblem("conversation_operation_pending")

    def _initialize_conversations(self):
        self._ready()
        names = {r[0] for r in self.connection.execute("SELECT name FROM sqlite_schema")}
        if not names & CONVERSATION_DDL.keys():
            try:
                self.connection.execute("BEGIN IMMEDIATE")
                for statement in CONVERSATION_DDL.values():
                    self.connection.execute(statement)
                self.connection.execute("INSERT INTO normal_conversation_meta VALUES (1, 'puella-normal-conversations', ?, 1)",
                                        (self.target.store_id,))
                self.connection.execute("INSERT INTO normal_conversation_roles SELECT conversation_id,character_id,'LEGACY',NULL FROM conversations")
                self.hook("conversation_schema_before_commit", None, self.connection)
                self.connection.commit()
                self.hook("conversation_schema_after_commit", None, self.connection)
            except Exception:
                if not self._conversation_fence():
                    raise StoreProblem("conversation_schema_unconfirmed") from None
        verify_conversations(self.connection, self.target.store_id)
        self._conversation_initialized = True

    def _conversation_fence(self):
        try:
            self.owner.check()
            if self.connection is not None:
                self.hook("conversation_before_fence", self._conversation_pending, self.connection)
                self.connection.rollback()
                self.connection.close()
                self.connection = None
            self.connection = self._connect()
            return True
        except Exception:
            return False

    def _conversation_scope(self, character_id, conversation_id):
        self._ready()
        verify_conversations(self.connection, self.target.store_id)
        row = self.connection.execute(
            "SELECT r.role,r.main_id FROM normal_conversation_roles r JOIN conversations c USING(conversation_id) "
            "WHERE r.conversation_id=? AND r.character_id=? AND c.state='LIVE'",
            (conversation_id, character_id)).fetchone()
        if row is None:
            raise StoreProblem("conversation_scope_invalid")
        return row

    def _set_navigation(self, character_id, selected):
        self.connection.execute("UPDATE normal_conversation_navigation SET selected=0 WHERE selected=1")
        self.connection.execute(
            "INSERT INTO normal_conversation_navigation VALUES (?, ?, 1) "
            "ON CONFLICT(character_id) DO UPDATE SET conversation_id=excluded.conversation_id,selected=1",
            (character_id, selected or None))

    def _navigation_matches(self, character_id, selected):
        return self.connection.execute(
            "SELECT character_id,conversation_id FROM normal_conversation_navigation WHERE selected=1").fetchall() == [
                (character_id, selected or None)]

    def _inspect_conversation_intent(self, intent):
        if intent["kind"] == "create":
            row = self.connection.execute(
                "SELECT conversation_id,character_id,title,created_at_us,updated_at_us FROM conversations WHERE conversation_id=?",
                (intent["id"],)).fetchone()
            role = self.connection.execute(
                "SELECT conversation_id,character_id,role,main_id FROM normal_conversation_roles WHERE conversation_id=?",
                (intent["id"],)).fetchone()
            if row is None and role is None:
                return "absent"
            expected = (intent["id"], intent["character"], intent["title"], intent["time"], intent["time"])
            if row != expected or role != (intent["id"], intent["character"], intent["role"], intent["main"]):
                return "conflict"
        elif intent["kind"] == "adopt":
            role = self.connection.execute(
                "SELECT role,main_id FROM normal_conversation_roles WHERE conversation_id=? AND character_id=?",
                (intent["id"], intent["character"])).fetchone()
            if role == ("LEGACY", None):
                return "absent"
            if role != ("MAIN", intent["id"]):
                return "conflict"
        if self._navigation_matches(intent["character"], intent["id"]):
            return "committed"
        return "absent" if intent["kind"] == "navigation" else "conflict"

    def _apply_conversation(self, intent, action):
        self._conversation_pending = intent
        try:
            self.hook("conversation_before_begin", intent, self.connection)
            self.connection.execute("BEGIN IMMEDIATE")
            action()
            self._set_navigation(intent["character"], intent["id"])
            self.hook("conversation_before_commit", intent, self.connection)
            self.connection.commit()
            self.hook("conversation_after_commit", intent, self.connection)
            outcome = "committed"
        except Exception:
            if not self._conversation_fence():
                return ConversationResult("pending", code="conversation_fence_pending")
            outcome = self._inspect_conversation_intent(intent)
        if outcome in ("committed", "absent"):
            self._conversation_pending = None
            snapshot = self._snapshot_data(intent["character"], intent["id"] if outcome == "committed" else None)
            return ConversationResult(outcome, snapshot,
                "" if outcome == "committed" else "conversation_not_committed")
        return ConversationResult("conflict", code="conversation_result_conflict")

    def conversation_status(self):
        # Owner-thread metadata only; available even after failed startup.
        return self._conversation_pending is not None

    def reconcile_conversations(self):
        intent = self._conversation_pending
        if intent is None:
            return ConversationResult("committed", self.snapshot())
        if not self._conversation_fence():
            return ConversationResult("pending", code="conversation_fence_pending")
        outcome = self._inspect_conversation_intent(intent)
        if outcome not in ("committed", "absent"):
            return ConversationResult("conflict", code="conversation_result_conflict")
        self._conversation_pending = None
        result = self._snapshot_data(intent["character"], intent["id"] if outcome == "committed" else None)
        return ConversationResult(outcome, result,
            "" if outcome == "committed" else "conversation_not_committed")

    def _checked_character(self, character_id):
        if character_id not in {item[0] for item in self.characters}:
            raise StoreProblem("character_unavailable")
        return next(item[1] for item in self.characters if item[0] == character_id)

    def _snapshot_data(self, character_id=None, selected=None):
        self._ready()
        verify_conversations(self.connection, self.target.store_id)
        rows = self.connection.execute(
            "SELECT c.conversation_id,c.character_id,c.title,c.next_turn_seq,r.role,r.main_id "
            "FROM conversations c JOIN normal_conversation_roles r USING(conversation_id) "
            "WHERE c.state='LIVE' ORDER BY c.character_id,CASE r.role WHEN 'MAIN' THEN 0 WHEN 'SUB' THEN 1 ELSE 2 END,c.created_at_us,c.conversation_id").fetchall()
        conversations = tuple(NormalConversation(*row) for row in rows)
        ids = {c.id: c for c in conversations}
        characters = {item[0] for item in self.characters}
        if selected:
            if selected not in ids:
                raise StoreProblem("conversation_missing")
            character_id = ids[selected].character_id
        if character_id is None:
            nav = self.connection.execute(
                "SELECT character_id FROM normal_conversation_navigation WHERE selected=1").fetchone()
            character_id = nav[0] if nav and nav[0] in characters else None
            if (character_id is None and self._legacy_selected in ids
                    and ids[self._legacy_selected].character_id in characters):
                character_id = ids[self._legacy_selected].character_id
            character_id = character_id or next(iter(self.characters), ("",))[0]
        self._checked_character(character_id)
        if selected is None:
            nav = self.connection.execute(
                "SELECT conversation_id FROM normal_conversation_navigation WHERE character_id=?", (character_id,)).fetchone()
            remembered = nav[0] if nav else None
            selected = remembered if remembered in ids and ids[remembered].character_id == character_id else next(
                (c.id for c in conversations if c.character_id == character_id), "")
        if selected and (selected not in ids or ids[selected].character_id != character_id):
            raise StoreProblem("conversation_selection_invalid")
        turns = tuple(Turn(*row) for row in self.connection.execute(
            "SELECT turn_id,turn_seq,status,user_text,assistant_text FROM "
            "(SELECT * FROM turns WHERE conversation_id=? ORDER BY turn_seq DESC LIMIT 100) ORDER BY turn_seq",
            (selected,)))
        recent = self.connection.execute(
            "SELECT user_text,assistant_text FROM turns WHERE conversation_id=? AND status='SUCCEEDED' ORDER BY turn_seq DESC LIMIT 8",
            (selected,)).fetchall()
        warning = ""
        if selected and not self.selection_broken:
            temp = self.target.root / (identifier() + ".selection.tmp")
            try:
                temp.write_text(json.dumps({"conversation_id": selected}), encoding="utf-8")
                temp.replace(self.target.root / "selection.json")
            except OSError:
                warning = "選択設定を保存できません。会話の保存は継続できます。"
            finally:
                try:
                    temp.unlink(missing_ok=True)
                except OSError:
                    warning = "選択設定の補助ファイルを削除できません。会話の保存は継続できます。"
        return NormalSnapshot(conversations, selected or "", turns, warning, tuple(reversed(recent)), character_id)

    def snapshot(self, selected=None, character_id=None):
        if not self._conversation_initialized:
            return super().snapshot(selected)
        result = self._snapshot_data(character_id, selected)
        if not self._navigation_matches(result.character_id, result.selected):
            intent = {"kind": "navigation", "character": result.character_id, "id": result.selected}
            outcome = self._apply_conversation(intent, lambda: None)
            if outcome.outcome != "committed":
                raise StoreProblem("conversation_navigation_unconfirmed")
            return outcome.snapshot
        return result

    def select_character(self, character_id):
        self._checked_character(character_id)
        return self.snapshot(character_id=character_id)

    def _conversation_rejected(self, code, character_id=None):
        if self._conversation_pending is not None:
            return ConversationResult("pending", code=code)
        try:
            snapshot = self._snapshot_data(character_id)
        except Exception:
            return ConversationResult("pending", code=code)
        return ConversationResult("conflict", snapshot, code)

    def _create_conversation(self, character_id, role, title="", opid=None):
        try:
            self._ready()
            name = self._checked_character(character_id)
            verify_conversations(self.connection, self.target.store_id)
            opid = identifier() if opid is None else opid
            if type(opid) is not str or re.fullmatch("[0-9a-f]{32}", opid) is None:
                return self._conversation_rejected("conversation_id_invalid", character_id)
            title = title or (conversation_title(name)[:70] + ("（メイン）" if role == "MAIN" else "（サブ）"))
            if not schema._valid_title(title):
                return self._conversation_rejected("conversation_title_invalid", character_id)
            main = self.connection.execute(
                "SELECT conversation_id FROM normal_conversation_roles WHERE character_id=? AND role='MAIN'",
                (character_id,)).fetchone()
            existing = self.connection.execute(
                "SELECT c.character_id,c.title,r.role,r.main_id FROM conversations c "
                "JOIN normal_conversation_roles r USING(conversation_id) WHERE c.conversation_id=? AND c.state='LIVE'", (opid,)).fetchone()
            main_id = opid if role == "MAIN" else (main[0] if main else None)
            if existing:
                if existing != (character_id, title, role, main_id):
                    return self._conversation_rejected("conversation_id_conflict", character_id)
                return ConversationResult("committed", self.snapshot(opid))
            if (role == "MAIN" and main) or (role == "SUB" and not main):
                return self._conversation_rejected("conversation_main_exists" if main else "conversation_main_required", character_id)
            stamp = now_us()
            intent = {"kind": "create", "id": opid, "character": character_id, "title": title,
                      "time": stamp, "role": role, "main": main_id}
            def action():
                self.connection.execute(
                    "INSERT INTO conversations VALUES (?, ?, ?, 'LIVE', ?, ?, 1, 1, 1, NULL, NULL, NULL)",
                    (opid, character_id, title, stamp, stamp))
                self.connection.execute("INSERT INTO normal_conversation_roles VALUES (?, ?, ?, ?)",
                                        (opid, character_id, role, main_id))
            return self._apply_conversation(intent, action)
        except Exception:
            return self._conversation_rejected("conversation_operation_unavailable")

    def create_main(self, character_id, title="", opid=None):
        return self._create_conversation(character_id, "MAIN", title, opid)

    def create_sub(self, character_id, title="", opid=None):
        return self._create_conversation(character_id, "SUB", title, opid)

    def adopt_main(self, character_id, conversation_id, opid=None):
        try:
            role, main = self._conversation_scope(character_id, conversation_id)
            existing = self.connection.execute(
                "SELECT conversation_id FROM normal_conversation_roles WHERE character_id=? AND role='MAIN'",
                (character_id,)).fetchone()
            if role == "MAIN" and existing == (conversation_id,):
                return ConversationResult("committed", self.snapshot(conversation_id))
            if role != "LEGACY" or existing:
                return self._conversation_rejected("conversation_main_exists", character_id)
            intent = {"kind": "adopt", "id": conversation_id, "character": character_id}
            return self._apply_conversation(intent, lambda: self.connection.execute(
                "UPDATE normal_conversation_roles SET role='MAIN',main_id=conversation_id WHERE conversation_id=?",
                (conversation_id,)))
        except Exception:
            return self._conversation_rejected("conversation_operation_unavailable")

    def create_backup(self, destination):
        from .backup import create_backup
        return create_backup(self, destination)

    def restore_backup(self, source, destination):
        from .backup import BackupResult, _Invalid, _absolute, _require, _store_ready, restore_backup
        try:
            _store_ready(self)
            target, original, restored = _absolute(self.target.root), _absolute(source), _absolute(destination)
            # A restore never reads from or writes inside the live namespace.
            for candidate in (original, restored):
                a, b = str(candidate).casefold().rstrip("\\/"), str(target).casefold().rstrip("\\/")
                _require(a != b and not a.startswith(b + os.sep) and not b.startswith(a + os.sep),
                         "backup_destination_related")
        except _Invalid as error:
            return BackupResult("rejected", error.code)
        except Exception:
            return BackupResult("rejected", "backup_source_unavailable")
        return restore_backup(source, destination)

    def verify_backup(self, source):
        from .backup import BackupResult, _store_ready, verify_backup
        try:
            _store_ready(self)
        except Exception:
            return BackupResult("rejected", "backup_source_unavailable")
        return verify_backup(source)

    def open(self):
        characters = self.characters
        if self.target.new:
            self.characters = ()
        try:
            snapshot = super().open()
        finally:
            self.characters = characters
        self._legacy_selected = snapshot.selected
        self._initialize_memory()
        self._initialize_conversations()
        result = self.snapshot()
        return replace(result, warning=snapshot.warning) if snapshot.warning and not result.warning else result

    def sync_characters(self, characters, selected=None):
        self._ready()
        checked = tuple(characters)
        if any(type(cid) is not str or type(name) is not str for cid, name, _ in checked):
            raise StoreProblem("character_catalog_invalid")
        self.characters = checked
        # Creating/editing a profile never creates a conversation.
        return self.snapshot(selected)


def normal_storage(target, characters, *, hook=None):
    return StorageWorker(target,hook=hook,
        store_factory=lambda selected,probe: NormalStore(selected,probe,characters=characters))
