"""Synthetic crash probe. No provider, GUI, real data or legacy owner is started."""
from pathlib import Path
import json
import os
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.s1.model import InitialWrite, TerminalWrite, digest, identifier, now_us
from app.s1.storage import Sandbox, Store


def crash_with_hot_journal(root):
    target = Sandbox.prepare(root, create=True)
    store = Store(target)
    snapshot = store.open()
    conversation = next(c for c in snapshot.conversations if c.id == snapshot.selected)
    def command(seq, text):
        return InitialWrite(target.store_id, conversation.id, conversation.character_id,
                            identifier(), seq, text, now_us(), digest('synthetic-persona'),
                            digest(('synthetic-context', seq)))
    completed = command(1, 'synthetic-completed-user')
    assert store.write(completed).outcome == 'committed'
    terminal = TerminalWrite(completed, identifier(), 'SUCCEEDED', 'synthetic-completed-answer',
                             None, max(now_us(), completed.accepted_at))
    assert store.write(terminal).outcome == 'committed'
    pending = command(2, 'synthetic-pending-user')
    assert store.write(pending).outcome == 'committed'
    # Existing pages must spill to the database before abrupt death so this is
    # a genuine hot rollback journal, rather than just a PENDING-row fixture.
    db = store.connection
    db.execute('BEGIN IMMEDIATE')
    for _ in range(800):
        db.execute("INSERT INTO conversations VALUES (?, ?, ?, 'LIVE', 1, 1, 1, 1, 1, NULL, NULL, NULL)",
                   (identifier(), 'synthetic-extra', 'synthetic-before-crash-' + 'x' * 40))
    db.commit()
    db.execute('PRAGMA cache_size=3')
    db.execute('BEGIN IMMEDIATE')
    db.execute('UPDATE conversations SET title=?', ('synthetic-uncommitted-' + 'y' * 40,))
    journal = Path(str(target.database) + '-journal')
    hot = journal.exists() and journal.read_bytes()[:8] == bytes.fromhex('d9d505f920a163d7')
    print(json.dumps({'hot_journal': hot, 'journal_bytes': journal.stat().st_size if journal.exists() else 0}), flush=True)
    if not hot:
        os._exit(31)
    os._exit(29)


if __name__ == '__main__':
    crash_with_hot_journal(Path(sys.argv[1]))
