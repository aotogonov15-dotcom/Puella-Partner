"""Offline coverage for the two-day pilot's durable submission ceiling."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import subprocess
import sys
from threading import Barrier

import pytest

from app.normal.metering import TokenUsage
from scripts import s35_pilot_ledger as pilot


DAYS = (date(2041, 5, 1), date(2041, 5, 2))
DAY_ONE = datetime(2041, 5, 1, 12, tzinfo=pilot.JST)
DAY_TWO = DAY_ONE + timedelta(days=1)
BODY = dict(body_bytes=2000, body_sha256="a" * 64)
USAGE = TokenUsage(301, 101, 402, cached_input_tokens=23)
BACKUP = "b" * 64
RECEIPT = "c" * 64
REPLY = "d" * 64


def ledger(path, time=DAY_ONE):
    return pilot.PilotLedger(path, DAYS, now=lambda: time)


def reserve(journal, ordinal):
    day = 1 if ordinal <= 2 else 2
    assert journal.reserve(day, f"{ordinal:032x}", turn_id=f"{ordinal + 4:032x}", **BODY) == ordinal


def settle(journal, ordinal, usage=USAGE):
    journal.settle(ordinal, usage=usage, turn_id=f"{ordinal + 4:032x}",
                   receipt_sha256=RECEIPT, reply_sha256=REPLY)


def complete(journal, ordinal):
    reserve(journal, ordinal)
    journal.key(ordinal)
    journal.post(ordinal, **BODY)
    settle(journal, ordinal)


def test_two_days_preserve_counts_usage_and_day_one_backup(tmp_path):
    journal = ledger(tmp_path)
    assert journal.status()["reserved_usd"] == pilot.PLANNED_TOTAL_USD == Decimal("0.039936")
    journal.open_day(1)
    complete(journal, 1)
    complete(journal, 2)
    # Reopening the launcher on the same day cannot create two more slots.
    with pytest.raises(pilot.PilotLedgerError, match="event_order"):
        ledger(tmp_path).open_day(1)
    # Only the launcher that opened the day can seal its returned GUI and copy.
    with pytest.raises(pilot.PilotLedgerError, match="day_not_owned"):
        ledger(tmp_path).close_day(1, backup_sha256=BACKUP)
    journal.close_day(1, backup_sha256=BACKUP)
    next_day = ledger(tmp_path, DAY_TWO.astimezone(timezone.utc))
    next_day.open_day(2)
    prior = next_day.status()
    assert prior["per_day_attempted"] == (2, 0)
    assert prior["posts"] == prior["key_reads"] == prior["settled"] == 2
    assert next_day.backup_digest(1) == BACKUP
    complete(next_day, 3)
    complete(next_day, 4)
    next_day.close_day(2, backup_sha256=BACKUP)
    reopened = ledger(tmp_path, DAY_TWO)
    usage = reopened.status()
    assert usage["per_day_attempted"] == (2, 2)
    assert usage["posts"] == usage["key_reads"] == usage["settled"] == 4
    assert usage["reserved_usd"] == 0
    assert usage["uncached_usd"] == Decimal("0.002721")
    assert usage["cached_aware_usd"] == Decimal("0.0026589")
    assert usage["remaining_usd"] == Decimal("0.047279")
    assert [item["generation"] for item in reopened.settled()] == [f"{n:032x}" for n in range(1, 5)]
    with pytest.raises(pilot.PilotLedgerError, match="run_complete"):
        reopened.reserve(2, "e" * 32, turn_id="f" * 32, **BODY)


@pytest.mark.parametrize("phase", ["open", "reserve", "key", "post"])
def test_incomplete_day_never_grants_another_session(tmp_path, phase):
    journal = ledger(tmp_path)
    journal.open_day(1)
    if phase != "open":
        reserve(journal, 1)
    if phase in ("key", "post"):
        journal.key(1)
    if phase == "post":
        journal.post(1, **BODY)
    with pytest.raises(pilot.PilotLedgerError):
        ledger(tmp_path).open_day(1)
    with pytest.raises(pilot.PilotLedgerError):
        ledger(tmp_path, DAY_TWO).open_day(2)
    assert ledger(tmp_path).status()["pending"] == (phase != "open")


def test_exclusive_open_survives_racing_launchers_without_shared_memory(tmp_path):
    ready = Barrier(2)

    def try_open():
        fresh = ledger(tmp_path)
        ready.wait(timeout=3)
        try:
            fresh.open_day(1)
            return fresh
        except pilot.PilotLedgerError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        granted = [item for item in pool.map(lambda _index: try_open(), range(2)) if item is not None]
    assert len(granted) == 1
    with pytest.raises(pilot.PilotLedgerError, match="day_not_owned"):
        ledger(tmp_path).reserve(1, "a" * 32, turn_id="b" * 32, **BODY)
    complete(granted[0], 1)


def test_day_start_does_not_reopen_after_process_physically_exits(tmp_path):
    child = """
from datetime import date, datetime
from pathlib import Path
import sys
from scripts.s35_pilot_ledger import JST, PilotLedger, PilotLedgerError
days = (date(2041, 5, 1), date(2041, 5, 2))
ledger = PilotLedger(Path(sys.argv[1]), days, now=lambda: datetime(2041, 5, 1, 12, tzinfo=JST))
try:
    ledger.open_day(1)
except PilotLedgerError:
    sys.exit(2)
"""
    command = [sys.executable, "-B", "-c", child, str(tmp_path)]
    options = dict(capture_output=True, timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert subprocess.run(command, **options).returncode == 0
    assert subprocess.run(command, **options).returncode == 2


def test_midnight_blocks_post_even_if_credential_read_was_reserved(tmp_path):
    moment = datetime(2041, 5, 1, 23, 59, 59, tzinfo=pilot.JST)
    journal = pilot.PilotLedger(tmp_path, DAYS, now=lambda: moment)
    journal.open_day(1)
    reserve(journal, 1)
    journal.key(1)
    moment += timedelta(seconds=1)
    with pytest.raises(pilot.PilotLedgerError, match="date_outside_window"):
        journal.post(1, **BODY)
    counts = journal.status()
    assert counts["key_reads"] == 1 and counts["posts"] == 0 and counts["pending"]


def test_rechecks_day_after_fsync_and_keeps_uncertain_marker(tmp_path):
    moment = DAY_ONE
    journal = pilot.PilotLedger(tmp_path, DAYS, now=lambda: moment)
    journal.open_day(1)
    reserve(journal, 1)
    journal.key(1)
    checks = iter((DAY_ONE, DAY_TWO))
    journal._now = lambda: next(checks)
    with pytest.raises(pilot.PilotLedgerError, match="date_outside_window"):
        journal.post(1, **BODY)
    counts = ledger(tmp_path).status()
    assert counts["posts"] == 1 and counts["settled"] == 0 and counts["pending"]


def test_actual_io_boundary_rechecks_the_owning_session_date(tmp_path):
    moment = DAY_ONE
    journal = pilot.PilotLedger(tmp_path, DAYS, now=lambda: moment)
    journal.open_day(1)
    reserve(journal, 1)
    journal.key(1)
    journal.assert_day(1)
    moment = DAY_TWO
    with pytest.raises(pilot.PilotLedgerError, match="date_outside_window"):
        journal.assert_day(1)
    with pytest.raises(pilot.PilotLedgerError, match="stopped"):
        journal.post(1, **BODY)
    assert journal.status()["posts"] == 0


def test_wire_mismatch_blocks_post_and_retry(tmp_path):
    journal = ledger(tmp_path)
    journal.open_day(1)
    reserve(journal, 1)
    journal.key(1)
    with pytest.raises(pilot.PilotLedgerError, match="body_mismatch"):
        journal.post(1, body_bytes=2000, body_sha256="e" * 64)
    with pytest.raises(pilot.PilotLedgerError, match="stopped"):
        journal.post(1, **BODY)
    assert ledger(tmp_path).status()["posts"] == 0


@pytest.mark.parametrize("replay", ["key", "post"])
def test_duplicate_boundary_does_not_grant_another_key_read_or_post(tmp_path, replay):
    journal = ledger(tmp_path)
    journal.open_day(1)
    reserve(journal, 1)
    journal.key(1)
    if replay == "post":
        journal.post(1, **BODY)
    with pytest.raises(pilot.PilotLedgerError, match="event_order"):
        if replay == "key":
            journal.key(1)
        else:
            journal.post(1, **BODY)
    assert journal.status()["key_reads"] == 1
    assert journal.status()["posts"] == (replay == "post")


def test_only_the_two_approved_jst_dates_are_valid(tmp_path):
    with pytest.raises(pilot.PilotLedgerError, match="dates_invalid"):
        pilot.PilotLedger(tmp_path, (DAYS[0], DAYS[1] + timedelta(days=1)))
    with pytest.raises(pilot.PilotLedgerError, match="date_outside_window"):
        ledger(tmp_path, DAY_ONE - timedelta(days=1)).open_day(1)
    journal = ledger(tmp_path)
    journal.open_day(1)
    complete(journal, 1)
    complete(journal, 2)
    journal.close_day(1, backup_sha256=BACKUP)
    with pytest.raises(pilot.PilotLedgerError, match="date_outside_window"):
        ledger(tmp_path, DAY_TWO + timedelta(days=1)).open_day(2)


def test_oversized_body_and_insufficient_budget_block_without_key(tmp_path, monkeypatch):
    journal = ledger(tmp_path)
    journal.open_day(1)
    with pytest.raises(pilot.PilotLedgerError, match="reservation_invalid"):
        journal.reserve(1, "a" * 32, turn_id="b" * 32,
                        body_bytes=pilot.MAX_BODY_BYTES + 1, body_sha256="c" * 64)
    assert ledger(tmp_path).status()["key_reads"] == 0
    new_root = tmp_path / "small_budget"
    new_root.mkdir()
    second = ledger(new_root)
    second.open_day(1)
    monkeypatch.setattr(pilot, "OPERATOR_CEILING_USD", pilot.PLANNED_TOTAL_USD - Decimal("0.000001"))
    with pytest.raises(pilot.PilotLedgerError, match="budget_exceeded"):
        reserve(second, 1)
    assert second.status()["attempted"] == 0


@pytest.mark.parametrize("usage", [None, TokenUsage(10241, 1, 10242), TokenUsage(1, 513, 514)])
def test_unknown_or_excess_provider_usage_cannot_settle_or_resume(tmp_path, usage):
    journal = ledger(tmp_path)
    journal.open_day(1)
    reserve(journal, 1)
    journal.key(1)
    journal.post(1, **BODY)
    with pytest.raises(pilot.PilotLedgerError, match="usage_unknown|token_limit"):
        settle(journal, 1, usage)
    with pytest.raises(pilot.PilotLedgerError, match="stopped"):
        settle(journal, 1)
    assert ledger(tmp_path).status()["pending"]


def test_fsync_failure_prevents_key_and_leaves_day_consumed(tmp_path, monkeypatch):
    journal = ledger(tmp_path)
    journal.open_day(1)

    def failed_sync(_fd):
        raise OSError("intent was not confirmed")

    monkeypatch.setattr(pilot.os, "fsync", failed_sync)
    with pytest.raises(pilot.PilotLedgerError, match="journal_unconfirmed"):
        reserve(journal, 1)
    with pytest.raises(pilot.PilotLedgerError, match="stopped"):
        journal.key(1)
    assert ledger(tmp_path).status()["pending"]
    with pytest.raises(pilot.PilotLedgerError):
        ledger(tmp_path).open_day(1)


def test_deleting_or_corrupting_readback_stops_even_without_a_worker(tmp_path):
    journal = ledger(tmp_path)
    journal.open_day(1)
    reserve(journal, 1)
    (tmp_path / "budget-02.json").unlink()
    with pytest.raises(pilot.PilotLedgerError, match="record_changed"):
        journal.key(1)
    (tmp_path / "budget-01.json").write_text("{}", encoding="ascii")
    with pytest.raises(pilot.PilotLedgerError):
        ledger(tmp_path).open_day(1)
