# Current v2 — Live Trial Scoped Activation Wiring

後続の[Approved Configuration Wiring](bounded-real-llm-approved-configuration-wiring.md)で、合意済み
4,096 tokens/60秒とWindows User取得元の候補を固定した。以下は導入時点の記録であり、
「具体取得元未選択」「wire/timeout未承認」の現在状態は後続文書を適用する。実identity pin未設定・
二つのseal閉鎖・Real API Not Authorizedは継続する。

2026-10-21 JST。Astra Final Activation Readiness Audit
`outputs/fa-audit-20261021/review-report.txt` のE/Lを対象とするオフライン接続実装。
**Scoped Activation Wiring Complete / Independent Review Pending / Real API Not Authorized**。
実認可・実枠の発行、実キーの存在照会・読取り、実API、実GPU/TTSは許可しない。

## 監査4項目との対応

| 項目 | 今回の接続 | 維持した未接続箇所 |
|---|---|---|
| 限定bootstrap | `scoped_activation`と専用`scoped_live_trial`がsource固定の試験ID/rootだけを選び、`PreparedRealTrialPaths`→既存fresh Store登録を使用。登録後のStore/Conversation/Characterからexact contractを作り、既存issuerで発行、別PIDは同じ登録のloadだけを行う。共通compositionをHTTP Mock製品E2Eでも使用 | 実domainの初期化・発行・再開はsealで拒否。実root/IDは未承認 |
| 承認条件固定 | `ScopedTrialConditions`は不変の候補値。全wire fieldを要求するstrict parser、candidate identity、project/key選択、credential digest、期間、revision、形式、最大3枠を保持。real issuer/entryはsource pinと登録/台帳の両方を照合 | `_APPROVED_SCOPE=None`。ユーザー承認済み条件・費用・取得元の証跡はまだ存在しない。候補構築やJSONは承認にならない |
| 資格情報adapter | 既存`SelectedCredentialSource`の`acquire`契約に従う`ScopedCredentialAdapter`を追加。短期leaseをexact attemptへ保持した後にcallbackを一度だけ呼び、秘密値のSHA-256を承認済みdigestと照合してからSDKへ渡す | `selected_credential_source()`は無条件拒否。env/file/key-store等の具体取得元と、project/key→digestの独立した登録証拠は承認待ち |
| source seals | `_require_real_issuance`と`_require_real_entry`の無条件拒否を維持し、その先のreal処理にsource pin/条件/real paths照合を接続 | sealの有効化差分は今回含まない。将来sealだけを除去しても空のsource pinで拒否する |

`ScopedTrialConditions`は既存`ResponsesWirePlan`と`LiveAdmissionContract`を再利用する。
新しい認可service、台帳、owner、状態機械は作らない。Store/Conversation IDはfresh bootstrapの
正規登録から一度だけ得て認可へ固定し、再開で別Storeを採用しない。通常OpenAI経路は使用しない。

## 条件と資格情報の境界

source pinはCLI/INI/環境/markerから設定しない。source pinへの具体値の追加自体を、
対象commit・承認証跡を伴う別の有効化差分としてレビューする。strict parserはモデル、endpoint、
容量revision/期限、出力上限、timeout、retry、store、reasoning、truncationの欠落を拒否する。
Mockの4,096 tokens/30秒を実条件の不足値へ流用しない。現在の固定モデル/容量契約を緩めない。

candidate ID、trial ID、`real-api:<trial-id>`は別identityである。source条件の一致だけでは
発行できず、既存issuerのREGISTERED、file identity、genesis、消費0、一度限りの公開/readbackを要する。
requestはその認可とimmutable snapshotのinstructions digest、登録Store/Conversation/Characterに照合する。

credential digestは「取得した値が選択済みの値と同じ」の証拠であり、API側のproject所属を発見する
機能ではない。実取得元が独立に保証したproject/keyとdigestの対応をユーザーが承認する必要がある。
自己申告のmetadataだけで所属を証明しない。今回のdigestは合成値のみ。実値の登録・照会・検証は0。
具体取得元は未選択であり、そのadapterと承認済み値のenrollmentは追加コード/承認待ちである。

callbackの前にexact leaseをtransport attemptへ保持する。取得失敗/不一致はSDK生成前に拒否し、
再取得しない。SDK/HTTP closeが未確認なら元のattempt/lease/spendを保持し、新規送信を拒否する。
callback内部で確保した独自資源の責任や秘密の寿命も、具体取得元の選定時に確認する。
文字列の参照解放はzeroizationの保証ではない。秘密をINI/Store/認可記録/ログへ保存しない。

## 不変条件と検証範囲

既存registry→external→root排他、耐久最大3枠、別PID、readback、root巻戻し検出、予算0の
正規Store照合、UNKNOWN/return loss/kill後のrefund・再発行・自動再送禁止を維持する。
exact cleanupとadapter→`persistence.execution`→AppClose barrierは変更しない。
v1/v2、R5 VERIFIED_RETAINED、Recovery、既定persistence OFF、terminal保存、final-only Speechは無変更。

参照したTrust Boundary Decisionの保存済み境界は
[Trial](bounded-real-llm-trial-preparation.md)の「保証は未変更Launcher…」と
[Execution](bounded-real-llm-live-execution-preparation.md)のchecksum/同一ユーザー権限の記述。
独立した同名原文と2026-10-17最新版開発方針原文はrepository/添付から特定できず出典UNKNOWN。
任意Python source/private method置換、全媒体の整合した改変へのsandbox保証を追加しない。

今回の分割runは`outputs/scoped-activation-20261021/`に保存する。各directoryの`command.json`、
`events.jsonl`、`result.xml`、`run.log`、`exit.json`、`host.json`、`host-events.json`、`stacks.txt`で、
exact argv、最終node/phase、summary、process exit、Windows Jobのroot/子孫帰還を区別する。
180秒のrun上限と25秒間隔のstack採取を使い、600秒runの単なる延長は行わない。
実通信のないHTTP Mock SDK生成と、禁止対象の実client生成を区別する。

自己検証は重複除外**77 unique PASS**、全選択run exit 0。`scope-final`16、`execution`16、
`cleanup-resources`11、`cleanup-barrier`10、`root-store`11、`uncertainty`9、`final-entry`5表示から
重複1件を除く。新規TIMEOUT/最終FAIL/ERROR/SKIPは0。旧runの132表示は加算していない。
Windows Jobは各完了runでphysical return確認、active process 0、host/observation error 0。
正規製品の正常AppClose/worker帰還は、外側Jobとは別に2+1送信probeでも確認した。

新規source/launcher/条件/lease検証は18 unique node。callback中の同期releaseで秘密値を
復活させないこと、callback中のStop/AppCloseによるSDK生成拒否も含む。
最終2+1 probeはPID 2068→22192、同じStore/Conversation、履歴0/1→2、lease/client解放2→1、
4回目のdraft保持、completed finalのみのSpeech、Stop/正常AppClose/物理帰還を確認した。
無認可probeは別PID 39524でcredential/client/HTTP entry 0、既受理terminalと次draftを保持した。

有効実認可・実枠発行、実資格情報アクセス、実client、実通信は0。共通Mock SDKは別扱い。
source sealのASTと空pin、denial assertion、全追加PREPARINGのoffline-fake/falseを照合した。
追加したPython audit記録ではsocket/.env試行0、`winreg.OpenKey`8試行をアクセス前に拒否。
対象keyは記録しておらずUNKNOWNで、実credential取得元の選択・アクセスの証拠ではない。
Python guardはnative DLL全I/Oを監査するOS sandboxではない。

初回`scope-1`はテスト用Conversation ID形式誤り1 FAIL、外部Fake fixtureへのsandbox書込み拒否
1 ERROR、4 PASS。ID修正と許可済みFake領域への実行権限で再検証し、元ログは保持した。
外部保護比較の初回falseはtuple/list比較の診断コード誤り。保存済みJSON同士の独立照合で既存行差分0、
型を揃えた比較でも全既存行・file identity/size/SHA-256不変を確認し、初回判定も別fileへ保持した。

外部台帳は開始1,864行/11,095 files（registry込み）、終了1,939行/11,590 files。
新規75 Fake行/495 filesだけを追加し、既存1,864行・11,094非registry filesとregistry identityは不変。
保護manifestのhashとuntracked状態、保留branch tip、main/origin-main/remoteは維持する。
local commit完全SHA・終了Git/UsageはTask最終報告とignored検証報告へ記録する。

既知の長fixture pathでのFAIL/teardown ERROR、Startup watchdog UNKNOWN、過去native異常、
旧600秒TIMEOUTと停止時phase UNKNOWNは未解決。旧132件の成功表示を今回の完了PASSへ足さない。
短pathの成功は長pathの根因解明を意味しない。無変更の独立監査済み全範囲は再実行しない。

## 実APIへ進む前に残るもの

**追加コード変更:** 具体取得元のadapterと独立したidentity enrollment、承認された全条件の
source pin、2つのsealの限定有効化差分。その最終差分をオフライン回帰・独立レビューする。
現在の専用entryの`initialize`/`issue`/`resume`はいずれも拒否される。

**ユーザー承認:** exact model/容量/出力上限/timeout/期間、費用上限、root/試験・認可identity、
project/key/取得元/保存と解放責任、対象commit、有効な実認可発行・実キー使用・実通信・通算3送信。
実model提供とproject資格はUNKNOWNのままで、公開掲載やMock成功から実資格を推測しない。

**承認後の実行時操作:** Git/台帳/期限/保護対象を確認し、新規real domainを一度だけbootstrap。
正規登録のexact identityを確認して認可を一度だけ発行/readback。2送信→terminal保存と全owner正常
AppClose→別PIDで同じ登録/消費2件をload→3送信目→4回目拒否とdraft保持/終了を記録する。
不明時は停止し、root作り直し・再発行・自動再送・枠返却をしない。
