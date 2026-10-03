# Logical terminality and physical ownership completion

Status: Accepted

## Context

Turn の意味上の終了、保存 ticket の論理解消、worker や SQLite、音声 source/WAV の物理回収は別の時点で起こる。破損時には証拠保全と active SQLite transaction の終了が衝突し得る。

## Decision

論理結果を物理的な終了証明に使わない。受理済み SQLite 処理の必須 settlement は、未取得の処理前 file 像の保持に優先する。SQLite が必要とする rollback/journal/primary への効果は settlement として許し、任意の repair、restore、cleanup は別の recovery 許可に従う。

## Consequences

receipt、handle、connection、thread、worker、source/WAV の exact 所有権を終了まで追跡する。「semantic terminal または persistence ticket 完了で resource cleanup も済む」という簡略化は、payload の早期解放や危険な exit を招くため採用しない。安全に取得できなかった過去の file 状態は保全済みと主張しない。

## Protected invariants

- 物理処理が未完了なら `ABANDONED_TO_RECOVERY`、payload 解放、storage-settled、safe exit は成立しない。
- 必須 settlement の完了は保存成功や任意 recovery mutation の許可を意味しない。
- `UNKNOWN` の公開用 result で original history が unavailable でも、捕捉済み本文の private retention 責任は独立して残る。exact physical attempt の settlement／owner release と result／history 責任の解消まで保持し、責任解消後は receipt のためだけに本文を残さない。
- `AppCloseCoordinator` は storage 以外の全 owner を quit 直前に再確認する。

## Affected subsystems

Storage owner と recovery/maintenance、Chat worker、Speech、Playback、CharacterSession、Runtime、WAV registry、AppCloseCoordinator。

## References

[Architecture: storage](../architecture.md#storage-architecture)、[B1-F1](../architecture.md#b1-f1-必須の物理-settlement)、[終了](../architecture.md#終了)。検証では transaction/receipt/thread 回収、worker runner 帰還、source/WAV 解放、終了 barrier を扱う。

[ADR-0003](0003-persistence-orchestration.md) はこの物理境界を維持したまま、ticket の論理解消・retirement、receipt/history handoff、AppClose 向け observation を定める。UNKNOWN の private retention と必須 settlement の責任は引き続き独立して残る。

## Change policy

安全終了の物理条件や settlement と任意修復の境界を変更する場合は承認済み設計変更と本 ADR の改訂または新 ADR を要する。
