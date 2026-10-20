"""本文を持たないSmoke専用送信枠。Conversation保存責任とは独立。"""

import sqlite3
import json
import os
import re
from contextlib import closing
from hashlib import sha256

from app.services.openai_chat_service import OpenAIChatServiceError


class RequestBudget:
    LIMIT = 3

    def __init__(self, paths):
        self.paths = paths

    @staticmethod
    def _bytes(value):
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()

    @classmethod
    def _publish(cls, path, value):
        """Exclusive, durable publication. Partial/staging files are never repaired."""
        raw = cls._bytes(value)
        staging = path.with_suffix(".pending")
        with staging.open("xb") as file:
            file.write(raw)
            file.flush()
            os.fsync(file.fileno())
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.MoveFileExW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
            kernel.MoveFileExW.restype = wintypes.BOOL
            if not kernel.MoveFileExW(str(staging), str(path), 8):
                raise OSError("quota publication failed")
        else:
            os.link(staging, path)  # exclusive destination; no overwrite
            staging.unlink()
            descriptor = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        if path.read_bytes() != raw:
            raise ValueError("quota publication not confirmed")

    @classmethod
    def initialize_trial(cls, paths):
        """Existing smoke budgetを拡張。専用rootの明示初期化からだけ呼ぶ。"""
        paths.quota.mkdir()
        contract = cls._bytes(paths.contract).decode()
        with closing(sqlite3.connect(paths.budget)) as connection:
            connection.execute("PRAGMA synchronous=FULL")
            if connection.execute("SELECT sum(consumed) FROM slots").fetchone() != (0,):
                raise ValueError("trial must start with zero reservations")
            connection.execute("CREATE TABLE trial_contract (value TEXT NOT NULL)")
            connection.execute("INSERT INTO trial_contract VALUES (?)", (contract,))
            connection.execute("CREATE TABLE trial_requests (slot INTEGER PRIMARY KEY, request_id TEXT UNIQUE NOT NULL, conversation_id TEXT NOT NULL, store_id TEXT NOT NULL)")
            connection.commit()
        cls._publish(paths.quota / "0000.json", paths.contract)

    def _trial_rows(self, connection):
        expected_objects = [("index", "sqlite_autoindex_trial_requests_1"), ("table", "identity"),
                            ("table", "slots"), ("table", "trial_contract"), ("table", "trial_requests")]
        if (connection.execute("SELECT type,name FROM sqlite_master ORDER BY type,name").fetchall() != expected_objects
                or connection.execute("PRAGMA quick_check").fetchall() != [("ok",)]
                or connection.execute("PRAGMA journal_mode").fetchone() != ("delete",)):
            raise ValueError("unknown or damaged quota schema")
        contract = self._bytes(self.paths.contract)
        if connection.execute("SELECT value FROM trial_contract").fetchall() != [(contract.decode(),)]:
            raise ValueError("trial contract mismatch")
        if connection.execute("SELECT id FROM identity").fetchall() != [(self.paths.identity,)]:
            raise ValueError("trial identity mismatch")
        slots = connection.execute("SELECT id,consumed FROM slots ORDER BY id").fetchall()
        rows = connection.execute("SELECT slot,request_id,conversation_id,store_id FROM trial_requests ORDER BY slot").fetchall()
        if (len(rows) > self.LIMIT or len({row[1] for row in rows}) != len(rows)
                or slots != [(i, int(i <= len(rows))) for i in range(1, 4)]):
            raise ValueError("trial slot mismatch")
        expected_files = {f"{i:04}.json" for i in range(len(rows) + 1)}
        if {p.name for p in self.paths.quota.iterdir()} != expected_files:
            raise ValueError("quota evidence missing or unpublished")
        if (self.paths.quota / "0000.json").read_bytes() != contract:
            raise ValueError("quota contract mismatch")
        previous = sha256(contract).hexdigest()
        for number, row in enumerate(rows, 1):
            slot, request, conversation, store = row
            if (slot != number or (conversation, store) != rows[0][2:]
                    or type(request) is not str or re.fullmatch("[0-9a-f]{64}", request) is None
                    or any(type(v) is not str or re.fullmatch("[0-9a-f]{32}", v) is None for v in (conversation, store))):
                raise ValueError("trial request identity mismatch")
            raw = self._bytes(dict(slot=slot, request_id=request, conversation_id=conversation,
                                   store_id=store, previous=previous, provider_outcome="UNVERIFIED"))
            if (self.paths.quota / f"{slot:04}.json").read_bytes() != raw:
                raise ValueError("quota reservation mismatch")
            previous = sha256(raw).hexdigest()
        return rows, previous

    def inspect_trial(self):
        """同じSQLite排他でDBとjournalを読む。観測で初期化・修復しない。"""
        self.paths.validate_trial()
        with closing(sqlite3.connect(self.paths.budget.as_uri() + "?mode=rw", uri=True, timeout=5)) as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows, _ = self._trial_rows(connection)
            return rows

    def reserve_trial(self, request_id, conversation_id, store_id):
        """Publish spend before COMMIT. Any unknown result consumes or blocks forever.

        同一requestの再入・別PID再実行は拒否。成功receiptを再実行権限にしない。
        """
        try:
            if (type(request_id) is not str or re.fullmatch("[0-9a-f]{64}", request_id) is None
                    or any(type(v) is not str or re.fullmatch("[0-9a-f]{32}", v) is None for v in (conversation_id, store_id))):
                raise ValueError("exact trial request identity required")
            self.paths.validate_trial()
            connection = sqlite3.connect(self.paths.budget.as_uri() + "?mode=rw", uri=True, timeout=5)
            try:
                connection.execute("PRAGMA synchronous=FULL")
                connection.execute("BEGIN IMMEDIATE")
                rows, previous = self._trial_rows(connection)
                if any(row[1] == request_id for row in rows):
                    raise OpenAIChatServiceError("Trial exact requestは既に消費済みです。")
                if len(rows) == self.LIMIT:
                    raise OpenAIChatServiceError("Trial送信上限（通算3件）に達しました。")
                if rows and (conversation_id, store_id) != rows[0][2:]:
                    raise ValueError("trial Conversation changed")
                slot = len(rows) + 1
                self._publish(self.paths.quota / f"{slot:04}.json",
                              dict(slot=slot, request_id=request_id, conversation_id=conversation_id,
                                   store_id=store_id, previous=previous, provider_outcome="UNVERIFIED"))
                connection.execute("INSERT INTO trial_requests VALUES (?,?,?,?)",
                                   (slot, request_id, conversation_id, store_id))
                connection.execute("UPDATE slots SET consumed=1 WHERE id=?", (slot,))
                connection.commit()
                return slot
            finally:
                connection.close()
        except OpenAIChatServiceError:
            raise
        except Exception:
            raise OpenAIChatServiceError("Trial送信枠を安全に確保できません。枠は返却しません。") from None

    @staticmethod
    def initialize(paths):
        # Exclusive creation prevents accidental adoption/reinitialization.
        with paths.budget.open("xb"):
            pass
        connection = sqlite3.connect(paths.budget)
        try:
            connection.execute("PRAGMA synchronous=FULL")
            connection.executescript("""
                CREATE TABLE identity (id TEXT NOT NULL);
                CREATE TABLE slots (id INTEGER PRIMARY KEY CHECK(id BETWEEN 1 AND 3),
                                    consumed INTEGER NOT NULL CHECK(consumed IN (0,1)));
                INSERT INTO slots VALUES (1,0),(2,0),(3,0);
            """)
            connection.execute("INSERT INTO identity VALUES (?)", (paths.identity,))
            connection.commit()
        finally:
            connection.close()

    def reserve(self):
        """API入口前にFULL COMMIT。例外/終了/結果不明でも返却しない。"""
        try:
            self.paths.validate()
            self.paths.inside(self.paths.budget)
            # mode=rw forbids recreation after deletion; schema/identity errors
            # also fail closed. Transactions serialize independent processes.
            connection = sqlite3.connect(self.paths.budget.as_uri() + "?mode=rw", uri=True, timeout=5)
            try:
                connection.execute("PRAGMA synchronous=FULL")
                connection.execute("BEGIN IMMEDIATE")
                if connection.execute("SELECT id FROM identity").fetchall() != [(self.paths.identity,)]:
                    raise ValueError("budget identity mismatch")
                rows = connection.execute("SELECT id,consumed FROM slots ORDER BY id").fetchall()
                if len(rows) != 3 or [row[0] for row in rows] != [1, 2, 3] or any(row[1] not in (0, 1) for row in rows):
                    raise ValueError("invalid budget slots")
                slot = next((row[0] for row in rows if not row[1]), None)
                if slot is None:
                    raise OpenAIChatServiceError("Smoke送信上限（通算3件）に達しました。")
                connection.execute("UPDATE slots SET consumed=1 WHERE id=? AND consumed=0", (slot,))
                connection.commit()
                return slot
            finally:
                connection.close()
        except OpenAIChatServiceError:
            raise
        except Exception:
            # Do not expose raw paths, input or credentials in diagnostics.
            raise OpenAIChatServiceError("Smoke送信枠を安全に確保できません。") from None
