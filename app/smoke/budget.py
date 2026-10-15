"""本文を持たないSmoke専用送信枠。Conversation保存責任とは独立。"""

import sqlite3

from app.services.openai_chat_service import OpenAIChatServiceError


class RequestBudget:
    LIMIT = 3

    def __init__(self, paths):
        self.paths = paths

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
