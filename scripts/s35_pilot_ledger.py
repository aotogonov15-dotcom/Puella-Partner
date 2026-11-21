"""Durable, body-free request proofs for the S35 Windows pilot."""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from stat import S_ISREG
from threading import Lock

from app.normal.metering import TokenUsage
from app.services.store_exclusive import canonical_database_path


JST = timezone(timedelta(hours=9), "JST")
MAX_BODY_BYTES = 8192
MAX_INPUT_TOKENS = 10240
MAX_OUTPUT_TOKENS = 512
INPUT_RATE = Decimal("0.75")
CACHED_INPUT_RATE = Decimal("0.075")
OUTPUT_RATE = Decimal("4.50")
OPERATOR_CEILING_USD = Decimal("0.05")
_SCHEMA = "puella-s35-pilot-budget-v1"
_HASH = re.compile(r"[0-9a-f]{64}")
_IDENTIFIER = re.compile(r"[0-9a-f]{32}")
_PREFIX = "budget-"
_SLOTS = (
    (1, "open", 0),
    (1, "reserve", 1), (1, "key", 1), (1, "post", 1), (1, "settle", 1),
    (1, "reserve", 2), (1, "key", 2), (1, "post", 2), (1, "settle", 2),
    (1, "close", 0),
    (2, "open", 0),
    (2, "reserve", 3), (2, "key", 3), (2, "post", 3), (2, "settle", 3),
    (2, "reserve", 4), (2, "key", 4), (2, "post", 4), (2, "settle", 4),
    (2, "close", 0),
)
_POST_LIMIT = 4


class PilotLedgerError(RuntimeError):
    """The pilot must stop sending when a ledger check fails."""


def _require(condition, reason):
    if not condition:
        raise PilotLedgerError(reason)


def _matches(value, pattern):
    return type(value) is str and pattern.fullmatch(value) is not None


def _cost(usage, *, cached):
    discount = usage.cached_input_tokens * (INPUT_RATE - CACHED_INPUT_RATE) if cached else 0
    return (usage.input_tokens * INPUT_RATE + usage.output_tokens * OUTPUT_RATE - discount) / 1_000_000


PLANNED_POST_USD = _cost(TokenUsage(MAX_INPUT_TOKENS, MAX_OUTPUT_TOKENS,
                                  MAX_INPUT_TOKENS + MAX_OUTPUT_TOKENS), cached=False)
PLANNED_TOTAL_USD = PLANNED_POST_USD * _POST_LIMIT


def _encode(record):
    return (json.dumps(record, ensure_ascii=True, sort_keys=True, separators=(",", ":"),
                       allow_nan=False) + "\n").encode("ascii")


def _default_clock():
    return datetime.now(JST)


class PilotLedger:
    """One successful sequence per fixed JST date, with no resume after a started day.

    The exclusive day-start record belongs to the GUI process that created it.
    The launcher seals a day only after physical return and backup verification.
    The journal lives outside the store, and is never copied or restored with it.
    """

    def __init__(self, evidence, days, *, now=_default_clock):
        _require(type(days) is tuple and len(days) == 2 and all(type(d) is date for d in days)
                 and (days[1] - days[0]).days == 1, "pilot_dates_invalid")
        self.evidence = Path(evidence).absolute()
        self.days = days
        self._now = now
        self._lock = Lock()
        self._owned_day = None
        self._last_disk_view = None
        self._stopped = False

    def _check_day(self, day):
        _require(type(day) is int and 1 <= day <= 2, "pilot_day_invalid")
        now = self._now()
        _require(isinstance(now, datetime) and now.tzinfo is not None and now.utcoffset() is not None
                 and now.astimezone(JST).date() == self.days[day - 1], "pilot_date_outside_window")

    def _check_directory(self):
        _require(canonical_database_path(self.evidence) == self.evidence and self.evidence.is_dir(),
                 "pilot_evidence_path")

    @staticmethod
    def _file_bytes(path):
        info = path.lstat()
        _require(S_ISREG(info.st_mode) and not getattr(info, "st_file_attributes", 0) & 0x400
                 and info.st_nlink == 1 and info.st_size <= 4096, "pilot_record_path")
        return path.read_bytes()

    def _read(self):
        try:
            self._check_directory()
            paths = sorted(self.evidence.glob(_PREFIX + "*"))
            _require(len(paths) <= len(_SLOTS), "pilot_record_order")
            raw_records = []
            records = []
            for index, path in enumerate(paths):
                _require(path.name == f"{_PREFIX}{index + 1:02}.json", "pilot_record_order")
                raw = self._file_bytes(path)
                record = json.loads(raw)
                _require(raw == _encode(record), "pilot_record_encoding")
                day, kind, ordinal = _SLOTS[index]
                previous = sha256(raw_records[-1]).hexdigest() if raw_records else None
                common = dict(schema=_SCHEMA, kind=kind, day=day, date=self.days[day - 1].isoformat(),
                              ordinal=ordinal, previous_sha256=previous)
                _require(all(type(record.get(k)) is type(v) and record[k] == v
                             for k, v in common.items()), "pilot_record_binding")
                self._validate_data(kind, {k: v for k, v in record.items() if k not in common}, records)
                records.append(record)
                raw_records.append(raw)
            disk_view = tuple(raw_records)
            if self._last_disk_view is not None:
                _require(disk_view[:len(self._last_disk_view)] == self._last_disk_view,
                         "pilot_record_changed")
            if self._owned_day and self._last_disk_view is not None:
                _require(disk_view == self._last_disk_view, "pilot_record_changed")
            self._last_disk_view = disk_view
            return records
        except PilotLedgerError:
            self._stopped = True
            raise
        except Exception:
            self._stopped = True
            raise PilotLedgerError("pilot_journal_unreadable") from None

    @staticmethod
    def _validate_data(kind, data, prior):
        if kind == "reserve":
            _require(set(data) == {"generation", "turn_id", "body_bytes", "body_sha256"}
                     and _matches(data["generation"], _IDENTIFIER) and _matches(data["turn_id"], _IDENTIFIER)
                     and _matches(data["body_sha256"], _HASH)
                     and type(data["body_bytes"]) is int and 0 < data["body_bytes"] <= MAX_BODY_BYTES,
                     "pilot_reservation_invalid")
            _require(not any(data["generation"] == item["generation"] or data["turn_id"] == item["turn_id"]
                             for item in prior if item["kind"] == "reserve"), "pilot_attempt_identity")
        elif kind == "post":
            attempt = prior[-2]
            _require(set(data) == {"body_bytes", "body_sha256"}
                     and type(data["body_bytes"]) is int
                     and data["body_bytes"] == attempt["body_bytes"]
                     and data["body_sha256"] == attempt["body_sha256"], "pilot_request_body_mismatch")
        elif kind == "settle":
            attempt = prior[-3]
            _require(set(data) == {"turn_id", "usage", "receipt_sha256", "reply_sha256"}
                     and data["turn_id"] == attempt["turn_id"]
                     and _matches(data["receipt_sha256"], _HASH) and _matches(data["reply_sha256"], _HASH),
                     "pilot_settlement_invalid")
            _require(type(data["usage"]) is dict
                     and set(data["usage"]) == set(TokenUsage.__dataclass_fields__), "pilot_usage_unknown")
            usage = TokenUsage(**data["usage"])
            _require(0 < usage.input_tokens <= MAX_INPUT_TOKENS
                     and 0 < usage.output_tokens <= MAX_OUTPUT_TOKENS, "pilot_token_limit")
        elif kind == "close":
            _require(set(data) == {"backup_sha256"} and _matches(data["backup_sha256"], _HASH),
                     "pilot_backup_unconfirmed")
        else:
            _require(not data, "pilot_record_fields")

    @staticmethod
    def _totals(records):
        usage = [TokenUsage(**item["usage"]) for item in records if item["kind"] == "settle"]
        uncached = sum((_cost(item, cached=False) for item in usage), Decimal(0))
        cached = sum((_cost(item, cached=True) for item in usage), Decimal(0))
        reserved = PLANNED_POST_USD * (_POST_LIMIT - len(usage))
        return uncached, cached, reserved

    def _append(self, kind, *, day=None, ordinal=None, data=None):
        with self._lock:
            try:
                _require(not self._stopped, "pilot_stopped")
                records = self._read()
                index = len(records)
                _require(index < len(_SLOTS), "pilot_run_complete")
                expected_day, expected_kind, expected_ordinal = _SLOTS[index]
                _require(kind == expected_kind, "pilot_event_order")
                if kind in ("open", "reserve", "close"):
                    _require(type(day) is int and day == expected_day, "pilot_event_order")
                else:
                    _require(type(ordinal) is int and ordinal == expected_ordinal, "pilot_event_order")
                _require(kind == "open" or self._owned_day == expected_day, "pilot_day_not_owned")
                self._check_day(expected_day)
                data = {} if data is None else data
                self._validate_data(kind, data, records)
                previous = sha256(self._last_disk_view[-1]).hexdigest() if records else None
                event = dict(schema=_SCHEMA, kind=kind, day=expected_day,
                             date=self.days[expected_day - 1].isoformat(), ordinal=expected_ordinal,
                             previous_sha256=previous, **data)
                uncached, _, reserved = self._totals([*records, event])
                _require(uncached + reserved <= OPERATOR_CEILING_USD, "pilot_budget_exceeded")
                raw = _encode(event)
                path = self.evidence / f"{_PREFIX}{index + 1:02}.json"
                with path.open("xb") as output:
                    output.write(raw)
                    output.flush()
                    os.fsync(output.fileno())
                _require(self._file_bytes(path) == raw, "pilot_record_unconfirmed")
                self._last_disk_view += (raw,)
                self._check_day(expected_day)
                if kind == "open":
                    self._owned_day = expected_day
                if kind == "close":
                    self._owned_day = None
                return expected_ordinal
            except PilotLedgerError:
                self._stopped = True
                raise
            except Exception:
                self._stopped = True
                raise PilotLedgerError("pilot_journal_unconfirmed") from None

    def open_day(self, day):
        self._append("open", day=day)

    def assert_day(self, day):
        """Recheck the owning session date just before credential or network I/O."""
        with self._lock:
            try:
                _require(not self._stopped and type(day) is int and self._owned_day == day,
                         "pilot_day_not_owned")
                self._check_day(day)
            except PilotLedgerError:
                self._stopped = True
                raise
            except Exception:
                self._stopped = True
                raise PilotLedgerError("pilot_clock_unconfirmed") from None

    def reserve(self, day, generation, *, body_bytes, body_sha256, turn_id):
        return self._append("reserve", day=day, data=dict(generation=generation, turn_id=turn_id,
                            body_bytes=body_bytes, body_sha256=body_sha256))

    def key(self, ordinal):
        self._append("key", ordinal=ordinal)

    def post(self, ordinal, *, body_bytes, body_sha256):
        self._append("post", ordinal=ordinal, data=dict(body_bytes=body_bytes, body_sha256=body_sha256))

    def settle(self, ordinal, *, usage, turn_id, receipt_sha256, reply_sha256):
        record = usage.to_record() if type(usage) is TokenUsage else None
        self._append("settle", ordinal=ordinal, data=dict(turn_id=turn_id, usage=record,
                            receipt_sha256=receipt_sha256, reply_sha256=reply_sha256))

    def close_day(self, day, *, backup_sha256):
        self._append("close", day=day, data=dict(backup_sha256=backup_sha256))

    def backup_digest(self, day):
        with self._lock:
            return next((r["backup_sha256"] for r in self._read()
                         if r["day"] == day and r["kind"] == "close"), None)

    def settled(self):
        with self._lock:
            records = self._read()
            result = []
            for index, row in enumerate(records):
                if row["kind"] != "settle":
                    continue
                attempt = records[index - 3]
                usage = TokenUsage(**row["usage"])
                result.append(dict(day=row["day"], ordinal=row["ordinal"], generation=attempt["generation"],
                    turn_id=row["turn_id"], body_bytes=attempt["body_bytes"], body_sha256=attempt["body_sha256"],
                    usage=row["usage"], receipt_sha256=row["receipt_sha256"], reply_sha256=row["reply_sha256"],
                    uncached_usd=str(_cost(usage, cached=False)), cached_aware_usd=str(_cost(usage, cached=True))))
            return result

    def status(self):
        with self._lock:
            records = self._read()
            uncached, cached, reserved = self._totals(records)
            attempted = tuple(sum(r["kind"] == "reserve" and r["day"] == day for r in records)
                              for day in (1, 2))
            kinds = [r["kind"] for r in records]
            settled = kinds.count("settle")
            return dict(attempted=sum(attempted), per_day_attempted=attempted,
                        key_reads=kinds.count("key"), posts=kinds.count("post"), settled=settled,
                        pending=sum(attempted) > settled, stopped=self._stopped,
                        uncached_usd=uncached, cached_aware_usd=cached, reserved_usd=reserved,
                        remaining_usd=OPERATOR_CEILING_USD - uncached)
