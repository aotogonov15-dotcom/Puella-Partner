# Current v2 — Live Trial Final Activation Wiring

後続2026-10-22の [Credential Enrollment Preparation](bounded-real-llm-credential-enrollment-preparation.md)で、
取得済み値から未認可scopeを組み立てる純粋関数と本人操作の契約を追加した。
実取得・正式登録・再起動時pin供給の最終接続は未実装・別承認で、二つのsealは閉鎖のまま。

後続2026-10-22の [Scoped Activation Prepared](bounded-real-llm-scoped-activation-prepared.md) で、
offline pin比較を `require_scoped_conditions` に追加した。完全source scopeがなければ候補も読まず拒否。
実identity登録方式と二つのseal解除は別承認。下記の追加実装不要は2026-10-21時点の判断である。

2026-10-21 JST。調査対象は `427954ec6e9cbfe7b7a5cfe0e8d22383fb32b69a`。
**Final Activation Wiring Prepared / Independent Review Pending / Real API Not Authorized**。

既存の [Approved Configuration](bounded-real-llm-approved-configuration-wiring.md) と
[Scoped Activation](bounded-real-llm-scoped-activation-wiring.md) に必要な offline 接続は存在する。
本 Task では製品コードを重複追加せず、接続根拠と最終承認・実行の残作業を確定する。
実 identity 登録、有効実認可・real 枠発行、実キーの存在・値・長さ・digest の取得は行わない。
二つの source seal と空の実 pin を維持する。この文書は実行承認書ではない。

後続2026-10-22の [Offline Identity Pinning](bounded-real-llm-offline-identity-pinning.md) では、
既存ローカル候補のProjectと合意条件をメモリ上だけに固定し、最大24時間の条件を承認済みとして照合する。
本書の「実identity未設定」は正式なsource完全pinについてであり、ローカル候補の存在と区別する。
既存候補は変更せず、実credential identity/digest、実window、認可、real枠は引き続き未発行である。

## 合意条件と固定先

| 項目 | 固定値と根拠 |
|---|---|
| API / endpoint / model | text-only OpenAI Responses、`https://api.openai.com/v1/responses`、exact `gpt-5-mini`。`ResponsesWirePlan` |
| Request options | reasoning `minimal`、truncation `disabled`、`store=False`、SDK retry `0`。不一致は wire 構築時に拒否 |
| 試験の wire / timeout | 4,096 tokens / 60 秒。`APPROVED_CONFIGURATION.wire` と eventual scope の完全一致を要求 |
| 容量 | `gpt-5-mini-text-responses-20261020-r1`、失効 `2026-11-19T00:00:00Z`（09:00 JST）。期限延長なし |
| 製品生成予約 | 32,768 tokens。`_compose_execution` はこの値を維持する。wire 4,096 に置換しない |
| 送信回数 | 同一試験の通算最大3。固定 root 外台帳が正本。失敗・再起動でも返却しない |
| Character | `TrialPaths.character()` の合成 `detailed_prompt` が50,000文字。header を含む `build_instructions()` 全文の UTF-8 digest を scope と request で照合 |
| 会話 / 再起動 | 同一登録 Store / Conversation。2送信 → 正常 AppClose → 別 PID で load → 3送信目 |
| 音声 | 既存 smoke composition の Fake TTS / Fake Media |
| Project / 取得元 | `Default project` は表示名。実 Project ID は未設定。取得元は Windows **User** 環境変数 `OPENAI_API_KEY` |
| 費用 | USD 1 は計画目標。課金ハードキャップを実装した値ではない |

`ApprovedTrialConfiguration` は不変の計画であり認可ではない。
revision は `approved-trial-configuration-20261021-r1`。
PID ごとの2＋1配分と予算目標は実施手順でもあり、その独立した強制機構は追加していない。
60秒は SDK / HTTP の I/O timeout であり stream 全体の絶対終了期限ではない。

## 追加実装不要と判断した接続

以下は実コードと既存 tests を照合した結果であり、実経路を試した結果ではない。

| 関数 / 契約 | 接続と拒否条件 |
|---|---|
| `require_scoped_conditions` / `ScopedTrialConditions.from_record` | `_APPROVED_SCOPE=None` を拒否。完全 pin の strict fields、wire、candidate revision、取得元、instructions 全文 digest を検査。省略項目を Mock 値で補完しない |
| `ScopedTrialConditions.validate_contract` | candidate 認可 ID、trial/root、`smoke-test` Character、credentials、期間、wire、条件 revision を source pin と照合。Store/Conversation は初期登録で確定し、issuer/gate が登録・grant と別途照合する |
| `scoped_paths` / `PreparedRealTrialPaths` | source pin から専用 real domain を選択。Fake `TrialPaths` と区別し、scope を登録 contract へ結合 |
| `initialize_scoped_trial` / `PreparedRealAuthority.begin` | issuance seal が filesystem/registry/Store/real 枠作成より前に拒否。seal 解除だけで pin 検査を省略できない |
| `scoped_contract` | 正規初期登録の Store/Character/Conversation を読み、pin の条件と結合。未知 identity を補完しない |
| `issue_scoped_trial` / `ExecutionIssuer.issue_real` | 新規 real 登録に一度だけ発行する準備。現状 seal で拒否。`_issue` は既消費・既発行・pending を拒否し exact readback |
| `compose_scoped_trial` / `ExecutionIssuer.load_real` | 再起動は同じ登録と既存 grant を load する設計。自動発行・枠補充なし。現状 entry seal で拒否 |
| `scripts.scoped_live_trial.main` | 既存 `initialize` / `issue` / `resume` は先頭 seal で終了コード2。新たな公開 command/flag は追加しない |
| `selected_credential_source` / `windows_user_credential_source` | User scope adapter metadata を選択。entry seal と source pin 検査が先。選択時にキーを取得しない |
| `_read_windows_user_value` / `_query_user_value` | 実 getter 直接呼出しも winreg import 前に拒否。将来は HKCU Environment の REG_SZ だけ。Process/Machine、展開、.env、別 service への fallback なし |
| `ExecutionGate.consume` / `validate_spent` | 正規 grant、request、期限、owner、登録、選択 identity を確認し、外部先行の耐久消費/readback を実行。Fake grant で real 経路へ昇格しない |
| `ScopedCredentialAdapter.acquire` / `SelectedCredentialLease.for_sdk` | 実 grant と exact request contract、取得元、selection を照合。既存 transport attempt が lease を保持した後で callback と digest 検査を一度だけ実行 |
| `PreparedLiveExecutionTransport._acquire_execution` / `_validate_entry` | 消費後、取得前後、constructor 後、Responses entry 前に再検査。ledger 待機後も owner / 時刻 / selection / Stop / AppClose を fresh に確認 |
| `_construct_owned` / `_cleanup_client_attempt` / `_finish_client_attempt` | constructor 副作用前に exact 資源を保持。正常 close 帰還 → lease release 帰還 → attempt 解放。close/部分 constructor/release 不明は責任と消費を保持 |
| `_compose_execution` / `ProductExecutionObserver` | 既存 persistence adapter/core/Store と同じ snapshot を観測。cleanup は既存 `pending_cleanup` / generation / `persistence.execution` AppClose blocker へ接続 |

通常 `OpenAIChatService` への迂回は限定試験の代替ではない。
二つの seal は `live_execution._require_real_issuance` と `_require_real_entry` で、いずれも無条件 `_deny()`。
候補、Fake 認可、偽 real 型、CLI、INI、環境変数、root 変更から解除しない。

## Identity の意味と未確定事項

| 値 | 意味 / 現状 |
|---|---|
| Project 表示名 | `Default project`。Project ID の代用にしない |
| `CredentialSelection.project_id` | 実 Project の識別子。未登録。SDK の `project` に明示するが、それだけでキー所属を証明しない |
| `key_selection_id` | 選択 credential の非秘密 identity。キー本文・末尾・digest とは別。未登録 |
| `credential_sha256` | 独立して対応確認・登録したキー値との同一性を constant-time 比較する値。未登録。Project 所属・有効性・実行許可の証明ではない |
| `credential_source` | Windows User scope 取得元 ID。Process 継承値を User 由来と扱わない |
| trial / 認可 / root / 期間 | 実値未設定。candidate ID と durable grant ID は別。初期登録後の Store identity と結合する |

ユーザーによる Platform と User 環境変数の末尾一致確認は、キー全体の同一性・所属・有効性を証明しない。
今回の Dummy 一致/不一致検証を実キー確認の PASS にしない。

将来の登録は、ユーザーが対象 Project / credential、実行ユーザー、取得元、trial/root、期間、
照合・登録操作を承認した後の限定ローカル操作とする。秘密のキー値は chat、log、INI、SQLite、台帳、Git に転記しない。
キーは既存 User getter → 所有 lease → digest 検査 → SDK のメモリ内経路だけを使う。
表示例外 chain を抑止するが、Python 文字列の zeroization、SDK 内部 copy や任意 debug dump の消去保証はない。

現在の **source pin に実 Project ID / digest を具体化する方法は未承認**である。
ソースへのハードコードが必要なら実施前に停止して相談する。
非秘密の選択 ID / digest は既存の `scoped_conditions` / 登録 contract に含まれる設計なので、
将来の登録承認では既存 root/台帳への記録範囲も確認する。秘密値の非保存と混同しない。
本 Task はその問題を架空値・外部 pin file・env flag・新規 enrollment command で回避しない。
既存契約に沿う実値登録方法の決定は後続作業であり、一般化認証基盤・新規永続保存先の導入は認めていない。

## 容量と費用の確認

2026-10-21 JST に取得した [公式モデルページ](https://developers.openai.com/api/docs/models/gpt-5-mini) は
exact alias の掲載、Deprecated 表示、context 400,000 / 最大出力128,000、標準 text 単価
1M tokens あたり入力 USD 0.25 / cached 入力0.025 / 出力2.00を示す。
これは当該 Default project の利用資格、実成功、適用料金、alias 実体、minimal 対応の実証ではない。
models API / token counting API / Responses API / Platform credential 操作は行っていない。
Deprecated を理由にモデルを置換せず、実行前に提供可否を再確認する。

ローカル `ModelCapacity` と wire は同じ revision / expiry を要求する。
`CapacityClock` は期限切れ・時計異常を拒否し、`AdmissionClock` は認可 window も検査する。
認可失効を容量期限より後に置けない。今回の文書確認を revision の延長として扱わない。

v2 本文の計画枠327,680 unitsと margin 8,192から、従来見積りの入力仮定は各回335,872 tokens。
`327680 + 8192 + 32768 = 368640 <= 400000` はローカル容量判定との関係であり、
units は provider token の計測値ではない。容量式単独の入力余地359,040 unitsを、
v2 本文枠や実入力承認値へ読み替えない。50,000文字も50,000 tokensとは限らない。

履歴0/1/2を含む各回全入力に同じ335,872を仮定し、cache割引なし・出力各4,096とすると、
合計入力1,007,616 / 出力12,288で
`3 * (335872 * 0.25 + 4096 * 2.00) / 1000000 = USD 0.276480`。
reasoning は wire 出力枠内。入力を各回400,000とする追加の余裕評価は USD 0.324576。
いずれも計画用の算術で、実 token 上限・実請求・USD 1以内の保証ではない。
API framing、料金/tier、税/為替、並行利用、Project 課金制御、実入力 token の確認は残る。

## 承認後に行う実行順序

以下は実行可能な新規スイッチではなく、後続の承認対象である。現コードでは手順2以降の real 操作を拒否する。

1. 対象 commit、Git/remote/manifest/保留 branch、固定外部台帳の既存記録、容量期限を確認する。
   exact model、入力/出力評価、料金、実行 window、Project/credential と User 値の対応を確定する。
   実 identity 登録・seal 限定変更の具体的差分をレビューし、操作ごとの明示承認を記録する。
2. `initialize_scoped_trial` → `PreparedRealTrialPaths.initialize` の新規 real domain を一度だけ作成する。
   既存 Store owner の初期登録 Store/Conversation/Character を照合する。Fake root/行を転用しない。
3. `scoped_contract` と承認条件を照合し、`issue_scoped_trial` → `ExecutionIssuer.issue_real` を一度だけ実施。
   durable artifact、ledger identity、登録、残枠、window の readback を確認する。
4. `compose_scoped_trial` で既存認可を load。50,000文字の全文、wire4096/60、Fake Speech/Media を確認する。
   正常送信2回、成功履歴0→1、各 completed final の一回配送、耐久消費2件を記録する。
5. exact Stop と正常 AppClose を確認する。terminal 保存、client/HTTP/lease/Store/Settings/worker/
   executor/Qt の帰還を確認してから、別 PID で同じ登録・認可・残枠を load する。
6. 履歴2の3送信目を実施し、同一 Store/Conversation、3件消費、4回目の provider 拒否と draft 保持、
   final-only Speech と terminal 保存を確認する。保持した draft は試験担当者が内容を確認し、
   自分の合成・未送信 draft を明示的に取り下げる。既存の
   `tests/bounded_trial_probe.py` の resume 手順は、保持を assert した後に
   `window.message_input.clear()` でその合成 draft を取り下げている。
   実施時も担当者自身の明示操作で入力欄を空にし、draft/held/未保存本文と既存保存責任の
   解消を確認してから正常 AppClose/物理帰還へ進む。draft を保持する場合は既存の
   [未保存本文保護](unsaved-data-protection.md)に従い、解消するまで終了を待つ。
   拒否や close を契機に暗黙破棄しない。受理済み Turn の保存責任を取下げで消さない。

COMMIT UNKNOWN、発行/消費 return loss、kill、pending publication、登録不一致、期限切れ、
close/release 不明では停止する。再発行・枠返却・root 巻戻し・自動 retry・再送・不明 close の再実行をしない。
semantic success と cleanup success は別であり、外側検証 Job の終了も正常 AppClose の代替ではない。

## 実API限定試験までの残作業

| 区分 | 残作業 |
|---|---|
| 追加コード / 設計判断 | 実 identity の限定登録方法を承認する。source hardcode が必要なら先に相談。完全 pin と二つの seal を exact trial 条件でのみ有効化する最小差分を作り、offline 回帰と Astra 独立レビューを完了する。今回の製品コード追加は不要 |
| ユーザー承認 | 実 Project/credential 対応と登録操作、実行ユーザー、trial/認可/root/登録 Store/期間、最大入力と wire4096/60、費用前提、対象 commit、有効実認可・real 枠発行、User 値取得/使用、実 SDK/通信、通算最大3送信を明示承認する |
| 承認後の実行操作 | 上記1〜6。限定 bootstrap → exact 登録 → 一度だけ発行/readback → 2送信 → 正常終了 → 別 PID の同じ登録 load → 3送信目 → 4回目拒否と全 owner 帰還。UNKNOWN は停止 |

persistence 既定OFF、v1/v2、R5 `VERIFIED_RETAINED`、Recovery/Startup、保存/終了/所有権契約は変更しない。
既知の旧600秒TIMEOUT、長path FAIL/teardown ERROR、Startup watchdog、native 異常、
clipboard/Qt app-data、junction/hardlink、長文 Editor 性能、continuous full suite は解消扱いにしない。
独立した2026-10-17開発方針・Trust Boundary Decision原文は今回も未特定。
AGENTS、architecture、ADRと保存済み Trial 文書の境界を維持する。
同一ユーザーによる source/private method/全媒体の整合的改変や native DLL 全I/Oへの sandbox 保証は追加しない。

## 検証と Astra への申し送り

本 Task の新規 log / argv / 完了 summary / exit code / Job 観測 / 台帳比較は
`outputs/final-activation-wiring-20261021/` に保存し、最終結果は `task-report.txt` に記録する。
既存の独立105 PASSや実装132 PASSを今回の実行件数として加算しない。
Fake/Mock 子環境は親の credential を継承せず、User/HKCU/network/GPU/TTS を guard で拒否し、
HTTP Mock と Dummy credential、新規隔離 fixture だけを使う。Python audit は OS sandbox ではない。

今回完了した focused 10 run は重複除外 **101 unique PASS**（既存99・新規静的probe2）。
候補/User取得元32、静的seal/Scoped/容量12、Execution identity10、cleanup21、Speech/Stop/切替11、
root/Store5、台帳UNKNOWN/競合/kill10。完了runは終了コード0、pytest FAIL/ERROR/SKIPなし。
全11 runのJob観測はphysical_return=True / active=0、監査拒否記録0。
途中の別runは2件通過後、次のFake fixture準備中にnative access violation（0xC0000005）で終了した。
完了summaryはなくPASS群へ加算しない。同じ6caseの分割runとE2Eは完了PASSだが、
native異常の原因はUNKNOWNであり解消扱いにしない。log/stack/child終了コードを保持する。
文書link・実在関数・費用算術検査もPASS。実キー・実認可・実通信の証明へ拡張しない。

Astra は追加実装不要の根拠、条件と snapshot の照合、pin/source seal の不変、実 ID と表示名の区別、
digest と所属/認可を混同しないこと、登録方法の未承認部分、lease/spend/cleanup の連続所有、
2＋1の別 PID と4回目 draft 保持、台帳保全を重点確認する。実APIは引き続き未承認である。
