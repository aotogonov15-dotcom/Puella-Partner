# 通常GUIの初回実LLM会話 — オフライン準備と一括承認条件

2026-10-23 JST。Task: Normal GUI — First Real LLM Conversation。
推奨GPT-6.1 Sol / Very High。実行backendのModel/Effortは独立確認不能。
開始branch `codex/current-v2-bounded-real-llm-prep`、開始HEAD
`5b2815c6946a3f47ba78cdbff5aa84fdbf7859c7`。最終commitは本書を含むlocal commitを指す。
実行前にそのSHAと差分を固定し、別commitへ暗黙に追従しない。

本書はStage A/Bの記録とStage Cの**承認提案**であり、実行許可ではない。
Stage A/Bでは実SID/ACL、credential、正式登録/認可、source有効化、APIは未実行。
後続の限定metadata供給と保存先保護の追加承認は下記に区別して記録する。

## 現行コードの分類と最小差分

AGENTS、Downloadsの2026-10-17開発運用方針(4)原文、architecture、
ADR-0001/0002/0003/0006/0009、[通常Chat統合](normal-chat-llm-integration.md)、
最新Astra「Re-review fake provider visibility」を参照した。
最新レビューは開始HEADでPASS、blockingなし。既存統合を全面再審査しない。
旧Real LLM Trialの初回/継続報告は歴史的証拠のみで、今回の実証には数えない。
旧trialは通算3消費・残0、旧grant/送信枠/windowを再利用しない。

| 分類 | 根拠と扱い |
| --- | --- |
| 完成・変更不要 | 通常GUI、明示Fake、PersistentStartup、v2 immutable snapshot、exact製品observer、Registry/登録、grant、lease、保存、Stop/切替/stale隔離、final-only Speech、AppCloseと物理cleanup owner。最新独立PASSを維持。 |
| 今回必要 | 既存設定は3送信固定、専用resumeはoffscreen固定。新trialを機構全体で1送信へ制限し、source認可後だけWindows GUIを表示する選択が必要。Real選択もタイトルに明示する。 |
| 明示承認が必要 | 新しい完全source pin、実ユーザー/Project/key対応確認、実SID/ACL、User credential取得、正式登録、grant発行、限定source操作有効化、実通信。今回すべて閉鎖を維持。 |

新configurationは`normal-gui-one-send-20261023-r1`、max_requests=1。
旧configuration `approved-trial-configuration-20261021-r1`は3のまま。
scope/binding/paths/Registry復元/grant canonical parse/内外SQLite上限が一致する。
slot tableのDDLは既存のまま、新規1送信trialにはslot行を1つだけ作る。
旧3行台帳を移行・削減・補充しない。部分公開/巻戻し/不一致は拒否し、自動修復しない。
候補Projectは未認可baselineであり、新configurationも権限を発行しない。

`scripts.scoped_live_trial resume --windows-gui`は先頭のsource seal、runtime guard、
登録root、実行ユーザー照合の後だけQtの`windows`を選ぶ。既存`resume`のoffscreen既定を維持。
通常のMainWindow/ProductComposition/保存/終了を使い、別のGUI・ownerは追加しない。
`OpenAI / Real (bounded trial)`は結合済みserviceの選択表示であり、通信成功を表さない。
Fakeは従来の`Fake / Offline`。通常`--chat-provider openai`だけでは実通信を許可しない。

## オフライン検証・独立レビュー

検証は新規outputs evidenceと許可されたvisualizations配下fixtureだけで実施する。
既存Native runnerを使用し、collection/import前のSID/ACL、credential/network/SDK、
guardなしchild拒否を維持する。実SID/ACL実行の代わりにroot限定の合成privacyを使用する。
新規上限のSQLite耐久処理は隔離fixture、登録/完全pin/認可経路は明示Mockで確認する。

- `outputs/ng-first-focus-01`: 152 PASS / 1 FAIL / 14 ERROR、exit86。
  新規Mock pathsの上限伝搬不足を修正。既存の実登録型fixture/guardなしgit子processを
  要求する対象は今回のNative条件と合わず拒否されたため、適合する契約対象へ限定した。
  guard自体は変更していない。このrunは成功として扱わない。
- `outputs/ng-first-focus-02`: 197 PASS / 1 FAIL、exit1。
  新規offline発行テストのscope.rootとpaths.root不一致をissuerが正しく拒否。
  合成scopeのrootを合わせた。実コードの拒否条件は緩和していない。
- `outputs/ng-first-gui-final`: preflightは成立したが、target Pythonのbootstrap証拠/ログが
  作られる前にexit1、XMLなし。外側hostは自然帰還/physical_return=true/job_active0。
  shell出力redirectを使ったrunだが、原因は未確定。正常GUI合格には数えず証拠を保持する。
- `outputs/ng-first-gui-02`: 同じNative runner/timeout、通常stdout、新しい隔離rootで
  **46 PASS**、exit0。Windows backend/visible window。target guardはready3/finished3、
  違反0。hostは自然帰還/physical_return=true/job_active0。
  新規20ケース、既存Provider表示6、通常統合19、別PID GUI journey1を確認。
  PID22236→35732、wire履歴pair0/1/2→3/0/4、各PIDでfinal-only Fake Speech3回。
  A→B→A、stale隔離2境界、同main identity、SUCCEEDED保存、正式AppClose、
  Store/Settings/Qt/Fake worker/WAVの物理回収を確認。スクリーンショットも確認した。
- 最終の自己検証はfocus-02とgui-02の重複を除く**205ケースPASS**。
  focus-02の途中FAILを消さず、修正後の全205件を単一runしたとも扱わない。
  変更Python11ファイルのAST/hashとsource閉鎖を`ng-first-gui-02/static-final.json`へ記録。

Astra / Highを明示指定した独立agentによる重点レビューは**PASS、blocking 0**。
独立実行`outputs/ng-astra-review-02`は**19 PASS**、guard違反0、自然帰還/physical_return=true/
job_active0。初回`ng-astra-review-01`の17 PASS/2 FAILはrepository内fixtureを既存保護が拒否し、
許可されたrepository外fixtureへ移して検証した。製品保護は変更していない。
追加のGUI枯渇ケースは独立19件に含めず、静的レビューと上記自己GUI実行を区別する。

Stage C草案の独立レビューでは、完全pin成立前にsealed getterを使えない循環と、
sourceファイル復旧がimport済みPIDへ反映されない点を指摘された。
下記の独立metadata供給条件と、生存ownerのadmission閉鎖を明記し、重点再レビューで
**PASS、未解消blocking 0**。actual pin/activation差分自体のレビュー・実行承認は未実施。
Review Handoff: 製品修正要求なし。独立metadata未供給なら承認済みでも停止。
今回の文書PASSを実権限・actual pin・実API成功に読み替えない。

full suiteは未実施。旧Qt/強制GC/`0xC0000409`/AppClose/TIMEOUTの根因はUNKNOWNを維持する。
外側hostのprocess回収を正常AppCloseやUNKNOWN解消と読み替えない。

## Stage C — 一括で承認する対象

以下の全条件を一体として承認対象にする。承認前に実値を取得・推測・登録しない。
実値を未確認の欄は、承認後の指定された確認に成功した場合だけ確定する条件であり、
任意値の採用を認めない。不一致・信頼根拠不足なら登録/発行/送信へ進まず停止する。

| 対象 | 限定条件 |
| --- | --- |
| 対象コード | 本書を含む最終local commit SHA（最終報告で提示）。同SHAからの有効化は後述の2定数だけ。実際の非実行activation差分をAstraで確認してから適用。 |
| 新trial | `50b74cb4da814185ae86c749c68d6ec5`。scope/contractの`authorization_id`は既存仕様の`candidate:50b74cb4da814185ae86c749c68d6ec5`。将来の正式発行record外側の`authorization_id`は既存issuerが`real-api:50b74cb4da814185ae86c749c68d6ec5`とする。いずれも今回の新trialに固定し、旧trialとは別。 |
| 隔離root | `C:\onseiAi\PuellaPartner-NormalGui-20261023-01`。提案時に不存在を確認。承認後も不存在・canonical/non-reparse確認を必須とし、既存rootを採用しない。 |
| Store/Conversation | 同rootに既存bootstrap/Store ownerで新規Store1/Conversation1/Turn0を一度だけ正式登録。Character ID=`smoke-test`、main Conversation。生成されたexact StoreId/ConversationIdをRegistry/登録readback後にgrantへ固定。事前に架空IDを入れない。別Character/別Conversation/継続送信は承認外。 |
| Windowsユーザー | この開発環境の`aotog`を対象候補とし、承認後に独立確認したprimary tokenのSIDを完全pinへ固定。表示名/環境変数をSIDの証拠にしない。既存native getterで各phase/取得前後を同SIDへ照合。impersonation/不一致は停止。 |
| Project | 既存`Default project`の候補IDを `outputs/live-trial-local/identity-candidate.json` の固定内容で指定する。提案時SHA-256=`60BD345F48E98286EF8463E48223492963539993FC33BF9391876118095323AA`。今回内容は取得していない。承認後もhash不変・正規reader検証・独立したPlatform管理情報によるexact Project/key所属・利用権限確認を必須とする。表示名・digest・API成功だけを所属証明にしない。 |
| Credential | 同Windowsユーザーの **User scope** `HKCU\Environment\OPENAI_API_KEY`に既にある、上記Projectへ独立対応確認できたkeyだけ。新規発行、Process/Machine環境、`.env`、別keyへのfallbackは禁止。キーは既存lease内の一時メモリだけで扱い、chat/log/Git/SQLite/通常文書へ出さない。 |
| 完全source pin | 下記の独立供給条件を満たしたSID、Project ID、key識別子、値のSHA-256、上記trial/root/認可ID、新configuration、`PIN_REVISION=live-trial-offline-identity-pin-20261022-r1`、全文instructions SHA-256、全wire条件、windowを全て明示。source正本を先に固定し、candidate/Registry/CLI/envで欠落を補わない。digestはキーの同一性検査であり所属確認を代替しない。 |
| Character/入力 | 既存`TrialPaths.character()`の合成50,000文字。`CharacterProfile.build_instructions()`全文のdigestを固定。新しいGUI入力は合成短文1件（UTF-8 1,024 bytes以内）、履歴0 pair。私的会話を使わない。本文は隔離Store内だけに保存し、証拠は一致boolean/件数/usageだけ。 |
| 正式登録/認可 | initialize最大1回、issue最大1回、正式な送信枠 **1**。新しい固定authority row/directoryだけを追加。登録と発行を別phaseとし、登録後のgrant不存在/消費0、発行readbackとRegistry anchor一致を確認。旧row/grant/枠の再利用・再発行・枠補充なし。 |
| API/モデル | exact `gpt-5-mini`、`https://api.openai.com/v1/responses`、text-only stream、reasoning=`minimal`、truncation=`disabled`、store=`False`、wire output上限4,096 tokens、timeout60秒、SDK retry0、trust_env=False/redirect無効。tool・別endpoint・モデル置換なし。 |
| 容量/window | 現capacity revision=`gpt-5-mini-text-responses-20261020-r1`、有効期限`2026-11-19T00:00:00Z`、context400,000/output最大128,000/製品予約32,768を維持。実行直前に公式提供/料金/Project権限/UTCを再確認。T0=承認後に固定する試験開始UTC、not_before=T0、expires_at=min(T0+2時間,capacity期限)。延長なし、発行/送信はwindow内のみ。 |
| 費用・回数 | 実LLM送信 **通算最大1回**、計画費用上限USD1。標準単価input $0.25/output $2.00 per 1Mを前提に、入力をcontext全量400,000と過大評価しても`(400000×0.25+4096×2)/1e6=USD0.108192`、計画額USD0.11。税等・確定請求額を保証するhard capではない。単価変更でUSD1を超える見込みなら送信せず停止。 |
| Speech/Media | Fake TTS/Fake Mediaのみ。完成したcanonical final1回だけを配送し、実TTS/GPUを起動しない。 |

料金と容量は2026-10-23に[公式モデル頁](https://developers.openai.com/api/docs/models/gpt-5-mini)と
[公式料金頁](https://developers.openai.com/api/docs/pricing)を取得して確認した。
モデル頁のDeprecated表示を保持し、公開掲載を対象Projectでの利用可能性と扱わない。

### 完全pinの独立供給条件（実行前の必須入力）

現sourceのsealed native getter/credential getterは完全pin成立後の照合に使う。
これらをpin作成のために先行実行することはできない。仮SID/仮digestでsourceを開くこともしない。
ユーザー自身が独立したOS/Platformの管理根拠から確認済みのSID、exact Project/key識別子、
同じUser keyのSHA-256を、非表示のローカル経路で
`outputs/normal-gui-first-real-20261023-01/trusted-identity.local.json`へ供給することを必須とする。
ファイルに入れるのはこの4種類のmetadataだけで、raw keyや旧trialのgrant/scopeは入れない。
これは非実行の手動レビュー入力であり、自動loadや承認元にはしない。
候補Projectのhash/内容、ユーザーが確認した管理根拠との整合を照合し、
そのmetadataと今回固定条件を使った完全source差分をAstraで独立確認してから適用する。

Stage A/B終了時点ではこの入力は未供給だった。ユーザーからの独立供給がない場合、
承認があっても実行準備は停止する。agentがsealed getterを迂回する、新しい事前credential helperを
即興で追加する、旧grant/旧scopeを転用することは今回の一括承認に含まれない。
raw keyをagentが読むのは、完全pin成立後の既存registration leaseと実送信leaseだけである。

### 前回の独立証拠からの限定供給（2026-10-23追加承認）

ユーザーは前回の実LLM試験以後、Windowsログインアカウント、HKCU Userキー、
Default Project/既存キーを変更していないと明示し、前回の独立確認済み証拠を信頼元とする
4項目だけの代行転記を承認した。この限定供給は上記の本人入力に代えて使用できる。
これは新しい認可方式や自動pin loaderの追加ではない。

供給元は`outputs/first-real-llm-trial-20261023-stage-c/activation-review/01-initialize.patch`に
保存された独立観測済みliteralである。保存済みreview/hash、管理証拠と前回の各phaseの一致を確認し、
patchの適用・import・execをせず、以下の4項目だけを取り出す。
`management-evidence.private.json`/`management-proof.txt`、`observation-summary.json`、
`final-activation-review.txt`は出所を裏付ける保存証拠で、現行の認可正本にはしない。

転記先は上記の`trusted-identity.local.json`だけとし、UTF-8の非実行JSONで、
top-level項目を`windows_user_identity`、`credentials`、`credential_sha256`に限る。
`credentials`の項目は`project_id`、`key_selection_id`に限る。
値は表示せず、保存済みのSID/Project/key selection ID/credential SHA-256と完全一致を確認する。
raw key、旧trial/root/authorization ID/window/grant/送信枠、旧scope全体は転記しない。
実SID/キーの再取得、credentialの再hash化は行わない。

保存先はreparse/linkを拒否し、新しいmetadata directoryだけに保存済みSID本人/SYSTEM用の
保護DACLを作成・検査する。既存ACLを修復しない。ファイルは既存物を上書きせず排他的に作成し、
正常なflush/close後にreadback一致とGit除外・untracked非掲載を確認する。
失敗・partial publication・close不明では証拠を残して停止し、自動上書きや再作成をしない。

従来の`normal-gui-one-send:...`という認可ID表記は、contractの`candidate:...`と
正式record外側の`real-api:...`を区別していなかったため訂正する。
既存validator/issuerの挙動、認可の意味、identity/保存/終了責任は変更しない。

この追加承認はmetadata供給と条件表記の整合までである。initialize/issue、sourceの実有効化、
実APIは今回実行しない。現在のキー権限/Project利用資格/モデル提供状況は実行前に別途照合する。
metadata受領後も、今回の新trial/1枠/2時間の完全pinと非実行activation差分を改めて確認し、
適用前の独立Astraレビューを省略しない。新しいwindowはmetadata転記時には開始しない。

#### 限定供給の完了記録

開始HEAD=`ae93f5f16a64942dd7a6ece5991d6c319fa2b8b9`、同じfeature branch。
指定のprivate JSONを4項目だけで排他的に作成し、flush/close/readbackと保存証拠の完全一致を確認した。
新metadata directoryは本人/SYSTEMだけの保護DACL、fileは2 ACEの継承を確認した。
reparseなし・file link数1、Git ignored/非追跡/untracked非掲載。実識別値の通常出力はない。
実SID再取得・キー取得・credential再hashは0。旧scope/grant/window/送信枠は転記していない。

非秘密の検証記録は`outputs/normal-gui-metadata-prep-20261023-01/verification.json`と
`contract-document-verification.json`、旧証拠baselineは同directoryの
`old-evidence-file-hashes.json`。旧104ファイルと保存済み71件のhash不変を確認した。
既存contractの認可ID形式とissuer外側IDを実コードASTから照合し、製品コード変更なしを確認した。

Astra / Highによる供給後の独立読取りレビューはPASS、blocking 0。
4項目限定/原証拠一致、DACL/継承/reparse/link、Git除外、旧証拠不変、source閉鎖、
認可ID表記の整合を独立確認した。application testsは製品コード変更なしのため再実行していない。
共有7-day Usage開始50%、終了値とlocal commitは最終報告に記録する。実backend設定は独立確認不能。

判定はmetadata供給・条件表記の整合READY。現在のキー権限/Project資格/モデル状況はUNKNOWN。
source scope=None/操作集合空、新trial root/authority directoryは不存在のまま、
initialize/issue/実有効化/API送信は0。実行前照合・完全pin/activation差分の独立レビュー・
実行への明示承認を残して停止する。既知Qt/AppClose/TIMEOUT等のUNKNOWNは維持する。

### SID/ACLと書込みの最小範囲

認証native getterの`GetTokenInformation`によるprimary token SIDの読取り、
既存WindowsPrivacyのtoken/SID変換・DACL検査を、当該試験ownerに限り許可対象とする。
private recovery directoryは**新しい隔離root内**だけで既存`CreateDirectoryW`と
保護DACL（本人/SYSTEM）により作成する。ACL不整合は拒否する。
既存directoryのACL修復、`SetNamedSecurityInfo`等による変更、親/実ユーザー環境への変更は許可しない。
HKCUはKEY_QUERY_VALUEで指定値を読んで既存leaseがhandleをcloseするだけで、Registry writeはしない。

新rootには既存layoutのapp/Store/settings/characters/assets/temp/cache/wav/制御証拠を作る。
既存固定authority `C:\onseiAi\PuellaPartner-Trial-Authority`は既存排他下で新trialの
Registry行と新trial directory/予算/発行artifactだけを追加し、他row/旧trialは不変検証する。
新試験証拠は `outputs/normal-gui-first-real-20261023-01/` だけへ追加する。
保護manifest、既存candidate、旧証拠、実ユーザーDB/backup、upstream/依存/OS設定は変更しない。

### Source sealの操作順序と実行方法

非実行activation artifactを新evidenceへ作り、レビュー・hash固定後に
`app/smoke/scoped_activation.py`の`_APPROVED_SCOPE`と`_APPROVED_OPERATIONS`だけを限定変更する。
完全pinを持たない任意許可、認可関数の削除、恒久的な解除はしない。

1. 独立した完全pinを固定し、操作集合`{"initialize"}`で登録を1回だけ実施。正常帰還、
   新Store/Conversation/Turn0、grant不存在、両台帳0、登録leaseの正常releaseを確認して再閉鎖。
2. 同じpin・windowで操作集合`{"issue"}`に限り認可を1回発行。readback/anchor/両台帳0を確認して再閉鎖。
3. 同じpin・windowで操作集合`{"resume"}`に限り、既存`scoped_live_trial.main`の
   `resume --windows-gui`を専用のclean-env Python processで1回起動する。
   `-I -S -B`でrepoと既存venvのsite-packagesだけを明示し、SystemRoot/WINDIR/System32 PATHを供給。
   HOME/cache/temp/settingsは既存paths.environmentへ隔離し、Process credentialを継承しない。
   旧trial専用の`launch_scoped_trial_phase.ps1`/旧driverは呼ばない。
4. GUIの実input/sendから合成短文を1回送信。completed非空final、GUI表示、exact SUCCEEDED保存と
   本文一致、Fake Speech final-only配送、正常AppCloseと各ownerの物理帰還をそれぞれ確認する。
   送信前にCreateNewの試行markerを置き、起動や結果が不明でも再launchしない。
5. `_APPROVED_SCOPE=None`、`_APPROVED_OPERATIONS=frozenset()`へ戻し、
   有効化前source bytesとの一致・追跡差分なしを確認する。認可/消費証拠を削除しない。

各phaseの実行はsource差分の限定承認に含まれるが、今回作業中は一度も適用しない。
登録IDや実pin値は承認後の正規確認でのみ確定する。確認不能なら次phaseへ進まない。

### 失敗・UNKNOWN・TIMEOUTの停止条件

source/Registry/identity/window/料金/権限の不一致、partial artifact、COMMIT/readback UNKNOWN、
credential/handle/client release UNKNOWN、認証/容量/通信失敗、incomplete/failed/空final、
Stop/切替による失効、AppClose未完、timeout、process帰還不明で新規操作と送信を停止する。
1回分を消費または結果不明として保持し、追加送信・自動再送・再発行・再登録・期限延長をしない。
60秒は既存I/O timeoutであり全ownerが60秒で回収される保証ではない。
生存PIDの新I/Oは同じownerの既存close_admission/Stop/AppClose経路で閉じる。
sourceファイルの2定数を戻す操作は後続起動を閉鎖するもので、import済みPIDのglobalsを更新しない。
既存PIDが残る場合も同じowner/callerのadmissionを閉鎖して正常cleanupを観測し、
未帰還を明記し、UNKNOWNは再releaseせず保持する。source再閉鎖でcleanup責任を消さない。
強制quit/killを正常AppCloseと数えず、未回収ならその状態を報告して停止する。

## 保護・Git・Usage

共有7-day Usage開始40%（10080分窓）。終了値は最終報告に記録し、Task単独消費とは扱わない。
保護manifestはuntrackedのまま、SHA-256
`CB72D09DFCC8F69AD0EEBD0C559BCDE2BD473AA885E67A631B8B8CB9787F5604`。
保留branch tip=`1278bf7f7a8dd61453b483dec698794e6b3e1a09`、origin/mainとの差は想定内。
既存pytest cache2箇所の読取警告は維持する。merge/push/branch削除/force/reset/clean/stash/config変更なし。
実ユーザーDB/backup/OS環境、実TTS/GPU、Irodori-TTS/Aratako upstreamは未操作。

Stage Dは**NOT_AUTHORIZED / NOT_TESTED**。本書の条件への別途明示承認を待って停止する。
