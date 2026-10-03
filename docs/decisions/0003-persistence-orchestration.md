# Persistence orchestration and Turn lifecycle ownership

Status: Accepted

## Context

`d170cbadd2fb3bbc612848f5a6f9d6baebb0d86a` 時点で C1A、C1B、C1C-I、C1C-T と pure context builder は実装済みである。一方、これらを連続した Turn lifecycle として所有する persistence orchestration、R1、provider/UI integration、storage-integrated AppClose は未実装である。R2/R3/B1/R5 も未実装であり、既存 storage close と Phase C/D の終了テストはこれらの統合を証明しない。

initial と terminal は別 transaction なので、initial attempt が終わってから terminal command が生まれるまでの責任を storage receipt/Future だけでは表せない。さらに UNKNOWN、結果配送失敗、original history の private retention、late COMMIT は、意味上の終了・保存義務・物理終了を異なる時点で進める。既存契約を変えず、その上位の owner と handoff を明文化する。

## Existing invariants

- [ADR-0001](0001-activation-authority.md): persistent ID、receipt、revision、digest は runtime authority ではない。表示の現在性、歴史的保存完了、exact live execution を分離する。
- [ADR-0002](0002-physical-ownership.md): logical terminality/保存義務の解消は物理終了ではない。必須 SQLite settlement は未取得の処理前 file 像の保持に優先し、任意 recovery mutation を許可しない。
- initial COMMIT 確認前に ChatWorker/provider/Speech interaction を開始しない。initial/terminal の identity、v1 schema/reason domain、正の一意 seq、revision、immutable replay payload を維持する。
- semantic terminal は最初の claim 一回のみ。snapshot は original transaction history と accepted input から transaction 外で構築し、現在 DB から置き換えない。
- UNKNOWN receipt を遡及変更しない。logical COMMIT の確認と元 physical attempt の COMMIT provenance を区別する。public history unavailable は private retention 完了を意味しない。

## Decision

### Ticket ownership model

durable preparation 開始時に TurnId と volatile な Turn lifecycle ticket を作り、storage submission 前に exact owner が入力/command と責任を登録する。ticket identity は orchestration session 内で一意であり、store/Conversation/Character/Turn に不変に結び付く。initial `(INITIAL_TURN, TurnId)`、claim 後の terminal `(TERMINAL_TURN, terminal_op_id)`、各 storage `(owner_session_id, attempt_id)` を相関するが同一視しない。

一つの lifecycle owner が initial 保存から snapshot、semantic decision、terminal 保存・照合まで継続して所有する。initial COMMIT/attempt retirement と terminal operation の間に ownership gap を作らない。未受理 draft と R1 の held request は durable preparation 前なので TurnId/ticket を持たず、それぞれの入力 owner が責任を持つ。

materialization evidence、semantic state、persistence progress、physical responsibilities、logical outcome は別軸とする。通常の logical completion は凍結 terminal の COMMIT 確認、条件付きの非 materialization は下記選択1に従う。R2/R3/B1 の解決は各 slice の条件を要する。ticket retirement は論理解消に加えて全物理責任/未完 handoff を解消または確実に次 owner へ移管した後であり、移管先の責任は全体 barrier に残る。

ticket/receipt/Future/SQL transaction は別物であり、ticket や original history/snapshot を新 DB table、marker、operation ledger へ保存しない。restart 後に旧 ticket・payload・runtime authority を再構成しない。重複 callback/replay は既存の exact record へ合流し、新しい winner/operation ID を生成しない。

### Approved architecture choices

1. **Initial noncommit → NOT_MATERIALIZED:** 全関連 attempt の未解決 commit possibility がなく、logical initial COMMIT 不在を十分に証明でき、保存継続を終了してよく、original user body/unsaved data が明示的な non-materialized-data owner へ確実に handoff 済みの場合だけ許す。write failure や一つの NOT_COMMITTED receipt だけでは足りない。条件不足なら ticket/responsibility を保持する。この outcome は破棄同意や safe exit ではなく、移管先の未保存データ責任は残る。
2. **Initial UNKNOWN during live request:** 通常保存を継続できない live request は provider entry を禁止し、未 claim なら `REJECTED / initial_save_failed` を一度だけ claim する。既決 winner を維持し、storage durability/元 receipt は UNKNOWN のまま保持する。late initial COMMIT は凍結した REJECTED（または先行 winner）の terminal 保存義務へ接続し、実行を再開しない。元 history unavailable の場合、現在 DB から provider snapshot を再構築しない。
3. **Inspection-only PENDING:** core は orchestration state を `BLOCKED` とし read-only を維持する。通常 READY、write admission、provider authority を開かない。storage の `INSPECTION` 状態と core の BLOCKED は別層の観測である。same-session terminalization/limited write recovery は core に含めず、将来採用するなら **別 ADR** を要する。

### Semantic terminal winner

exact Turn lifecycle owner だけが winner を claim する。provider result/cancel/supersession/switch/shutdown は候補であり、未 claim 時の既存 R6 優先順位と provider-entry 前後分類を維持する。terminal state/reason、terminal_op_id、claim 時刻、assistant payload、既存 snapshot の digest を callback/描画前に一体として凍結する。

late initial COMMIT、late provider result、cancel、character switch、shutdown、terminal UNKNOWN、delivery failure、後着 snapshot は既決 winner を置換しない。storage writer は payload の validation、durable write、replay/conflict、非変更照合を行い、runtime semantic decision を選ばない。terminal 保存失敗を別の FAILED/REJECTED payload で上書きしない。

### Publication / retention / physical completion separation

storage attempt owner → orchestration owner → immutable snapshot owner の handoff を明示する。receipt 回収と history の受領を分け、original attempt provenance と store/target/seq/history upper bound、accepted persona/policy、元 post-initial snapshot revision を照合する。Future が done、result が見える、callback が戻る、receipt が渡ることは、それぞれ他の条件の証明にならない。

snapshot の構築・検証・所有が完了して raw history の残る責任がなければ、その重複本文参照を解放する。terminal/retry/reconciliation command の寿命は別であり、receipt 存続だけを理由に不要な raw history を残さない。UNKNOWN の captured history は public unavailable のまま、元 attempt の必須 settlement、必要な connection close/owner release、result/history/delivery 責任の解消まで private に保持する。logical COMMIT 照合で元 attempt の履歴 provenance を捏造しない。

delivery failure は既知 COMMITTED を失敗へ変換しない。論理解消後も未回収 attempt/receipt/connection/thread があれば physical unsettled。late evidence が義務を生み得る間は exact owner を保持し、同じ ticket と終了 observation へ反映する。

### Retry policy boundary

storage は typed failure facts を公開し、orchestration が retry policy を判断する。BUSY/LOCKED/OTHER_SQLITE/NON_SQLITE/UNCLASSIFIED を区別し、取得できた numeric SQLite primary/extended code、durability、operation evidence、最大 write stage、settlement/retirement observation を相関する。category は noncommit の証明を代替しない。raw exception message/detail string parsing は使わない。

自動 write retry は proven NOT_COMMITTED、typed BUSY/LOCKED、logical COMMIT 未確認・他の未解決 commit possibility なし、先行 attempt settlement/handoff/retirement 完了、元 immutable command 保持、operation の使用済み追加 retry 回数 < 2、admission/recovery gate 許可の全条件でのみ行う。追加 retry は 100ms → 500ms、initial/terminal ごとに別 budget。backoff は transaction/worker/依存 command queue を占有しない。UNKNOWN は自動 write retry せず、非変更照合する。

現行 receipt の `SQLITE_PROVEN_NONCOMMIT` だけでは BUSY/LOCKED を証明できない。typed write-failure evidence の補完前に自動 retry を有効にしない。result delivery/retirement の再駆動を新しい business write retry と混同しない。

### Shutdown boundary

core は `new_admission_closed`、`unresolved_logical_tickets`、`pending_physical_work`、`pending_handoffs`、`pending_private_retention`、`retry_or_reconciliation_pending`、`storage_physically_closed`、`obligation_generation` を意味として分離した typed observation を将来の AppClose に公開する。件数ゼロ/Future 完了と logical/physical completion は互いの代用ではない。

正常 shutdown は新規 user admission 閉鎖 → 既存 obligation 完了 → late evidence による新義務取り込み → storage physical close → quit 直前の最新 generation と全 owner barrier 再確認とする。obligation を処理する前に storage close で必要な terminal write を締め出さない。incident/UNKNOWN の必須 settlement では先に元 storage owner を物理 close しても、未解決 ticket を残して safe exit としない。

R3/B1 未実装の段階では一部障害が安全に BLOCKED のままとなり得る。non-materialized-data owner への移管も未保存データ責任を消さない。timeout/close/cancel を同意へ変換しない。既存の Chat/Speech/Playback/Session/Runtime/WAV barrier を維持する。

## Rejected alternatives

| 不採用案 | 理由 |
|---|---|
| initial/terminal ごとに切り離した ticket | initial 完了と semantic/terminal 保存の間に所有者不在を作る。 |
| NOT_COMMITTED receipt または write failure だけで NOT_MATERIALIZED | prior logical COMMIT、他 attempt の commit possibility、未保存本文の責任を見落とす。 |
| initial UNKNOWN を semantic noncommit と解釈する | durability 不明を消し、late COMMIT 後の terminal 保存義務を失う。 |
| initial UNKNOWN を理由に provider entry、現在 DB からの context 再構築を許す | original history provenance と exact runtime authority を保証できない。 |
| storage writer が terminal winner を選ぶ／後着で更新する | live semantic ownership と一回限りの claim を破る。 |
| inspection-only の PENDING 確認から write 復帰する | 新しい recovery authority を core へ暗黙導入する。将来は別 ADR で扱う。 |
| exception/detail の文字列から BUSY/LOCKED を推測する | typed evidence を欠き、non-SQLite/不明な失敗を自動再実行し得る。 |
| receipt 配送、Future 完了、logical outcome を safe exit とする | private retention、未回収 callback/attempt/SQLite resource、late obligation を見落とす。 |
| raw history を terminal COMMIT まで無条件に保持する | snapshot/command の必要寿命と混同し、不要な本文保持を延長する。 |

## Consequences / limitations

この ADR は canonicalization であり production code/tracked tests/schema の変更を含まない。ticket core は既存 storage primitives と pure builder に依存し、R1、provider/UI wiring、storage-integrated AppClose は後続とする。R2 delete、R3 consent、B1 marker/abandonment/recovery mutation、R5 migration を core に含めない。

C1AX StartResult typed classification/startup・inspection stage は B1/R5 具体実装前の独立必須 slice であり、ticket core の前提ではない。core は非 READY を fail closed とし detail を parse しない。write retry 用 typed failure evidence の補完とは区別する。

具体的な owner class/API、non-materialized-data owner の配置、typed evidence/observation の具象型・通知手段は実装選択として残す。責任を受領する owner がまだなければ NOT_MATERIALIZED を確定できない。process death 後の ticket/history/snapshot 復元、provider 再開、bounded な時間内の必ず成功する shutdown は保証しない。

## References and consistency review

正確な状態軸、handoff 解放条件、retry predicate、provider-entry、AppClose observation は [architecture](../architecture.md#persistence-orchestration--turn-lifecycle-ticket) と [終了](../architecture.md#終了) を参照する。ADR-0001/0002 の authority/physical ownership 境界は変更しない。

照合した履歴は `cdd3183`（domain/context）、`a58c1d8`（C1A）、`ba4a782`（C1B）、`1212f85`（C1C canonical contract）、`2445c51`（C1C-I）、`78c5769`・`b7ae5c3`・`4df8748`（history lifetime/provenance）、その後の admission/dequeue/delivery/retirement 修正、および `d170cba`（C1C-T）。current code/test の入口は architecture の実装状況表に記す。

既存 tests は storage primitive と context、Phase C/D owner の証拠である。今回追加した orchestration policy の実装検証済みとはしない。後続検証では noncommit handoff の成否、UNKNOWN と late COMMIT、first terminal claim、original provenance、重複/再配送、typed retry/budget、inspection-only BLOCKED、終了時の late obligation を観測可能な振る舞いとして扱う。

## Change policy

本契約の ownership、semantic winner、history provenance、retry、終了条件を変える場合は承認済み設計変更と ADR の改訂または新 ADR を要する。特に inspection-only から write authority を復活させる案は別 ADR で承認する。
