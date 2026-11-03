"""Offline-only usage/cost accounting: missing observations never mean free."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, replace
from datetime import date
from decimal import Decimal
import json
from pathlib import Path

import pytest

from app.normal import metering
from app.normal.metering import PriceReference, TokenUsage, UsageCollector, UsageLedger

GEN_A = "a" * 32
GEN_B = "b" * 32
MODEL = "gpt-4.1-mini"


def usage_api(**updated):
    value = {"input_tokens": 1000, "output_tokens": 200, "total_tokens": 1200,
             "input_tokens_details": {"cached_tokens": 600},
             "output_tokens_details": {"reasoning_tokens": 100}}
    value.update(updated)
    return value


def price(model=MODEL, cached=Decimal("0.10")):
    return PriceReference(model, Decimal("0.40"), Decimal("1.60"), cached, date(2026, 11, 3))


def created(sequence=0, identity="resp_synthetic"):
    return {"type": "response.created", "sequence_number": sequence, "response": {"id": identity}}


def completed(sequence=2, identity="resp_synthetic", usage=None, kind="response.completed"):
    return {"type": kind, "sequence_number": sequence,
            "response": {"id": identity, "usage": usage}}


def test_usage_parses_reported_counts_and_optional_breakdown_without_content():
    result = TokenUsage.from_api(usage_api(ignored_private="synthetic-private-value"))
    assert result == TokenUsage(1000, 200, 1200, 600, 100)
    assert result.to_record() == {"input_tokens": 1000, "output_tokens": 200, "total_tokens": 1200,
                                  "cached_input_tokens": 600, "reasoning_output_tokens": 100}
    assert "private" not in repr(result)
    with pytest.raises(FrozenInstanceError):
        result.input_tokens = 0
    assert TokenUsage.from_api({"input_tokens": 5, "output_tokens": 3, "total_tokens": 8}) == TokenUsage(5, 3, 8)


@pytest.mark.parametrize("field,value", [
    ("input_tokens", True), ("input_tokens", -1), ("input_tokens", 1.0),
    ("output_tokens", "200"), ("output_tokens", float("nan")),
    ("total_tokens", 1201), ("total_tokens", metering.MAX_COUNT + 1),
    ("input_tokens_details", []), ("input_tokens_details", {"cached_tokens": 1001}),
    ("input_tokens_details", {"cached_tokens": False}),
    ("output_tokens_details", {"reasoning_tokens": 201}),
    ("output_tokens_details", {"reasoning_tokens": -1}),
])
def test_invalid_usage_metadata_is_unavailable(field, value):
    assert TokenUsage.from_api(usage_api(**{field: value})) is None


@pytest.mark.parametrize("value", [None, [], "synthetic-private", {}, {"input_tokens": 1}])
def test_missing_usage_is_not_zero(value):
    assert TokenUsage.from_api(value) is None


def test_explicit_reported_zero_is_distinct_from_missing():
    assert TokenUsage.from_api({"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}) == TokenUsage(0, 0, 0)


def test_price_estimate_uses_cached_rate_and_does_not_charge_reasoning_twice():
    p = price()
    usage = TokenUsage.from_api(usage_api())
    assert p.cost(usage) == Decimal("0.000540")
    assert price(cached=None).cost(usage) == Decimal("0.000720")
    assert PriceReference.from_record(p.to_record()) == p
    assert isinstance(p.cost(usage), Decimal)


@pytest.mark.parametrize("bad", [Decimal("-1"), Decimal("NaN"), Decimal("Infinity"),
                                  Decimal("1e-100000"), Decimal("1000001"), 0.4, True])
def test_invalid_price_does_not_create_a_bill_or_zero_cost(bad):
    with pytest.raises(ValueError, match="price_invalid"):
        PriceReference(MODEL, bad, Decimal("1.6"), None, date(2026, 11, 3))


def test_price_rejects_credential_like_model_names():
    with pytest.raises(ValueError):
        price(model="sk-proj-synthetic-private")
    with pytest.raises(ValueError):
        replace(price(), checked_on="2026-11-03")
    with pytest.raises(ValueError):
        replace(price(), cached_input_usd_per_million=Decimal("0.41"))


@pytest.mark.parametrize("kind", ["response.completed", "response.incomplete", "response.failed"])
def test_collector_captures_matching_reported_usage_once(kind):
    collector = UsageCollector()
    collector.observe(created())
    collector.observe({"type": "response.output_text.delta", "sequence_number": 1,
                       "delta": "synthetic-private-text"})
    collector.observe(completed(usage=usage_api(), kind=kind))
    assert collector.snapshot() == TokenUsage.from_api(usage_api())
    assert collector.issue() == "reported"
    collector.observe(completed(3, usage=usage_api(input_tokens=5, total_tokens=205)))
    assert collector.snapshot().input_tokens == 1000
    assert "synthetic-private" not in str(vars(collector))


def test_collector_does_not_adopt_foreign_response_or_reset_identity():
    collector = UsageCollector()
    collector.observe(created())
    collector.observe(created(1, "resp_foreign"))
    collector.observe(completed(1, "resp_foreign", usage_api()))
    assert collector.snapshot() is None
    collector.observe(completed(1, usage=usage_api()))
    assert collector.snapshot().total_tokens == 1200


def test_collector_requires_created_and_increasing_sequence():
    collector = UsageCollector()
    collector.observe(completed(usage=usage_api()))
    assert collector.snapshot() is None
    collector.observe(created())
    collector.observe({"type": "response.output_text.delta", "sequence_number": 5})
    collector.observe(completed(4, usage=usage_api()))
    assert collector.snapshot() is None
    collector.observe(completed(6, usage=usage_api()))
    assert collector.snapshot() is not None


@pytest.mark.parametrize("sequence", [True, -1, 1.5, None])
def test_collector_does_not_treat_bad_sequence_as_usage(sequence):
    collector = UsageCollector()
    collector.observe(created())
    collector.observe(completed(sequence, usage=usage_api()))
    assert collector.snapshot() is None


def test_collector_missing_or_invalid_usage_stays_unknown_without_raising():
    for value, issue in ((None, "usage_unavailable"), (usage_api(total_tokens=4), "usage_invalid")):
        collector = UsageCollector()
        collector.observe(created())
        collector.observe(completed(usage=value))
        assert collector.snapshot() is None and collector.issue() == issue
        collector.observe(completed(3, usage=usage_api()))
        assert collector.snapshot() is None


def test_collector_snapshot_is_atomic_across_generation_and_gui_threads():
    collector = UsageCollector()
    collector.observe(created())
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda i: collector.observe(completed(1 + i, usage=usage_api()))
                                if i % 2 else collector.snapshot(), range(100)))
    assert all(result is None or result == TokenUsage.from_api(usage_api()) for result in results)
    assert collector.snapshot() == TokenUsage.from_api(usage_api())


def test_ledger_persists_only_metadata_and_restarts_without_duplicate_charge(tmp_path):
    ledger = UsageLedger(tmp_path / "usage")
    assert ledger.begin(GEN_A, MODEL, price(), source="provider")
    pending = ledger.records[0]
    assert pending["state"] == "pending" and pending["estimated_usd"] is None
    assert ledger.finish(GEN_A, TokenUsage.from_api(usage_api()), outcome="SUCCEEDED")
    result = ledger.records[0]
    assert result["state"] == "reported" and result["outcome"] == "SUCCEEDED"
    assert Decimal(result["estimated_usd"]) == Decimal("0.000540") and result["billing_confirmed"] is False
    assert set(result) == {"schema", "generation", "model", "source", "started_at_us", "state",
                           "outcome", "usage", "price", "estimated_usd", "billing_confirmed"}
    original = (tmp_path / "usage" / (GEN_A + ".json")).read_bytes()
    assert ledger.finish(GEN_A, TokenUsage.from_api(usage_api()), outcome="SUCCEEDED")
    assert ledger.begin(GEN_A, MODEL, price()) is False
    assert (tmp_path / "usage" / (GEN_A + ".json")).read_bytes() == original
    restarted = UsageLedger(tmp_path / "usage")
    assert restarted.records == ledger.records
    summary = restarted.summary()
    assert Decimal(summary["known_estimated_usd"]) == Decimal("0.000540")
    assert Decimal(summary["provider_known_estimated_usd"]) == Decimal("0.000540")
    assert summary["unknown_cost_count"] == 0 and summary["cost_is_invoice"] is False


def test_unknown_cancelled_usage_is_never_zero_cost(tmp_path):
    ledger = UsageLedger(tmp_path / "usage")
    ledger.begin(GEN_A, MODEL, price())
    ledger.finish(GEN_A, None, outcome="CANCELLED")
    record = ledger.records[0]
    assert record["state"] == "unknown" and record["estimated_usd"] is None and record["usage"] is None
    summary = ledger.summary()
    assert summary["known_estimated_usd"] == "0" and summary["unknown_cost_count"] == 1
    assert summary["reported_usage_count"] == 0


def test_unknown_price_preserves_reported_tokens_without_inventing_cost(tmp_path):
    ledger = UsageLedger(tmp_path / "usage")
    ledger.begin(GEN_A, "unpriced-model", price())
    ledger.finish(GEN_A, TokenUsage.from_api(usage_api()), outcome="SUCCEEDED")
    record = ledger.records[0]
    assert record["price"] is None and record["estimated_usd"] is None
    assert ledger.summary()["reported_usage_count"] == ledger.summary()["unknown_cost_count"] == 1
    assert "price_model_mismatch" in ledger.warnings


def test_restart_of_pending_receipt_is_unknown_and_never_rewrites_or_resumes(tmp_path):
    first = UsageLedger(tmp_path / "usage")
    first.begin(GEN_A, MODEL, price())
    path = tmp_path / "usage" / (GEN_A + ".json")
    original = path.read_bytes()
    restarted = UsageLedger(tmp_path / "usage")
    assert restarted.records[0]["state"] == "unknown"
    assert restarted.records[0]["outcome"] == "INTERRUPTED"
    assert path.read_bytes() == original
    assert restarted.begin(GEN_A, MODEL, price()) is False
    assert restarted.summary()["unknown_cost_count"] == 1 and restarted.summary()["pending_count"] == 0
    assert "usage_interrupted" in restarted.warnings


def test_corrupt_receipt_is_not_overwritten_and_other_requests_can_be_recorded(tmp_path):
    directory = tmp_path / "usage"
    directory.mkdir()
    corrupt = directory / (GEN_A + ".json")
    corrupt.write_text('{"bad":"synthetic-private"}')
    original = corrupt.read_bytes()
    ledger = UsageLedger(directory)
    assert ledger.begin(GEN_A, MODEL, price()) is False
    assert ledger.begin(GEN_B, MODEL, price())
    ledger.finish(GEN_B, None, outcome="FAILED")
    assert corrupt.read_bytes() == original
    assert ledger.summary()["unreadable_receipt_count"] == 1
    assert "synthetic-private" not in repr(ledger.records) + repr(ledger.warnings)


def test_mutated_pending_receipt_is_not_overwritten_by_finish(tmp_path):
    ledger = UsageLedger(tmp_path / "usage")
    ledger.begin(GEN_A, MODEL, price())
    path = tmp_path / "usage" / (GEN_A + ".json")
    path.write_text('{"foreign":"synthetic-private"}')
    foreign = path.read_bytes()
    assert ledger.finish(GEN_A, TokenUsage.from_api(usage_api()), outcome="SUCCEEDED")
    assert path.read_bytes() == foreign
    assert ledger.records[0]["usage"]["total_tokens"] == 1200
    assert ledger.summary()["persistence_warning"]


def test_failed_atomic_publication_keeps_memory_and_never_automatically_retries(tmp_path, monkeypatch):
    ledger = UsageLedger(tmp_path / "usage")
    ledger.begin(GEN_A, MODEL, price())
    path = tmp_path / "usage" / (GEN_A + ".json")
    original = path.read_bytes()
    attempts = []
    def replace_failed(source, target):
        attempts.append((source, target))
        raise OSError("synthetic-private-error")
    monkeypatch.setattr(metering.os, "replace", replace_failed)
    assert ledger.finish(GEN_A, TokenUsage.from_api(usage_api()), outcome="SUCCEEDED")
    assert ledger.records[0]["usage"]["total_tokens"] == 1200 and path.read_bytes() == original
    assert ledger.finish(GEN_A, TokenUsage.from_api(usage_api()), outcome="SUCCEEDED")
    assert len(attempts) == 1 and "usage_receipt_unconfirmed" in ledger.warnings
    assert not list((tmp_path / "usage").glob("*.tmp"))
    assert "synthetic-private" not in repr(ledger.warnings)


def test_finishing_same_generation_with_changed_usage_does_not_replace_prior_record(tmp_path):
    ledger = UsageLedger(tmp_path / "usage")
    ledger.begin(GEN_A, MODEL, price())
    ledger.finish(GEN_A, TokenUsage(3, 2, 5), outcome="SUCCEEDED")
    original = ledger.records[0]
    assert not ledger.finish(GEN_A, TokenUsage(4, 2, 6), outcome="SUCCEEDED")
    assert ledger.records[0] == original
    assert ledger.summary()["reported_usage_count"] == 1


def test_records_are_deep_copies_and_chronological(tmp_path, monkeypatch):
    moments = iter((2000_000, 3000_000))
    monkeypatch.setattr(metering, "time_ns", lambda: next(moments))
    ledger = UsageLedger(tmp_path / "usage")
    ledger.begin(GEN_B, MODEL, price())
    ledger.begin(GEN_A, MODEL, price())
    records = ledger.records
    assert [record["generation"] for record in records] == [GEN_B, GEN_A]
    records[0]["price"]["model"] = "foreign"
    assert ledger.records[0]["price"]["model"] == MODEL


def test_synthetic_cost_is_kept_separate_from_provider_estimates(tmp_path):
    ledger = UsageLedger(tmp_path / "usage")
    ledger.begin(GEN_A, MODEL, price(), source="synthetic")
    ledger.finish(GEN_A, TokenUsage(100, 10, 110), outcome="SUCCEEDED")
    ledger.begin(GEN_B, MODEL, price(), source="provider")
    ledger.finish(GEN_B, TokenUsage(100, 10, 110), outcome="SUCCEEDED")
    summary = ledger.summary()
    assert summary["provider_known_estimated_usd"] == summary["synthetic_known_estimated_usd"]
    assert Decimal(summary["known_estimated_usd"]) == 2 * Decimal(summary["provider_known_estimated_usd"])
    restarted = UsageLedger(tmp_path / "usage")
    assert restarted.records == ledger.records


def test_invalid_identity_does_not_persist_accidental_secret(tmp_path):
    ledger = UsageLedger(tmp_path / "usage")
    assert ledger.begin("synthetic-private-key", MODEL, price()) is False
    assert ledger.begin(GEN_A, "sk-proj-synthetic-private", None) is False
    assert list((tmp_path / "usage").iterdir()) == []
    assert "synthetic-private" not in repr(ledger.records) + repr(ledger.warnings)


@pytest.mark.parametrize("mutation", [
    lambda r: r.update(estimated_usd="0"),
    lambda r: r["usage"].update(total_tokens=1),
    lambda r: r.update(billing_confirmed=True),
    lambda r: r.update(extra="synthetic-private"),
    lambda r: r["price"].update(model="different-model"),
])
def test_tampered_valid_receipt_is_unavailable_instead_of_repriced(tmp_path, mutation):
    ledger = UsageLedger(tmp_path / "usage")
    ledger.begin(GEN_A, MODEL, price())
    ledger.finish(GEN_A, TokenUsage(100, 10, 110), outcome="SUCCEEDED")
    path = tmp_path / "usage" / (GEN_A + ".json")
    record = json.loads(path.read_text())
    mutation(record)
    path.write_text(json.dumps(record))
    original = path.read_bytes()
    restarted = UsageLedger(tmp_path / "usage")
    assert restarted.summary()["unreadable_receipt_count"] == 1 and not restarted.records
    assert path.read_bytes() == original




@pytest.mark.parametrize("generation", [None, [], {}, "synthetic-private"])
def test_invalid_finish_identity_is_body_free_and_does_not_interrupt_reply(tmp_path,generation):
    ledger=UsageLedger(tmp_path/"usage")
    assert ledger.finish(generation,None,outcome="FAILED") is False
    assert not ledger.records
    assert "synthetic-private" not in repr(ledger.warnings)



def test_corrupt_receipt_counts_as_unknown_cost(tmp_path):
    directory=tmp_path/"usage"
    directory.mkdir()
    (directory/("a"*32+".json")).write_text("{broken")
    summary=UsageLedger(directory).summary()
    assert summary["unreadable_receipt_count"]==1
    assert summary["unknown_cost_count"]==1 and summary["ledger_unavailable"] is False


def test_unavailable_ledger_does_not_claim_zero_unknown_history(tmp_path):
    path=tmp_path/"usage"
    path.write_text("not-a-directory")
    summary=UsageLedger(path).summary()
    assert summary["ledger_unavailable"] is True and summary["persistence_warning"] is True
