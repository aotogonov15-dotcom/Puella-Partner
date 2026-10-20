# Long Character Prompt v2 — 実装報告

日付: 2026-10-20。状態: **Implementation Complete / Independent Review Pending**。

統合gateの後続診断は [Integration Gate Diagnostics](long-character-prompt-v2-integration-gate.md) を参照。
P2のverifier注入テストは修正したが、既存Recovery後のStartup再入場不具合とnative原因UNKNOWNによりmain統合は保留。

## Retained Backup & File-Session Safety（2026-10-20）

状態: **Implementation Complete / Independent Review Pending**。main統合判定ではない。
本節の正式保管契約は後段の初回実装・P1/P2是正時の自動cleanup説明を置き換える。

- Task: Long Character Prompt v2 — Retained Backup & File-Session Safety。
- 推奨: GPT-6.1 Sol / Very High。正確な実行Model／Effortは取得できず、一致確認不可。
- branch: `codex/long-character-prompt-v2`。
- 開始HEAD: `736dd0f8a8529e46ca3350de8034ec293ef6e9fd`。
  local commitの完全SHAと最終Usageはチャット最終報告に記録する。
- 共有7-day Usage: Start 38% → commit前41%。最終取得値はチャット終了報告に記録する。共有枠の変動をTask単独の消費量と断定しない。
- 実在AGENTS.md、architecture、ADR-0007/0008/0009、現v2契約・実装報告、保存済み独立probeを参照。
  チャット「修正 cleanup 競合と session 応答喪失」「再レビュー F1・F2・F3」、
  「再評価するR5 cleanup安全契約」「R5安全な会話再開方式を評価」の結論も照合した。
  別ファイルとしての「最新版開発方針」は特定できず、現在のAGENTS.mdを適用した。

### 実装と証拠

`VERIFIED_RETAINED`を新しい終端状態とし、元のexact backup pathで正式保管する。
source→backup→target→close/reopen targetの全cell・型・rowid/PK・ID・本文・履歴・digest証明、
COMMIT UNKNOWN照合、旧phase別再開条件を維持する。retention recordはbody-freeで、責任主体、
policy、store/maintenance ID、source/target schema、program/checksum、全値digest、reopen確認、
canonical backup path、identity、size、SHA-256、chain anchorを耐久publication/readbackする。
`cleanup_plan`/`cleanup_backup`は旧exact requestの互換fieldとして残すが、処分権限を与えない。

正常系・異常系・旧phase・再起動・return loss・AppCloseのR5 backup破壊経路を削除した。
BACKUP_READY登録後は読取・検証だけで、登録物をunlink/rename/truncate/上書きしない。
将来処分、TTL/quota処分、Emergency Recoveryの30日pruneへの混入、restore/downgradeはない。
`COMPLETE`は旧cleanup完了の意味を維持し、今回のコードでは生成しない。歴史的COMPLETEの
証拠だけではF2以前の削除の正当性を保証できないため、自動READYを拒否する。

DBのschema_migrations.maintenance_idから必須保管物を要求する。逆方向にもstore ID、schema、
migration checksum、maintenance ID、primary/backup identityを照合する。fresh v2のNULLと厳密に
区別し、directory全体欠落・最新manifest欠落・partial・別identity・改変・未知artifactを拒否する。
不正な最新記録を旧世代で置き換えない。移行後の通常Turn追加やrenameへ移行時の全体digest一致を
恒久要求しない。同一Conversationを新PIDで継続しても元backupのidentity/bytesを保持する。

Startup、Store再open、Binding/再Binding、send前、既存保存のbinding境界、明示再確認で検証する。
sendは既存file worker・共通排他で最新Recovery certificateと保管物を確認し、exact Input受理まで
順序付ける。Store境界は元connectionでmigration bindingを確認する。新DB ownerは作らない。
検知済み異常をsession内でlatchし、新規send/create/rename/Settings/Bindingを閉じる。
既存selectionとexact requestを失効させず、terminal保存・限定retry・Stop・AppCloseを継続する。
確定COMMITを未保存やUNKNOWNへ戻さない。外部異常を理由にbackupへ自動restoreしない。

保管検証以外にもschema/domain、Recovery解消、単独Storage owner、activation、履歴読込、
AppClose未開始の従来条件を必要とする。R5後のStartupは新Settingsを読み直して通常のtitle/entry
経路へ戻す。旧失敗起動の_entry_pendingを残して会話再開できなくなる問題を専用E2Eで検出し修正した。
v2 renameで必要な凍結title trim定数のalias不足も同E2Eで検出・補完した。v1定数/DDLは変更しない。

F4はoperationのcanonical結果/例外とFuture通知を分離した。受付・queue・終了を同一Conditionで
順序付け、worker異常時はactive/pendingを回収し、終了済み投入・同期自己待機を拒否する。
outer queueのpublication return lossも受理事実を照合する。副作用を自動再実行しない。
元file workerのnative帰還を直接観測し、completion通知喪失でStoreを滞留させない。
最後のreply後のmutex解放失敗もcanonical failureとしてStoreへ返す。GUIの通知frameと
Store/Settings/file worker/executorの物理責任は既存AppClose barrierで回収する。

保管状態メニュー/status barに検証済み・保存先・容量・障害状態を示し、既存file workerによる
明示再確認を設けた。既知障害の同session自動解除は行わない。

変更ファイル（20件）:

- source: `app/services/conversation_binding.py`, `conversation_schema_v2.py`, `conversation_store.py`,
  `emergency_backup.py`, `persistent_startup.py`, `product_persistence.py`, `schema_maintenance.py`, `turn_persistence.py`。
- test/probe: `tests/retained_backup_exec_probe.py`, `test_retained_backup.py`, `test_file_session_safety.py`,
  `test_conversation_binding.py`, `test_input_admission.py`, `test_long_character_v2.py`,
  `test_long_character_v2_corrections.py`, `test_turn_persistence.py`。
- docs: `docs/architecture.md`, `docs/decisions/0009-long-character-prompt-v2.md`,
  `docs/long-character-prompt-v2.md`, `docs/long-character-prompt-v2-implementation.md`。

### 実行した検証

今回のログはignored `outputs/long-character-v2/retained-20261020/`。以下は実行別で重複を含む。
fixture、SQLite、INI、backup、Fake provider/Speechだけを使用した。実ユーザーSQLite/HKCU/
LOCALAPPDATA、実API/GPU/TTS/checkpoint、依存、ACL、既存cache・ログ・backupは変更しない。

| 実行 | 今回の結果・ログ |
|---|---|
| F4修正前の保存済み独立probe | 1 FAIL。次replyの滞留とInvalidStateErrorを再現。`f4-before.log` |
| 最終focused・R5・保管・F4・長文Speech・別PID E2E | **177 PASS / 2 SKIP、exit 0**。`24-product-focused-final.log`。hardlink作成WinError 5とjunction作成不可の2 SKIPを含む |
| Store / initial / terminal / Binding最終 | **394 PASS / 2 SKIP / 1 deselected、exit 0**。`25-storage-binding-final.log`。deselectedは実行済み既知Qt layout FAILだけ。junction 2 SKIP |
| core / execution / shutdown / InputClose | `16-core-execution.log`: 1163 PASS / 36 FAIL。36件は実行開始時のFake guard旧signatureによるもの。fixture更新後に該当全件を含むInputClose全37件がPASS（`22-input-close-final.log`、exit 0）。core通算のfull再実行成功とは報告しない |
| Startup / AppClose / Settings lifetime / Product / rename / Service / Worker | **302 PASS、exit 0**。`17-startup-close-ui.log`。この実行にteardown ERROR/native異常なし |
| Binding / Input / read history修正・保管破壊ゼロ・pending AppClose補足 | **139 PASS、exit 0**。`18-binding-history.log` |
| F4 completion通知喪失・mutex解放失敗・実AppClose | **15 PASS、exit 0**。`21-f4-physical-final.log`。保存済み独立probeを含む。最終focusedにも包含 |
| 元の最後のstat直後の別PID3反例と破壊ゼロ | **5 PASS、exit 0**。`20-last-stat-new-probes.log`。未知artifact追加、同内容別identity差替え、内容改変を注入。外部PID自身の変更後bytesは元のままと主張しない |
| Recovery関連 | **123 PASS / 9 FAIL、exit 1**。`13-recovery-regression.log`。既存画面再開8 FAILとhardlink作成WinError 5 |
| 開始HEADの限定baseline照合 | Git archiveの独立sourceで同じRecovery 9件＋Qt layout 1件がすべてFAIL、uncommitted history 1件はPASS。**10 FAIL / 1 PASS**、`23-baseline-existing-failures.log`。今回の新規失敗とは区別する |

最終の別PID Qt E2Eは、同じmain/subのv1履歴・IDを保持して製品入口からR5を実行し、50,000文字の
instructions全文一致、v2 Turn追加、title rename、正常AppClose、別PIDで同じsubへの追加とmain/sub履歴分離を
確認した。旧Turnの全列は完全一致、保管backupのidentityとSHA-256も両PIDで同一である。
`11-retained-pid-e2e.log`単独1 PASSと最終focused内で再確認した。Store/Settings/file worker/
executor/callbackのphysical return、native破棄もassertする。fresh v2の通常READYとv1限定Recoveryは既存focusedで維持した。

5,058,560 bytesの合成backupで、移行約2.47秒、保管再検証5回が約61–74 msだった。
全cell証明の再実行を禁止するprobe下で測定した。実product file workerでの再走査全体は約557 ms、
GUI 2 ms heartbeatは79回、最大間隔8.5 ms。長文別PID E2Eのheartbeat最大間隔は約13 / 68 ms。
このfixture/環境の観測であり、実データ量や長文Editor全体の性能保証ではない。I/OはGUIで待たず、
毎sendのmigration全cell証明を追加していない。保管物SHA-256の検証はbackup容量に比例する。

中間実行の失敗は削除しない。`01-focused.log`はclose/reopen間のNone connection検査と旧COMPLETE期待を
含み、`02-focused.log`で105 PASS。`03-retention-f4.log`のterminal gate問題とテスト送信signal引数誤りは
修正し、`05-terminal-send.log`で4 PASS。`08`/`09`は移行後entry gate待ちtimeout、`10`はv2 title定数不足を
検出し、製品を修正して`11`と最終focusedでPASS。`12`のStop期待値誤りは既存CANCELLED契約へテストを訂正した。
`15`の23 Fake signature FAILと余計なhistory binding検査の回帰はfixture/実装を修正し、`18`/`25`で確認した。
`07-related-regression.log`はこれらの中間状態で約91%まで実行後に診断用Ctrl-Cで中断したため、
最終件数・continuous suite成功・正常AppCloseの証拠にはしない。native資源の正常帰還は最終fixture/E2Eで別に検証する。
最初のbaseline harness `19`のmissing basetemp parent ERRORも残し、専用親directoryを作った`23`で再実行した。
AST parse（変更sourceと新test/probeの11ファイル）と`git diff --check`もPASS。


既存8 Recovery画面FAIL、Startup draft解消待ちtimeout、teardown ERROR、過去のnative終了異常
`0xC0000409`/`0xC0000005`の根因は未解決であり、後続PASSで取り消さない。clipboard、Qt app-data
layout、junction/hardlink権限制約、watchdogの不安定性、長文Editor性能、continuous full suite未確認も継続する。
今回の最終検証で観測した問題と過去保存ログは上表で区別する。無関係な大規模Qt/native調査は行わない。

### 保証範囲・Git・Review Handoff

アプリ自身のR5 backup破壊を禁止し、外部変更を定義された境界で検知した後の新規admissionを閉じる。
検証直後から次の境界までの外部変更未検出は承認された残余リスクであり、受理ゼロは保証しない。
同権限による証拠一式の整合した改ざん、特権操作、媒体故障、電源断後の完全保全は対象外である。
checksum chainを認証と扱わない。保管物は移行前資料であり、追加後の最新会話backupではない。

main/origin/mainは`5ab242a27214440178569320a778a1e2c4e5f055`、保留branch tipは
`1278bf7f7a8dd61453b483dec698794e6b3e1a09`を保持する。originのfetch/push identityは指定Puellaのみ。
実remote mainは今回のls-remoteが通信エラーで確認できず、local origin/mainと区別する。
保護manifestはuntrackedでSHA-256
`CB72D09DFCC8F69AD0EEBD0C559BCDE2BD473AA885E67A631B8B8CB9787F5604`を維持する。
開始/終了のverify、diff/status、local commitを実施し、merge/push/branch削除は行わない。

Astraへの重点申し送り: DB→必須保管物の逆向き照合、最新chainと歴史的COMPLETEの扱い、
保管publicationの前後と最後のstat直後の別PID3反例、検知後の新規gateと既受理terminal/Stopの分離、
file-sessionの返信/終了通知return loss・mutex解放失敗・enqueue対終了、Startup title/Settings再読込、
新PID main/sub継続、AppClose全worker/callback物理帰還を実コードと独立probeで確認してほしい。
既存Recovery/native異常とSKIPは別途追跡し、本報告をmain統合承認に使わない。


## P1/P2 Correction（2026-10-20）

最新状態: **Correction Complete / Independent Re-Review Pending**。
以下は初回実装とAstra独立レビュー後の是正であり、後段の初回報告を置き換えずに追記する。

- Task: Long Character Prompt v2 — P1/P2 Correction。
- 推奨 Model／Effort: GPT-6.1 Sol / Very High。実際の正確な設定は取得できず、一致確認不可。
- 共有7-day Usage: Start 25% → local commit前26%。最終確認はチャット終了報告に記録する。
  共有枠の差分をTask単独の消費量とは断定しない。
- branch: `codex/long-character-prompt-v2`。
  開始HEADは `f5f215d20abbd52afb3a4586d9e4f43f0337b7e1`。修正commitの完全SHAはチャット終了報告に記録する。
- main／origin/main／実remote mainは `5ab242a27214440178569320a778a1e2c4e5f055`。
  remote URL、保護manifest、保留branchは指定値を維持。merge／push／branch削除なし。

| Finding | 修正前の独立probe | 是正・修正後 |
|---|---|---|
| F1 | 未解決draftを残してschema 2へ移行しFAIL | Recovery readinessとlive／held／editor／file通知責任を別々に確認。同期再入を拒否し、source物理帰還後と最新file inventoryでも再確認。共通排他を保持して移行へ進む。PASS |
| F2 | owner確認後に未知artifactを追加するとbackup削除でFAIL | 同じfile worker・共通排他内で削除直前のinventory／耐久plan／request／権限／primary・backup identity／checksumを確認。未知artifact時はunlink呼出し0回、元backupのbytes完全一致。PASS |
| F3 | 直前から1秒逆行と、期限到達後の1秒逆行の2probeがFAIL | 直前のwall／monotonic観測を追跡し、小さな逆行と期限切れをlatch。失敗した再確認も異常観測を消さない。正常な明示再確認だけで再検証。2probeともPASS |

SQLとconnectionは従来のStore QThreadが所有する。既存serial file workerの一つのjobが共通排他を
保持してfile操作を処理し、Store Futureを待つ循環を作らない。新規owner／終了機構／削除権限は追加しない。
v1限定Recoveryの完了はUPGRADE_REQUIREDとして通知・物理責任を回収し、通常READYを開かず、別の明示upgradeを待つ。
通常Startup／inspection-onlyの自動migration、保存既定OFF、explicit `--persistent`は変更しない。
期限切れの拒否は新規送信に適用し、捕捉済みModelCapacity、歴史的Recovery、terminal保存、exact Stop、AppCloseを維持する。

検証ログは ignored `outputs/long-character-v2/correction-20261020/`。件数には重複がある。

| 実行 | 結果・証拠 |
|---|---|
| 保存済みAstra probe、修正前 | 4 FAIL／9 PASS、exit 1。`01-before-probes.log` |
| 最終focused／独立probe／R5 fault | 117 PASS、exit 0。`12-final-focused.log`。10 phaseの再開、COMMIT UNKNOWN、別PIDでのSQL再実行ゼロ、v1／v2混在、全cell比較、PENDING／hot journal拒否、v1 Recovery→明示upgrade、cleanup競合、mutex／通知return loss、clock境界を含む |
| Recovery関連回帰 | 256 PASS／9 FAIL、exit 1。`07-recovery-regression.log`。8件は既存Astraレビューと同じ画面再開FAIL。追加1件はhardlink作成自体のWinError 5 |
| Store／core／Input／Startup／通常Service・Worker・Speech／AppClose／長文別PID | 1,786 PASS／22 FAIL／2 SKIP／1 teardown ERROR。`08-related-e2e.log`。終了コード `-1073740791`（`0xC0000409`）も保持 |
| 上記FAILの限定base比較 | 開始HEADをGit archiveした独立sourceで、coreの20 subprocessケース＋Startup待機1件は21 PASS、exit 0。`13-base-targeted.log`。現在sourceは同21件＋通常Speech11件で32 PASS、exit 0。`14-current-targeted.log` |
| 最終の別PID Fake E2E | 2 PASS、exit 0。`15-isolated-e2e-final.log`。日本語50,000文字の通常／永続計4PIDの全文一致・Character／main/sub分離・正常AppCloseと、別3PIDでのCOMMIT return loss→再SQLゼロ→COMPLETE後Startupを確認 |

広い回帰の20 subprocess FAILは既定sandbox TEMPの作成／cleanup権限に起因し、追加の限定実行は新規Task専用
TEMP／TMPを明示した。ACL／venv／依存環境／既存cacheは変更しない。Qt app-data layoutの1 FAILとjunctionの
2 SKIPも継続。Startup待機FAIL／teardown ERRORは限定base・現在sourceで再現せず、元FAILを取り消さない。
`0xC0000409`の根因・差分との因果はUNKNOWN。既存レビューの`0xC0000005`とは別の観測として残す。
確認できたprocess一覧でPythonの残留は見られなかったが、全native異常の解消証明とは扱わない。
Qt fixtureと別PID probeは通常AppClose・owner thread破棄・Store／Settings／file workerの物理帰還をassertする。

是正中の初回追加テストでは長すぎるfixture pathによる誤判定と、自分のactive journalを未知artifact扱いする
誤りがあり、`04-corrections.log`に保持した。専用の短い新規rootを使い、transaction中のCOMMIT前はRecoveryを
再照合し、owned journalの再discoveryはsettlement後に行う。assertion／timeoutを緩和していない。
既存ログは保持。実API／GPU／実TTS／実ユーザーDB upgrade／既存backupの処分は実行しない。
clipboard、watchdog、長文Editor性能、continuous full suite未確認は継続管理する。

今回の変更ファイルは以下の8件。

- `app/models/model_capacity.py`
- `app/services/conversation_store.py`
- `app/services/emergency_backup.py`
- `app/services/product_persistence.py`
- `app/services/schema_maintenance.py`
- `tests/test_long_character_v2_corrections.py`
- `docs/long-character-prompt-v2.md`
- `docs/long-character-prompt-v2-implementation.md`

再レビューへの申し送り: F1のcached readinessと完全な最新inventoryの区別、同期再入／通知遅延／return loss、
共通mutexを保持したStore SQLとfile workerの非循環、v1 Recoveryのupgrade待ち、F2のowner確認後・削除前注入での
削除0回とbackup完全保持、元durable planによるcleanup crash再開、F3の失敗再確認によるlatch巻戻し防止を重点確認する。
既存8 Recovery FAIL、hardlink／Qt環境制約、広い回帰のStartup／native異常は独立に追跡し、main統合は行わない。

## A–C: 実行と Git

- Task: Long Character Prompt v2 — Implementation。
- 推奨 Model／Effort: GPT-6.1 Sol / Very High。実際の正確な設定は取得できず、一致確認不可。
- 共有7-day Usage: Start 11% → 実装commit前15% → 終了確認16%。共有枠の表示であり差分を Task 単独の消費量とは断定しない。
- branch: `codex/long-character-prompt-v2`。実装commitは `96dc09fef6fd483fd66da78eb649ff2bd18a3e17`。報告確定後の最終local commit SHAはチャット最終報告に記録する。
- 開始 HEAD／main／origin/main: `5ab242a27214440178569320a778a1e2c4e5f055`。
- 開始時の実 remote 確認は sandbox 通信エラー。終了前の read-only `ls-remote` では上記 main SHA を確認。
- merge／push／branch 削除なし。終了時のtracked diff／staged diffは空、untrackedは保護manifestのみ。verifyはorigin/mainとfeature HEADの意図した差によるWARNINGだけで、他の不一致なし。

## D–H: 実装結果

| 対象 | 結果 |
|---|---|
| 全文と容量 | 10,000／30,000／50,000文字の ASCII・日本語・非BMP・結合文字・CRLF・NBSP 等を保持。instructions 262,144 bytes、user 16,384 bytes、Context 327,680 units の境界を確認 |
| v1 凍結 | v1 builder／canonical／digest、DDL／checksum／domain、旧 initial command の source は無変更。v1 golden 回帰 PASS |
| v2 | 新規 Turn は短文も v2。元 initial transaction の履歴／seq から一度だけ snapshot を確定。既存 ID・旧行・rowid・NULL・digest を保持した混在履歴の継続を確認 |
| schema | 独立 v2 DDL／検証器、fresh v2／upgrade v2、旧 verifier の v2 拒否。通常 Startup／inspection に自動 upgrade はない |
| Recovery | 未upgrade v1の元v1 commandへの限定terminal保存を維持。モデルclock latch中でも保存可。復旧後はUPGRADE_REQUIRED、別の明示maintenanceまで通常READYを禁止 |
| R5 | 全耐久phase、SQL前／COMMIT前後／return loss／実SQLite COMMIT UNKNOWN、close/reopen、cleanup途中、別PID再開、COMPLETE後の追加を確認。確定COMMIT証拠とsourceの矛盾では再SQL禁止 |
| 全値比較 | 全table・列位置／宣言情報・rowid／PK・SQLite型・NULL・TEXT/BLOB bytes。旧migration全記録も比較。同byte長改変・行欠落・列順交換・旧checksum改変を検出 |
| backup保護 | exact新規test backupだけがcleanup対象。不一致・未知artifact・欠落・不正manifestは保持／停止。完了後に移行時のDB全体digestを恒久要求しない |
| 物理終了 | 既存Store QThread、Settings、serial file worker、callback／executor、AppCloseを再利用。新工程のshutdown vetoと、証拠を残す延期終了を確認 |
| 通常completeness | stream／非streamともServiceとWorkerで完成確認。status欠落／incomplete／failed／UNKNOWN／UNVERIFIEDを成功にしない。deltaからfinalを補わない |
| 通常Speech | final前のTTS要求ゼロ。canonical finalのみ一度配送。delta相違、重複、Stop／shutdown／同期再入・遅延finalを確認。既存永続bridgeは維持 |
| モデル期限 | exact gpt-5-mini、32,768予約、8,192余裕、minimal、truncation disabledをimmutableに捕捉。期限ちょうど／待機中失効／未対応model／revision不一致／clock異常・明示再確認を確認 |
| 入力拒否 | editorを保持し既存requestをsupersedeしない。受理callback中の失効でも旧generationを保つ。initial後の拒否はterminal保存、UNKNOWNはprovider禁止、先行winnerは不変 |

schema 2 program checksum:
`eec77cd1bd3924e40399209e3cc028ac8c52bfc1a8965e153bea9d395d30edd9`。
v1 checksum: `10d85b8b207c9aee8b63600e7d5789ed4f3d0b7449e5126c0db4b17b3c37ac68`。

容量情報 revision は `gpt-5-mini-text-responses-20261020-r1`、期限は
`2026-11-19T00:00:00Z`。起動・再確認で延長しない。失効後も保存・閲覧・Recovery・terminal・
Stop・終了を維持する。release責任者が根拠を再確認して管理された新revisionを配布する。
これはローカル容量推定であり、実APIのtoken数・受理・提供・利用権限の確認ではない。

## I–J: 検証証拠と残る制約

ログは ignored `outputs/long-character-v2/logs/`。以下は独立した実行単位であり、件数に重複がある。

| 実行 | 結果／ログ |
|---|---|
| TurnPersistence core | 1,019 PASS／`21-core-final.log` |
| Store・initial/terminal・Input・adapter・Product・Recovery・AppClose・v2 | 690 PASS、2 SKIP、2 deselected／`27-storage-product-recovery-final.log` |
| 通常UI・Service／Worker・Speech・Character編集 | 177 PASS／`24-normal-speech-character-final.log` |
| v2・Speech・executor・別PID E2E | 138 PASS／`26-v2-speech-executor-e2e-final.log` |
| Smoke・Character別PID・v1 golden | 46 PASS、2 deselected／`31-smoke-character-exec-v1.log` |
| callback後admission・exact ownership | 109 PASS／`33-callback-admission-final.log` |
| 最終clock／R5／通常Speech focused | 87 PASS／`34-focused-final.log` |
| 最終phase・manifest checksum・欠落backup・target改変 | 8 PASS／`35-phase-evidence-matrix-final.log` |
| 最終長文GUI／別PID | 50,000文字保存→正常AppClose→別PID復元→Fake送信。通常／永続計4PID、main/sub維持／`36-long-separate-pid-final.log` |

R5のCOMMIT return loss→別PID再開でSQL再実行ゼロ、COMPLETE後の通常追加→第三PIDの通常起動を
別probeでも確認した。通常／永続の長文別PID検証では実event loop帰還とStore／Settingsの物理終了を確認した。
全件suiteの連続実行は行っていない。

初期FAIL／ERRORと修正後PASSは別ログで保持した。列名判定、Windows backup flush、v2 commandの
UNKNOWN照合、空maintenance inventory、AppClose開始時の新工程veto、旧テストのmodel／schema／
Speech期待値を修正。失敗途中の広い回帰は一度中断してfocused化し、最終core／統合回帰で検証した。

残る既存・環境要因を成功扱いしない。

- `test_real_main_window_recovery_rebuilds_history_context_and_closes_qt_owners` は復旧後の画面再開でFAIL。
  開始SHAを隔離展開したbaselineでも同一FAILを再現した（`19-baseline-recovery.log`）。最終統合では除外。
- `test_production_root_has_fixed_identity_across_qt_organization_change` はsandboxのQt app-data layoutでFAIL。
  対応するproduction path検査は変更せず、最終統合では除外した。
- Storageのjunction 2件は作成権限不足で既存SKIP。Smokeのhardlink／junction 2件もfixture作成が
  sandboxに拒否されFAILとしてログ保持し、追加回帰では除外した。ACL変更や保護検査の緩和はしていない。
- 既定TEMPを使う旧subprocess probeの権限FAILはTask専用TEMPに変更して検証し直した。
  Smoke rootはrepository外必須のため、許可された本Taskのvisualizations rootを使用した。
- 過去のclipboard、Qt app-data、native abort、watchdog、長文Editor性能、continuous full suite未確認は継続管理。
  今回の正常別PID終了を、全native障害／実音声遅延／性能保証の証明とは扱わない。
- 実API／GPU／実TTS、実ユーザーDBupgrade、実際の電源断・媒体故障、任意の別process時計改変は未検証。
  実ユーザーDB、HKCU／LOCALAPPDATA、upstream、モデル資産、venv、既存backup／cacheを変更していない。

## K: 保護対象

- `scripts/phase_d_prepare_local_manifest.py` はuntrackedのまま、SHA-256
  `CB72D09DFCC8F69AD0EEBD0C559BCDE2BD473AA885E67A631B8B8CB9787F5604`を維持。
- `codex/stage-c-native-worker-feasibility` は
  `1278bf7f7a8dd61453b483dec698794e6b3e1a09`を維持。
- main／origin/mainは開始SHAのまま。Puella remote URL不変。許可されていないGit操作は行わない。
- R5実行／cleanupは今回新規作成した隔離fixtureとtest backupだけ。

## L: Astra Independent Review Handoff

判定: **Implementation Complete / Independent Review Pending**。
独立レビューの合格判定は未取得。

重点は、v1凍結とv2型のexact dispatch、v1 Recovery後のupgrade待ち、phase×DB観測と確定COMMIT証拠、
全cell／rowid比較、manifest世代checksum／未知artifact、cleanup後crash、既存file workerとのrendezvous、
AppCloseの全物理責任、受理callbackとprovider entryでの期限、旧request非supersede、通常final-only Speech。
上記の既存Recovery画面再開FAILと環境除外を独立に確認し、実DB移行やmain統合の許可と混同しないこと。

## 変更ファイル

以下はこのTaskの実装・文書・テスト。保護manifestとignored検証出力は含めない。

- `README.md`
- `app/main_window.py`
- `app/models/chat_context_v2.py`
- `app/models/conversation_initial_v2.py`
- `app/models/model_capacity.py`
- `app/models/turn_evidence.py`
- `app/product_composition.py`
- `app/services/activation_owned_chat.py`
- `app/services/character_profiles.py`
- `app/services/conversation_schema_v2.py`
- `app/services/conversation_store.py`
- `app/services/emergency_backup.py`
- `app/services/emergency_files.py`
- `app/services/input_admission.py`
- `app/services/openai_chat_service.py`
- `app/services/persistence_chat_execution.py`
- `app/services/persistence_editor.py`
- `app/services/persistent_startup.py`
- `app/services/product_persistence.py`
- `app/services/schema_maintenance.py`
- `app/services/turn_persistence.py`
- `app/widgets/chat_panel.py`
- `app/workers/chat_worker.py`
- `docs/architecture.md`
- `docs/character-creation-editing.md`
- `docs/decisions/0009-long-character-prompt-v2.md`
- `docs/input-admission.md`
- `docs/isolated-smoke.md`
- `docs/long-character-prompt-v2-implementation.md`
- `docs/long-character-prompt-v2.md`
- `docs/recovery-completion.md`
- `docs/ui-speech-bridge.md`
- `scripts/isolated_smoke.py`
- `tests/character_editing_exec_probe.py`
- `tests/isolated_smoke_probe.py`
- `tests/schema_v2_maintenance_probe.py`
- `tests/test_character_editing.py`
- `tests/test_chat_worker.py`
- `tests/test_chat_worker_runner.py`
- `tests/test_conversation_storage.py`
- `tests/test_executor_post_return_receipt.py`
- `tests/test_isolated_smoke.py`
- `tests/test_long_character_v2.py`
- `tests/test_long_character_v2_exec.py`
- `tests/test_long_character_v2_speech.py`
- `tests/test_main_window.py`
- `tests/test_main_window_interaction_ownership.py`
- `tests/test_openai_chat_service.py`
- `tests/test_recovery_completion.py`
