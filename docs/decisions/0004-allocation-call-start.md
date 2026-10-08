# Allocation call-start の線形化点

Status: Accepted (2026-10-09)

## Context

allocation reservation と factory の実呼出しは別である。fresh eligibility の確認後に authority locks を解放してから factory を呼ぶため、確認と実呼出しの間で cancel/revoke が先行できた。既存の reservation や guard 外の freshness boolean は将来の実行許可ではなく、factory は authority locks の外で実行する必要がある。

## Decision

allocation call-start の authoritative linearization point は、既存 authority owners の fresh validation と同じ保護境界で、exact allocation action の事前確保 slot に記録する `CALL_START_COMMITTED` とする。exact action、execution、request、original snapshot と準備済み factory callable/arguments に結び付け、別 action/execution へ再利用しない。

- cancel/revoke が commit より先に線形化した場合、factory は呼ばない。
- commit が先なら、exact action が factory invocation responsibility を exactly once で継続する。commit と実呼出し開始、物理帰還、outcome publication は別の事実として保持する。commit 後の helper/guard return loss でも responsibility を消さず、未呼出しの同じ action だけを再駆動する。
- commit 後の revoke は registration/dispatch/provider を禁止し、factory の帰還で得られた exact worker を既存の未開始 cleanup/physical settlement へ接続する。
- factory/external execution は adapter、request/fence/activation、control/global gate、core、storage locks の外で行う。

`CALL_START_COMMITTED` は allocation 成功、runtime authority、provider-entry authority を意味しない。shared action lifecycle は機械的な commit/開始/帰還だけを保持し、runtime/storage/semantic authority を所有しない。provider-entry、first-winner、retry/reconciliation、UNKNOWN、inspection-only、NOT_MATERIALIZED、default application isolation の契約は変更しない。

## Consequences

guard 内の commit は単なる予約や freshness boolean と区別される。commit 後に現在 authority を再確認して factory obligation を取り消さない。一方、factory 後と runner registration の既存 admission は再確認し、失効した execution を dispatch しない。worker が観測できない factory exception は従来の allocation slot の証拠に従い、UNCERTAIN を成功/未割当に変更しない。

## References

[Architecture](../architecture.md#owner-core-の実装-api)、[execution adapter](../persistence-chat-execution.md#final-leaf-の受理証拠と-continuation)、[ADR-0001](0001-activation-authority.md)、[ADR-0002](0002-physical-ownership.md)、[ADR-0003](0003-persistence-orchestration.md)。
