"""固定保存先のoffline専用認可。本文・資格情報・実API権限は持たない。

消費は既存RequestBudgetのexclusive publicationとSQLite排他を再利用する。
rootとの二相のpublicationはtransactionではない。不一致は永久に停止し、補完しない。
"""

from contextlib import closing, contextmanager, nullcontext
import json
from pathlib import Path
import re
import sqlite3
from types import SimpleNamespace

from app.smoke.budget import RequestBudget
from app.smoke.paths import IsolationError, check_path, normalized_absolute, _canonical_directory


# CLI、INI、環境変数、root内データから変更できない。将来のreal認可とも共有しない。
AUTHORITY_ROOT = Path("C:/onseiAi/PuellaPartner-Trial-Authority")
KIND = "puella-offline-fake-authority-v1"
NEW_STORE = dict(schema_version=2, character_id="smoke-test", conversations=1, turns=0)


def identity(path):
    check_path(path)
    info = path.stat()
    if not info.st_dev or not info.st_ino:
        raise IsolationError("filesystem identity unavailable")
    return [info.st_dev, info.st_ino]


class OfflineAuthority:
    kind = KIND
    _base_kind = KIND  # The existing shared registry domain, also for PreparedRealAuthority.

    @classmethod
    def _root(cls):
        return AUTHORITY_ROOT

    @classmethod
    def _base_extra(cls):
        return {}

    @classmethod
    @contextmanager
    def _new_base(cls, base):
        base.mkdir()
        yield

    def _create_directory(self):
        self.directory.mkdir()

    def __init__(self, paths):
        self.paths = paths
        self.directory = AUTHORITY_ROOT / paths.identity
        self.preparing = self.directory / "preparing.json"
        self.registered = self.directory / "registered.json"
        self.external = SimpleNamespace(identity=paths.identity, contract=paths.contract,
            budget=self.directory / "request-budget.sqlite3", quota=self.directory / "quota")

    @classmethod
    def provision_new(cls):
        """Taskで一度だけ明示実行。Launcherは呼ばず、既存物を一切採用しない。"""
        base = normalized_absolute(cls._root())
        if _canonical_directory(base) != base or base.exists() or not base.parent.is_dir():
            raise IsolationError("new canonical offline authority directory required")
        parent = identity(base.parent)
        with cls._new_base(base):
            if identity(base.parent) != parent:
                raise IsolationError("authority parent changed")
            database = base / "registry.sqlite3"
            with database.open("xb"):
                pass
            with closing(sqlite3.connect(database)) as connection:
                connection.execute("PRAGMA synchronous=FULL")
                connection.execute("CREATE TABLE trials (trial_id TEXT PRIMARY KEY, root TEXT UNIQUE NOT NULL, preparation TEXT NOT NULL)")
                connection.commit()
            RequestBudget._publish(base / "authority.json", dict(kind=cls._base_kind, real_api_authorized=False,
                path=str(base), parent_identity=parent, identity=identity(base), registry_identity=identity(database),**cls._base_extra()))
            cls._base()

    @classmethod
    def _base(cls):
        base = normalized_absolute(cls._root())
        if _canonical_directory(base) != base:
            raise IsolationError("authority canonical path changed")
        check_path(base / "authority.json")
        expected = dict(kind=cls._base_kind, real_api_authorized=False, path=str(base),
            parent_identity=identity(base.parent), identity=identity(base),
            registry_identity=identity(base / "registry.sqlite3"),**cls._base_extra())
        if (base / "authority.json").read_bytes() != RequestBudget._bytes(expected):
            raise IsolationError("offline authority identity unavailable")

    @classmethod
    @contextmanager
    def registry(cls):
        cls._base()
        with closing(sqlite3.connect((cls._root() / "registry.sqlite3").as_uri() + "?mode=rw", uri=True, timeout=5)) as connection:
            try:
                connection.execute("PRAGMA synchronous=FULL")
                connection.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError:
                # Contention/lock timeout is a definitive closed pre-entry,
                # not an unclassified process failure or a reason to retry.
                from app.services.openai_chat_service import OpenAIChatServiceError
                raise OpenAIChatServiceError("Trial台帳の排他検証に失敗しました。自動再試行しません。") from None
            objects = connection.execute("SELECT type,name FROM sqlite_master ORDER BY type,name").fetchall()
            if (objects != [("index", "sqlite_autoindex_trials_1"), ("index", "sqlite_autoindex_trials_2"), ("table", "trials")]
                    or connection.execute("PRAGMA quick_check").fetchall() != [("ok",)]
                    or connection.execute("PRAGMA journal_mode").fetchone() != ("delete",)):
                raise IsolationError("offline registry damaged")
            rows = connection.execute("SELECT trial_id,root,preparation FROM trials").fetchall()
            allowed = {"authority.json", "registry.sqlite3", "registry.sqlite3-journal"}
            for trial, root, preparation in rows:
                if type(trial) is not str or re.fullmatch("[0-9a-f]{32}", trial) is None:
                    raise IsolationError("unknown registry identity")
                allowed.add(trial)
            for entry in cls._root().iterdir():
                check_path(entry)
                if entry.name not in allowed:
                    raise IsolationError("unregistered authority artifact")
            yield connection

    def begin(self):
        p = self.paths
        if (p.root.exists() or p.root == AUTHORITY_ROOT or p.root.is_relative_to(AUTHORITY_ROOT)
                or AUTHORITY_ROOT.is_relative_to(p.root)):
            raise IsolationError("new separate trial root required")
        preparation = dict(kind=self.kind, state="PREPARING", contract=p.contract,
                           parent_identity=identity(p.root.parent), new_store=NEW_STORE)
        with self.registry() as connection:
            if connection.execute("SELECT 1 FROM trials WHERE trial_id=? OR root=?", (p.identity, str(p.root))).fetchone():
                raise IsolationError("offline trial already issued; never reinitialize")
            self._create_directory()
            RequestBudget._publish(self.preparing, preparation)
            connection.execute("INSERT INTO trials VALUES (?,?,?)",
                               (p.identity, str(p.root), RequestBudget._bytes(preparation).decode()))
            connection.commit()
        RequestBudget.initialize(self.external)
        RequestBudget.initialize_trial(self.external)

    def preparation(self, registry=None):
        with self.registry() if registry is None else nullcontext(registry) as connection:
            row = connection.execute("SELECT preparation FROM trials WHERE trial_id=? AND root=?",
                                     (self.paths.identity, str(self.paths.root))).fetchone()
            if row is None:
                raise IsolationError("trial was never issued")
            result = json.loads(row[0])
            if RequestBudget._bytes(result).decode() != row[0]:
                raise IsolationError("registry preparation is not canonical")
            result.pop("execution_authorization", None)
            check_path(self.preparing)
            if self.preparing.read_bytes() != RequestBudget._bytes(result):
                raise IsolationError("registry preparation mismatch")
        if (result != dict(kind=self.kind, state="PREPARING", contract=self.paths.contract,
                          parent_identity=identity(self.paths.root.parent), new_store=NEW_STORE)):
            raise IsolationError("trial preparation changed")
        return result

    def execution_anchor(self, registry=None):
        """Issuance evidence in the existing trial row, never another pin file."""
        with self.registry() if registry is None else nullcontext(registry) as connection:
            self.preparation(connection)
            row = connection.execute("SELECT preparation FROM trials WHERE trial_id=? AND root=?",
                                     (self.paths.identity, str(self.paths.root))).fetchone()
            return json.loads(row[0]).get("execution_authorization")

    def bind_execution(self, record, registry):
        """One-time extension of the same registry row under the existing lock.

        Publish the grant first. A partial/unknown row COMMIT is not repaired:
        subsequent load requires both copies and issuance can never overwrite.
        Existing preparation/registration files and schema remain unchanged.
        """
        preparation = self.preparation(registry)
        if self.execution_anchor(registry) is not None:
            raise IsolationError("execution issuance already bound")
        raw = RequestBudget._bytes({**preparation, "execution_authorization": record}).decode()
        result = registry.execute("UPDATE trials SET preparation=? WHERE trial_id=? AND root=? AND preparation=?",
            (raw, self.paths.identity, str(self.paths.root), RequestBudget._bytes(preparation).decode()))
        if result.rowcount != 1:
            raise IsolationError("execution registry publication unknown")
        if RequestBudget._bytes(self.execution_anchor(registry)) != RequestBudget._bytes(record):
            raise IsolationError("execution registry readback unknown")

    def registration(self, registry=None):
        self.preparation(registry)
        expected = {"preparing.json", "prepared-root.json", "registered.json", "request-budget.sqlite3", "quota",
                    "request-budget.sqlite3-journal", "execution-authorization.json", "execution-authorization.pending"}
        if any(p.name not in expected for p in self.directory.iterdir()):
            raise IsolationError("unknown authority artifact")
        for path in self.directory.rglob("*"):
            check_path(path)
        raw = self.registered.read_bytes()
        result = json.loads(raw)
        prepared = dict(root_identity=result["binding"]["filesystem"][str(self.paths.root)])
        if (raw != RequestBudget._bytes(result) or result["kind"] != self.kind or result["state"] != "REGISTERED"
                or result["contract"] != self.paths.contract or result["real_api_authorized"] is not False
                or result["authority_identity"] != identity(self.directory)
                or result["external_budget_identity"] != identity(self.external.budget)
                or (self.directory / "prepared-root.json").read_bytes() != RequestBudget._bytes(prepared)
                or (self.paths.root / self.paths.REGISTRATION).read_bytes() != raw):
            raise IsolationError("trial registration mismatch")
        self.paths.verify_registration(result)
        # New recognized issuance evidence must not weaken unknown/partial
        # artifact rejection for existing Fake entry and Store startup either.
        if ((self.directory / "execution-authorization.json").exists()
                or (self.directory / "execution-authorization.pending").exists()):
            from app.smoke.live_execution import validate_execution_record
            validate_execution_record(self, result, registry=registry)
        return result

    @contextmanager
    def locked(self, *, commit_registry=False):
        """registry→external→root。外側の排他は両COMMIT/readbackの間も保持する。"""
        with self.registry() as registry:
            registration = self.registration(registry)
            with closing(sqlite3.connect(self.external.budget.as_uri() + "?mode=rw", uri=True, timeout=5)) as external:
                external.execute("PRAGMA synchronous=FULL")
                external.execute("BEGIN IMMEDIATE")
                with closing(sqlite3.connect(self.paths.budget.as_uri() + "?mode=rw", uri=True, timeout=5)) as root:
                    root.execute("PRAGMA synchronous=FULL")
                    root.execute("BEGIN IMMEDIATE")
                    outer_rows, previous = RequestBudget(self.external)._trial_rows(external)
                    inner_rows, inner_previous = RequestBudget(self.paths)._trial_rows(root)
                    if outer_rows != inner_rows or previous != inner_previous:
                        raise IsolationError("root generation is stale or unknown; no repair")
                    yield external, root, registration, outer_rows, previous, registry
            if commit_registry:
                # Issuance only: close root/external transactions first, retaining
                # the outer registry lock until its one-time anchor COMMIT.
                anchor = self.execution_anchor(registry)
                registry.commit()
                if anchor is None or self.execution_anchor(registry) != anchor:
                    raise IsolationError("execution registry COMMIT/readback unknown")

    def inspect(self):
        with self.locked() as (_, __, ___, rows, ____, _____):
            return rows

    def reserve(self, request, conversation, store, publish):
        with self.locked() as (external, root, registration, rows, previous, registry):
            if (conversation, store) != (registration["conversation_id"], registration["store_id"]):
                raise IsolationError("unregistered request destination")
            if any(row[1] == request for row in rows) or len(rows) >= RequestBudget.trial_limit(self.paths):
                raise IsolationError("exact request consumed or trial exhausted")
            slot = len(rows) + 1
            record = dict(slot=slot, request_id=request, conversation_id=conversation, store_id=store,
                          previous=previous, provider_outcome="UNVERIFIED")
            # 先に外部へ耐久消費証拠。ここから先のUNKNOWNは消費または永久停止。
            publish(self.external.quota / f"{slot:04}.json", record)
            external.execute("INSERT INTO trial_requests VALUES (?,?,?,?)", (slot, request, conversation, store))
            external.execute("UPDATE slots SET consumed=1 WHERE id=?", (slot,))
            publish(self.paths.quota / f"{slot:04}.json", record)
            root.execute("INSERT INTO trial_requests VALUES (?,?,?,?)", (slot, request, conversation, store))
            root.execute("UPDATE slots SET consumed=1 WHERE id=?", (slot,))
            root.commit()
            # 外部BEGIN IMMEDIATEはrootのpublication/COMMITまで保持する。
            external.commit()
            # COMMIT後も同じ実行だけが進める。readback失敗は再送権限にしない。
            outer, outer_digest = RequestBudget(self.external)._trial_rows(external)
            inner, inner_digest = RequestBudget(self.paths)._trial_rows(root)
            if outer != inner or outer_digest != inner_digest or outer[-1] != (slot, request, conversation, store):
                raise IsolationError("two-record spend not confirmed")
            self.registration(registry)
            return slot
