# Long Character Prompt v2 — 実装報告

日付: 2026-10-20。状態: **Implementation Complete / Independent Review Pending**。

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
