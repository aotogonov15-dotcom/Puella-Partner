"""A new explicitly selected normal-chat namespace; same S1 DB owner and schema."""
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import re

from app.services.store_exclusive import canonical_database_path
from app.s1.model import StoreProblem, identifier, now_us
from app.s1.storage import Store, StorageWorker, conversation_title
from .memory import MemoryStoreMixin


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
        snapshot=super().open()
        self._initialize_memory()
        result=self.sync_characters(self.characters, selected=snapshot.selected or None)
        return replace(result,warning=snapshot.warning) if snapshot.warning and not result.warning else result

    def sync_characters(self, characters, selected=None):
        self._ready()
        checked=tuple(characters)
        if any(type(cid)is not str or type(name)is not str for cid,name,_ in checked):
            raise StoreProblem("character_catalog_invalid")
        operations=[]
        try:
            self.connection.execute("BEGIN IMMEDIATE")
            existing={row[0] for row in self.connection.execute("SELECT character_id FROM conversations WHERE state='LIVE'")}
            for cid,name,_ in checked:
                if cid not in existing:
                    created=now_us()
                    operation=(identifier(),cid,conversation_title(name),created,created)
                    operations.append(operation)
                    self.connection.execute("INSERT INTO conversations VALUES (?, ?, ?, 'LIVE', ?, ?, 1, 1, 1, NULL, NULL, NULL)",operation)
                    existing.add(cid)
            self.hook("catalog_before_commit",None,self.connection)
            self.connection.commit()
            self.hook("catalog_after_commit",None,self.connection)
        except Exception:
            # Fence the old synchronous write before inspecting a possibly committed insert.
            # If rollback/close cannot return, retain the connection/owner for normal cleanup.
            try:
                self.connection.rollback()
                self.connection.close()
                self.connection=None
                self.connection=self._connect()
                present={row[0] for row in self.connection.execute("SELECT character_id FROM conversations WHERE state='LIVE'")}
                if not {item[0] for item in checked}<=present:
                    raise ValueError()
                for operation in operations:
                    actual=self.connection.execute(
                        "SELECT conversation_id,character_id,title,created_at_us,updated_at_us FROM conversations WHERE conversation_id=?",(operation[0],)).fetchone()
                    if actual!=operation:
                        raise ValueError()
            except Exception:
                raise StoreProblem("character_conversation_unconfirmed") from None
        self.characters=checked
        return self.snapshot(selected)


def normal_storage(target, characters, *, hook=None):
    return StorageWorker(target,hook=hook,
        store_factory=lambda selected,probe: NormalStore(selected,probe,characters=characters))
