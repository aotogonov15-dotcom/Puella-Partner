# Current v2 — Live Trial Scoped Activation Prepared

2026-10-22 JST。開始commit `049cf3fcebc43db5dc5d30d5844876029c15623c`。
**Scoped Activation Prepared / Independent Review Pending / Real API Not Authorized**。
許可はオフラインの最小接続・Fake/Mock検証・文書・local commitまで。
実identity登録、実認可発行、二つのsource seal解除は行わない。

## 実装前分類と接続

| 分類 | 実コードに基づく判断 |
|---|---|
| A 変更不要 | immutable wire/configuration、strict scope/contract、Windows User adapter/digest、issuer/bootstrap、正規Store登録、外部耐久3枠、attempt/lease cleanup、Stop/AppClose |
| B 未接続 | `require_scoped_conditions` は合意済み設定を比較するが、独立PASSの `OfflineIdentityPin` が検査するProject候補・条件revision・最大24時間を検査しない |
| C 今回 | 完全source scopeの型検査後、固定repositoryの既存安全readerと `OfflineIdentityPin.validate_scope` を呼ぶ。候補取得/比較失敗は値・例外chainを出さず `NOT_AUTHORIZED`。同じ既存contract/paths検査に適用 |
| D 別途承認 | 実credential selection/digest、実行ユーザー、trial/root/認可/登録Store/Conversation/window、実identity登録方式、対象commit、二つのseal限定解除、実発行/real枠/実キー/SDK/実通信 |

`_APPROVED_SCOPE=None` を維持する。None、candidate、辞書、不完全pinはreader呼出し前に拒否。
完全source scopeが独立して存在する場合だけ次を検査する。

1. `read_offline_pin(Path(__file__).resolve().parents[2])` → `read_candidate`。
   CLI/INI/env/引数で場所を選べない。既存root/ignore/非tracked、path種別、reparse/symlink/
   hardlink、canonical bytes/schema/全field検査を再利用する。
2. 既存 `validate_scope` がProject・合意済み設定・条件revision
   `live-trial-offline-identity-pin-20261022-r1`・最大24時間を照合する。
   容量revision `gpt-5-mini-text-responses-20261020-r1`、期限
   `2026-11-19T00:00:00Z`（09:00 JST）を延長しない。
3. `require_scoped_contract` がimmutable requestとsource scopeを比較する。
   正規Store/Conversation登録・grant・消費/readbackは既存issuer/gateが検査する。

candidateは追加の拒否条件で、source scopeを作成・更新・承認しない。
候補が欠落/変更されれば将来の完全scopeも拒否する。候補だけの整合的差替えは元scopeと不一致。
credential identity/digest、trial、認可ID、root、期間を候補やMock値で補完しない。
同一ユーザーによるsourceと全媒体の整合的改変へのOS sandbox保証は追加しない。
readerの同期Git検査は既存worker/構築側の照合で使い、UI preflightには追加しない。

## 二つの遮断と既存契約

| 既存入口 | 順序 |
|---|---|
| bootstrap / real authority begin | issuance seal → source scope/候補比較 → 正規初期登録 |
| real issue | issuance seal → scope/contract比較 → 登録/時計/未発行/枠 → 一度だけ耐久発行/readback |
| resume / real load / real reserve | entry seal → scope/contract/paths比較 → 既存grant/登録/耐久枠 |
| credential / SDK | entry seal → exact grant/request/取得元 → 耐久消費/readback → 所有済みlease → User getter/digest → 所有済みHTTP/SDK → fresh entry再確認 |

`live_execution._require_real_issuance` と `_require_real_entry` は今回も単一 `_deny()`。
一致する合成source scopeでも通過できない。Fake/Mock、candidate、CLI、INI、envだけで昇格しない。
通常OpenAIChatServiceを限定trialの認可代替にしない。その通常機能全体を3枠で封鎖する変更ではない。

exact `gpt-5-mini`、Responses endpoint、text-only/minimal、truncation disabled、store false、retry0、
wire4096、I/O timeout60秒、合成50,000文字、headerを含むinstructions全文digest、通算3、
同一Store/Conversation、2送信→正常AppClose→別PIDの3送信目、Fake TTS/Mediaを維持する。
USD1は計画目標、60秒はI/O timeoutで、請求上限・stream全体deadlineではない。
既存台帳・cleanup ownership・保存・Stop/AppClose、persistence既定OFF、R5 VERIFIED_RETAINED、
Recovery/Startupは変更しない。constructor/close/release不明はexact attempt/lease/消費を保持する。

## 未登録identityと後続作業

実Project IDは既存ignored候補だけにあり、tracked source/文書/logへ転記しない。
Default project表示名、Project ID、credential selection ID、秘密値、credential SHA-256は別物。
候補検査やdigest一致はProject所属・資格情報の有効性・利用権限の証明ではない。
実credential identity/digest、実trial/認可/root/Store/windowは未設定/未発行。期間は開始しない。

後続の最小credential操作は、Project/key対応を独立確認し、明示承認された実行ユーザーの
HKCU EnvironmentのOPENAI_API_KEYのREG_SZ値だけを既存adapterで取得すること。
Process/Machine/.env fallback、prefix/末尾/長さの表示、秘密値の保存は認めない。
実digest生成・照合・登録は別途承認を必要とし、既存root contract/固定台帳のscoped_conditionsと
認可artifactへ入る非秘密metadataの保存範囲も承認に明記する。キー本文は所有lease/SDKのメモリ内だけ。
Python/SDK内部copyのzeroization保証はない。今回はDummy一致/不一致/欠落のみ検証する。

tracked sourceへ実Project/digestを埋め込まず完全scopeを供給する具体的登録方式は未承認。
新しいpin file、env switch、enrollment command、Fake値の正式登録で回避しない。
新規永続先や権限境界変更が必要なら、その変更前に相談する。

| 区分 | 実API試験までの残作業 |
|---|---|
| コード変更 | 承認されたidentity登録方式とexact trial/Project/credential/root/条件/期限だけの二つのseal差分を具体化する。別PIDで同じscope/grantをloadするoffline検証とAstra独立レビューを完了する |
| ユーザー承認 | identityと取得/保存範囲、正規Store/Conversation、開始/終了日時、対象commit/差分、入力/容量/費用、有効real発行/real枠、実User値取得/使用、SDK/通信、通算最大3送信 |
| 承認後操作 | exact commit/tree・保護対象・容量/提供可否/利用資格/料金を再確認 → fresh bootstrap/正規登録 → 一度発行/readback → 2送信 → 正常AppClose/物理帰還 → 別PIDの同じgrantをload → 3送信目 → 4回目拒否/draft保持 → 担当者による合成draft明示取下げ → 正常AppClose/全owner帰還 |

将来の承認はレビュー済み対象commitとexact identity/条件/期限に限定し、dirty treeや別commitへ
持ち越さない。今回commit承認用の別権限オブジェクトや一般署名基盤は追加しない。
期限は発行から24時間後と容量期限の早い方以内。既存AdmissionClockのwindow内発行と
今回接続したwindow長検査を併用する。UNKNOWN/return loss/kill/cleanup不明では停止し、
再発行・枠補充・自動再送しない。

## 検証と独立レビュー

隔離SQLite/INI、新規Fake専用台帳、合成identity、Dummy、SDK/HTTP Mockだけを使用する。
実キーの存在/値/長さ/末尾/digest、実HKCU、実SDK client/network、GPU/TTSは0を維持する。
固定外部台帳と実candidateはread-only前後比較。Python auditはnative Qt/DLL全I/OのOS sandboxではない。
runのcommand/summary/exit/Job/child出力、途中FAILと修正後PASS、fixture件数は
`outputs/scoped-activation-prepared-20261022/task-report.txt` に記録する。

Astra重点: scope不在時のreader0、safe reader限定、Project/設定/revision/24時間の正式検査への接続、
例外非露出、seal不変、合成完全pinでも実発行/credential/SDK0、台帳/cleanup/AppClose不変。
自己検証は独立レビューを代替しない。長path、Startup watchdog、過去native異常、旧600秒TIMEOUT、
clipboard、Qt app-data、native junction/hardlink、Editor性能、continuous full suiteはUNKNOWNを維持。
2026-10-17開発方針・Trust Boundary Decisionの独立原文も出典UNKNOWN。
