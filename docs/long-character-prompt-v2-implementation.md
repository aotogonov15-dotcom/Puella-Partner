# Long Character Prompt v2 — 実装報告

日付: 2026-10-20。状態: **Implementation Complete / Independent Review Pending**。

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
