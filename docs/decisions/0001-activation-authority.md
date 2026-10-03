# Activation authority and persistent identity separation

Status: Accepted

## Context

会話と Turn は再起動後も残る。一方、ActivationId、受理済み request、worker、音声実行の権限は、その実行に固有で短命である。履歴表示や保存 acknowledgement は、古い非同期結果が届く時にも発生する。

## Decision

実行は既存の exact ActivationId/request 所有権と、その時点の admission 条件で認可する。ConversationId、TurnId、選択行、DB revision/digest/acknowledgement は保存と相関のためだけに使う。表示の現在性と保存完了はそれぞれ別に判定する。

## Consequences

保存済みの会話を開いても provider、Speech、TTS は始まらない。非同期 callback は receipt を回収したうえで、表示または実行へ反映する条件を個別に確認する。「ConversationId/TurnId/current selected row があれば非同期実行を認可できる」という簡略化は、旧 request と新しい選択を取り違え、失効した実行を復活させるため採用しない。

## Protected invariants

- 永続 ID と storage acknowledgement は runtime authority にならない。
- 同一 character の会話切替でも旧 exact request を止め、provider-entry と順序付ける。
- 履歴の projection から音声・provider 実行を開始しない。

## Affected subsystems

Conversation domain/service、MainWindow の request registry、Chat worker の provider-entry、履歴 UI、Speech。

## References

[Architecture: Phase C/D](../architecture.md#phase-cd-の実行基盤)、[Phase E identity](../architecture.md#phase-e-の-identity-と-authority)、[会話操作](../architecture.md#会話操作と切替)。検証では exact Chat authority、provider-entry、古い load/selection callback、UNBOUND の履歴操作を扱う。

[ADR-0003](0003-persistence-orchestration.md) はこの authority 分離を維持したまま、Turn lifecycle owner と snapshot/provider-entry への handoff を定める。volatile ticket、persistent ID、receipt から runtime authority を与えない。

## Change policy

実行権限の根拠を変更する場合は承認済み設計変更と本 ADR の改訂または新 ADR を要する。テストと実装も同じ判断へ揃える。
