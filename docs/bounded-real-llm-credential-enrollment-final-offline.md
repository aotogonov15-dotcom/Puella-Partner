# Current v2 — Credential Enrollment Final Offline Wiring

2026-10-22 JST。実credentialを扱わないオフライン接続の実装。
**Credential Enrollment Final Offline Wiring Complete / Independent Review Pending / Real API Not Authorized**。

後続の [Caller Binding & Trusted Pin](bounded-real-llm-caller-binding-trusted-pin.md) が caller 照合と
registry 起点の完全Mock pin loadを追加した。本書の手順にはその必須条件を併用する。

## 既存機能と今回の接続

既存の正本は [architecture](architecture.md)、ADR-0001/0002/0003/0006/0009、
[Enrollment Preparation](bounded-real-llm-credential-enrollment-preparation.md)、
[Scoped Activation](bounded-real-llm-scoped-activation-prepared.md)、
[Cleanup Ownership](bounded-real-llm-cleanup-ownership-correction.md)。
独立した2026-10-17開発方針・Trust Boundary Decision原文の所在はUNKNOWN。

| 区分 | 実装・責任 |
|---|---|
| 再利用 | `ScopedCredentialAdapter`、`SelectedCredentialLease`、scope/完全contract、`PreparedRealTrialPaths`、既存issuerのload、外部耐久予算、attempt/cleanup/AppClose |
| 追加 | digest計算前の完全metadata検査、登録用deferred lease、所有済みleaseからのscope準備、独立完全pinと登録条件・時刻の明示比較 |
| 維持 | 新しい認可型・台帳・永続保存先・cleanup owner・CLIを追加しない。正式完全pinはNone、二つのsource sealは無条件拒否 |
| 後続承認 | 実Windowsユーザーの信頼済み観測とsource pin、実取得・digest・正規登録、実完全pinの正式供給、限定発行・送信のsource差分と実操作 |

## 登録用leaseからscopeまで

`enrollment_proposal` はdigest以外の全fieldと独立 `OfflineIdentityPin` / selectionを比較し、
placeholder digestの構造提案を返す。この段階ではhash計算も取得も行わない。
placeholderは実digest・承認・既存digestの上書きではなく、保存対象にしない。

`ScopedCredentialAdapter._enrollment_lease(proposal)` は既存lease型を返すだけで、取得しない。
呼出し元は **getter呼出し前に同じleaseを既存の責任holderへ保持** する。
登録用callbackのproofは明示的にNone。未認可proposalを送信用grant/spendへ見せかけない。

`prepare_owned_credential_scope` は次を行う。

現在は既存 transport の caller / exact request / attempt も必須。型やsource来歴だけでなく、
pending attempt registry、lease作成元token、既存gate/owner/時刻を前後で検査する。

1. 独立に供給された承認対象SIDと観測SIDの型・完全一致、Windows User source metadata、
   Project/key selection、完全条件、同じsourceに由来する未使用leaseを検査する。
2. 既存AdmissionClockでwindowを検証してから、既存の一度限りの取得処理を実行する。
   getter内でsource handleが正常closeしたことを必要とする。
3. 取得中のselection/source/record変化を拒否し、取得した値を既存 `prepare_credential_scope` へ渡す。
   selectionと秘密値の責任を区別し、元のplaceholderと値を照合する誤りを避ける。
4. 時刻を再検査し、lease解放が正常帰還し、最後の時刻検査も通った場合だけscopeを返す。
   scopeは依然として未認可の提案であり、登録・発行・pin設定は行わない。

getter、hash、close、release、時刻検査の失敗・中断・return lossでは静的NOT_AUTHORIZEDだけを返す。
取得callbackは再試行せず、部分登録・上書き・自動修復・再発行もしない。
失敗時は呼出し元が同じleaseを保持する。close不明では既存attemptのpending cleanupへ残り、
新規受付を閉じる。query失敗後に正常closeできた場合だけ既存cleanupで解放する。
新規ownerを作らず、実コードの既存attemptへMock leaseを保持するテストで両方を確認する。

`windows_user_enrollment_source` はsource選択の接続点だが、先頭で既存issuance sealが拒否する。
取得callback自身も `_read_windows_user_value` のentry sealで拒否する。
この関数を呼んでも登録許可や送信許可にならない。
将来の「取得・登録だけ」の限定承認を有効real発行と分離するには、別の明示承認されたsource差分を要する。

SID引数は **照合用metadata** であり、OS本人確認の実装や権限ではない。
今回の観測値はMockだけ。実観測をCLI/INI/環境変数の自己申告で代替してはならない。
同じキー文字列のdigest一致はProject所属・本人・失効状態・API利用資格を証明しない。

## 正規登録へのhandoffと保存

返されたscopeを既存 `PreparedRealTrialPaths(scope=...)` へ渡すと、既存contractの
`scoped_conditions` に完全条件が結合する。`initialize()` は既存sealで拒否し、Store/枠を作らない。
後続の正式登録では既存exclusive publication/fsync/readbackと既存台帳登録だけを使用する。
登録済み・pending・部分書込み・return lossでは停止し、自動採用や再発行をしない。

秘密値は短命メモリ内だけ。新規コードは秘密値をファイル・SQLite・INI・log・Gitへ書かない。
将来の非秘密identity/digestの保存範囲は既存root markerと正規登録contractのみ。
別pin fileや第二の正本を追加しない。今回は実登録0、新規Fake登録0。
Python文字列zeroization、任意frame/context inspectやSDK内部copyの消去は保証外。

## 別PIDの完全pinとload

`validate_resume_pin(offline_pin, source_scope, registered_record, contract, clock=...)` は
独立に供給された完全source scopeを必須とする。登録recordはstrict parserで再構成して比較するだけで、
source pinの欠落fieldを補完せず、candidate/JSONを承認へ昇格しない。
Project、credential identity/digest、trial/root/authorization、設定/revision、元の絶対windowを比較する。
既存offline pinの最大24時間と容量期限、およびAdmissionClockの期限・時計異常拒否を再利用する。

既存 `scoped_contract` にこの比較を接続した。
Store/Conversation/Characterは既存の登録から得て、独立完全scopeとの比較後も、
既存 `ExecutionIssuer.load_real` によるexact grant / LedgerIdentity / 登録・台帳照合を必須とする。
scope自体は未登録時のStore/Conversation IDを創作せず、比較helper単体は台帳真正性を証明しない。
別PIDでissue・reserve・期限更新を呼ばず、既存loadだけを使う。

新規別PID probeでは、登録fixture JSONとは別のtest sourceから完全Mock pinを供給する。
両PIDで同じwindow/revisionを比較し、本来の `_load` / `_conditions` をin-memoryのMock台帳観測へ接続する。
Mock消費2件を保持し、issue/reserveの呼出し0を検査する。
これは実外部台帳や製品2＋1送信の再実行ではない。ローカルJSONだけ・pinなし・部分pinは拒否する。
異なるStore/Conversation、欠落・改変・pending・台帳観測異常・期限切れも拒否する。

本物の `_APPROVED_SCOPE` はNoneのまま。実完全pinの正式登録・永続化・別PID供給は未承認であり、
独立した信頼済みsource設定の明示レビュー差分を必要とする。新規永続先を選んだわけではない。

## P2と検証範囲

`test_approved_configuration` の固定期限2026-10-22 09:00 JSTに対して実時計を使う正例を、
既存AdmissionClockのwall/steady注入へ変更した。製品期限・容量revisionは変更しない。
元の期限前・期限瞬間・期限後をUTC/JSTで検査し、24時間と容量期限の早い方、
時計逆転・skew・NaN/inf/None、取得中期限切れ・逆転、別PIDの期限一致を検証する。
修正前の1 FAILと、Mock rootのslash表記を修正した途中1 FAILは最終PASSと区別して保存する。

実施runのcommand/JUnit/exit/Windows Job帰還は `outputs/credential-enrollment-final-offline-20261022/`。
子環境はOS項目のallowlistだけを継承し、実credential・User/HKCU・.env・実candidate・固定台帳・
network・GPU/TTS・新規Fake登録・実SDK構築をaudit guardで拒否する。
Python auditはnative DLL全I/OのOS sandboxではない。

変更していない予算/台帳/保存/製品probeについて、保存済み独立証拠のJUnit・exit・raw factsを照合する。
外部先行3枠消費、root巻戻し・未登録Store拒否、50,000文字全文、履歴0→1→2、
2送信→正常AppClose→別PIDの3送信目、4回目draft保持・明示取下げ、Fake Speech、
constructor/Stop/AppCloseの証拠を今回の新規PASS件数へ加算しない。
共通lease取得の変更箇所は直接再実行し、exact資源/attempt保持と正常帰還後の解放を確認する。

継続UNKNOWN: 長path、Startup watchdog、過去native異常、旧600秒TIMEOUT、clipboard/Qt app-data、
junction/hardlink、Editor性能、continuous full suite、実通信時cleanup、実remote main、
実model/effort、独立方針原文、model提供・Project資格・実料金。

## 後続操作とAstra申し送り

Astraは登録用取得の一度性、exact source/lease、取得中metadata変更とrelease return loss、
既存cleanupの保持、placeholderの非永続化、独立pinと登録dataの責任分離、
Store/Conversationの最終load照合、時刻境界、両sealのASTと未承認entry0を重点確認する。
SID観測と本物の完全pinを今回実装済みの実認可と誤認しないこと。

実API実証には、対象Windowsユーザー/Project/key対応、実取得・digest生成・正規登録の範囲、
完全pinの正式供給、対象commit/trial/root/認可ID/Store/Conversation/window、
real発行・枠・SDK・最大通算3送信を操作別に明示承認する必要がある。
実観測/source供給と限定seal差分を別途レビューし、既存台帳・保存・cleanup契約を維持する。

条件はResponses API / `https://api.openai.com/v1/responses` / exact `gpt-5-mini` / text-only /
reasoning minimal / truncation disabled / store=False / retry0 / wire4,096 / I/O60秒 /
通算3 / 合成50,000文字 / 同一Store・Conversation / 別PID2＋1 / Fake TTS・Media。
容量revisionは `gpt-5-mini-text-responses-20261020-r1`、期限2026-11-19 09:00 JST。
認可期限は発行後24時間と容量期限の早い方以内。今回実認可windowは開始していない。
USD1は計画目標で絶対請求上限ではない。

**Credential Enrollment Final Offline Wiring: READY（オフライン接続に限定、独立レビュー待ち）。**
**実API実証: NOT_READY / NOT_AUTHORIZED。実キー取得・実digest・有効発行・実通信・Git統合は禁止。**
