# Current v2 — Live Trial Offline Identity Pinning

後続2026-10-22の [Scoped Activation Prepared](bounded-real-llm-scoped-activation-prepared.md) で、
完全source scopeの型検査後だけ本helperを追加の拒否条件として接続した。
下記の未接続説明は本工程時点の履歴。source scope未設定と二つのseal閉鎖は維持する。

2026-10-22 JST。対象は非秘密条件のオフライン固定と既存契約との照合。
**Offline Identity Pinning Complete / Independent Review Pending / Real API Not Authorized**。
オフライン非秘密identity固定は READY。完全な実認可pinと実API実証は
**NOT_READY / NOT_AUTHORIZED**。この文書・候補・比較の成功は認可書ではない。

## 固定した情報と保存境界

ユーザーが作成した既存の `outputs/live-trial-local/identity-candidate.json` を、
既存 `read_candidate` だけで読み取る。Project IDの実値を表示・転記しない。
`candidate_path` のrepository root、`.gitignore`の`outputs/`規則、非tracked、
既存全祖先と対象のfile種別・symlink/reparse/hardlink検査を維持する。
canonical bytes・全field/型・条件・schemaの厳密な読戻しも維持する。
欠落・破損・不一致なら停止し、再作成・上書き・修復・削除をしない。

新しい `read_offline_pin` は同じreaderの結果から、不変の `OfflineIdentityPin` を
**プロセス内だけ**に作る。Project IDの永続保存先は既存候補の一つだけ。
pinの保存機構、新しいidentityファイル、CLI、issuerへの自動loadは追加しない。
候補のschemaやbytesを変更せず、Project IDのコピーを証拠に残さない。
既存候補の構文に加え、既存 `CredentialSelection` が要求する全長128文字以内を検査する。
長い候補は補正せず拒否する。`repr`にはProject IDを含めない。

| 固定対象 | 内容 |
|---|---|
| Project | 形式検証・読戻し済みのローカル候補ID。表示名は `Default project` |
| 取得元metadata | Windows User環境変数 `OPENAI_API_KEY`。値の取得・存在照会なし |
| Provider / API / endpoint | OpenAI / text-only Responses / `https://api.openai.com/v1/responses` |
| Model / options | exact `gpt-5-mini` / reasoning minimal / truncation disabled / store false / retry 0 |
| 予算・wire・timeout | 通算3送信 / 4,096 tokens毎回 / I/O timeout 60秒毎回 |
| Character・会話・再起動 | 合成50,000文字 / 同一登録Store・Conversation / 2送信→正常AppClose→別PIDの3送信目 |
| Speech / 費用 | Fake TTS・Fake Media / 合計USD 1の計画目標 |
| candidate schema | `live-trial-identity-candidate-20261021-r1`（変更なし） |
| 設定revision | `approved-trial-configuration-20261021-r1`（変更なし） |
| オフライン条件revision | `live-trial-offline-identity-pin-20261022-r1` |
| 状態 | `offline-pinned-unissued` / `real_api_authorized=False` |
| 承認済み期間制約 | 発行時から最大24時間、容量revisionの期限を超えない |

USD 1は絶対請求上限ではなく、60秒はstream全体の絶対deadlineではない。
合成詳細promptは50,000文字。headerを含むinstructions全文の一致は既存設定validatorを再利用する。
製品の生成予約32,768 tokensはwire上限とは別で、変更しない。

今回の指示で最大24時間の条件は承認済みになった。既存候補内の
`provisional_validity.state=pending-user-approval` は前工程の記録としてそのまま保持する。
現在の承認条件はこの文書と不変pinの `max_hours_after_issuance=24` で固定する。
開始・終了日時は未設定で、今回24時間のwindowは開始しない。
容量は `gpt-5-mini-text-responses-20261020-r1`、上限期限は
**2026-11-19 09:00 JST**（`2026-11-19T00:00:00Z`）。期限を延長しない。

## 既存の完全契約との接続

`OfflineIdentityPin.validate_scope` は、別途供給した完全な `ScopedTrialConditions` に対し、
既存構造・容量期限の検査、`APPROVED_CONFIGURATION.validate_scope`、exact Project ID、
条件revision、24時間以内のwindowを純粋に比較する。候補から不足fieldを補完しない。
`validate_contract(scope, contract)` はその後に既存 `scope.validate_contract` も呼び、
trial/root、credentials、instructions、wire、期間などの不一致を拒否する。
Store/Conversationはこの段階では未発行であり、その真正な登録との一致は既存issuer/gateの責任。

発行時刻の確定は実issuerの後続操作である。既存 `ExecutionIssuer._conditions` の
`AdmissionClock` が発行時点を認可window内に制限する。window長を24時間以下にする照合は、
その既存検査と合わせて発行から24時間を超える期限を拒否するための条件である。
今回、実clock/issuerは起動せず、日時を仮決めしない。

このhelperをissuer/bootstrap/transportから呼ぶ接続は追加していない。
将来の完全pin登録で、この比較と既存のsource pin・正規登録を結合する最小差分が必要である。
比較PASS、候補のコピー、整合的な別Projectへの編集で、正式pinやgrantにはならない。
形式・読戻し・元候補との一致はprovider上の存在・Project所属・key対応・利用資格の証明ではない。
同一ユーザーによる候補全体の整合的な書換えの真正性は候補だけでは判定できない。

## 完全pinと実API実証に残る操作

| 区分 | 状態・残条件 |
|---|---|
| A 今回固定 | 上表の非秘密条件と既存候補。正式な実認可の権限なし |
| B 別途ユーザー承認 | 実credential selection identity、Project/key対応の独立確認、実User値の取得・実digest生成・登録と照合範囲。末尾一致やmetadataだけで真正性を証明しない |
| C 発行時の確定 | 実行ユーザー、trial ID、real root、candidate authorization ID、durable grant ID、初期登録Store/Conversation、発行時刻と開始/終了日時。架空値を補完しない |
| D コード変更・独立レビュー | 承認された完全pinの限定登録・source pinとの接続、24時間制約との照合、二つのsource sealをexact trialに限定する最小有効化差分とAstra独立レビュー。新規永続先が必要なら先に相談 |
| E 実行への別途承認 | 有効real認可・real枠の一度限りの発行、実キーの取得/使用、実SDK生成、実API通算最大3送信。今回すべて禁止 |

コード変更はD、ユーザー承認はB/C/Eと対象commit・費用/容量/入力条件、承認後の実行操作は次の順序。
容量期限・exact model提供可否・Project利用資格・適用料金を再確認する。
fresh real bootstrap→正規初期登録→一度だけ発行/readback→2送信→正常AppClose→
別PIDで同じ認可をload→3送信目→4回目拒否/draft保持→本人が合成未送信draftを確認し
明示取下げ→正常AppClose/物理帰還。
[Final Activation Wiring](bounded-real-llm-final-activation-wiring.md)の既存手順を使う。
UNKNOWN、return loss、kill、cleanup失敗では停止し、再発行・枠補充・自動再送しない。

## 維持した境界と検証

`_APPROVED_SCOPE=None`、`_require_real_issuance` と `_require_real_entry` の単一 `_deny()` を維持する。
実getter、実credential digest検査、SDK/networkへの入口は専用probeで禁止callbackを置いて確認する。
実値を使うのは既存候補readerとプロセス内pinだけ。試験fixtureは新規合成IDだけ。
実キー取得・実digest生成・有効real認可/real枠発行・実SDK・実通信は0。
SDKライブラリは既存dummy資格情報＋HTTP Mockのテストでのみ使用する。

固定外部台帳にはFake登録もしない。完了した直接回帰ではテストprocessと子processの
`AUTHORITY_ROOT` だけを今回専用の隔離fixtureへ差し替え、同じ台帳/cleanup/AppCloseロジックを検証する。
固定台帳の全ファイルはread-only hash/identity比較で前後確認する。
新規fixtureの件数・残存物、command/exit/Job観測、途中ERRORと最終PASSは
`outputs/offline-identity-pin-20261022/task-report.txt` に記録する。
Python auditと許可リストから作る子環境は、native DLL全I/OのOS sandbox保証ではない。

保存owner、耐久3枠、readback、正規登録、Stop/切替、final-only Speech、cleanup責任、
AppClose barrier、persistence既定OFF、R5 `VERIFIED_RETAINED`、Recovery/Startupは変更しない。
既知の長path、Startup watchdog、native異常、旧600秒TIMEOUT、clipboard/Qt app-data、
native junction/hardlink、長文Editor性能、continuous full suiteは未解決/未検証のまま。
独立した2026-10-17開発方針原文とTrust Boundary Decision原文の出典はUNKNOWN。

Astraへの重点: 実値非表示と候補不変、readerの安全確認、pin/完全契約の比較範囲、
24時間の承認状態と容量期限、候補真正性の限界、source pin/issuerへの非接続、
実操作0、隔離台帳での2＋1/4回目draft/正常終了とclose故障時の責任保持。
