# Recovery Completion — 設計停止・製品準備状況

2026-10-13 の安全停止時点の履歴資料。後続のユーザー明示承認により、
[ADR-0007](decisions/0007-recovery-write-authority.md)と[Recovery Completion実装契約](recovery-completion.md)へ進んだ。
以下の「未承認・未着手」は当時の状態を表す。

調査基点は `b868cb5f8505faa1e6cb319f6136a1a6fe126082`。
本書は未承認の提案と現行実装の棚卸しであり、architecture や Accepted ADR を変更しない。
Recovery Completion の実装完了報告として扱わない。

## 停止理由

[ADR-0003](decisions/0003-persistence-orchestration.md) の Approved architecture choices 3 は、
inspection-only の PENDING を BLOCKED / read-only に保ち、same-session terminalization /
limited write recovery の導入に別 ADR を要求する。Change policy も write authority の復帰に
別 ADR の承認を要求する。同 ADR の Ticket ownership model は restart 後の旧 ticket / payload /
runtime authority の再構成を禁止する。

今回の元 Conversation 復旧を、残存 PENDING と退避内の凍結 terminal payload に対して成立させるには、
現行の非変更照合とは別の、承認された recovery write admission と責任引継ぎが必要になる。
旧 ticket の復元、通常 write gate の迂回、EmergencyFiles からの直接 SQL write で代用できない。
タスクの architecture 変更前の停止条件に従い、製品コード・テスト・Accepted ADR は変更しなかった。

[architecture の起動時 recovery](architecture.md#起動時-recovery) には、利用可能な store の残存
PENDING を `INTERRUPTED / unclean_exit` にする B1 設計がある。これは未実装の別 slice であり、
退避内に存在する既決 `SUCCEEDED` 等の terminal payload を元の Turn に戻す契約ではない。
その startup 方針を流用して凍結 winner を置換すれば、今回の原文・保存結果復旧を満たさない。
同節は C1AX を B1/R5 具体実装前の必須 slice とし、inspection-only を write recovery の代替にしない。
startup の将来設計と現在の inspection 実装を、矛盾を隠して同じ経路として扱わない。

## 実コードと再現可能な証拠

| 境界 | 現行の動作・根拠 |
|---|---|
| 残存 PENDING の通常起動 | `ConversationStore` の startup は PENDING を検出すると `RECOVERY_REQUIRED` を返し、READY / 通常 write を開けない。`test_pending_recovery_deferred_and_deleted_history_ineligible` が検証する。 |
| 同一起動中の UNKNOWN 照合 | `start_initial_inspection` / `start_terminal_inspection` は物理 close 済みの exact prior store と保持済み UNKNOWN receipt を要求する。JSON の相関 ID だけではこの証拠を再構成できない。 |
| initial UNKNOWN の logical COMMIT 確認後 | `TurnPersistenceOwner` は frozen rejection と terminal 義務を保持する。INSPECTION では書込まず BLOCKED のまま。`test_real_initial_unknown_reconciles_read_only_and_keeps_frozen_rejection` は実 SQLite の bytes 不変、provider entry 不可、未解決 ticket を確認する。 |
| terminal UNKNOWN が既に保存済み | 既存 owner の非変更照合で terminal 義務を解消できる場合がある。元 UNKNOWN receipt は変更しない。これは不明 write の再実行でも、restart 復旧でもない。`test_real_terminal_unknown_reconciliation_preserves_receipt_and_releases_completion_payload` が検証する。 |
| 許可された gate 上の late initial COMMIT | frozen terminal の継続は既存 core が扱う。ただし `test_late_logical_initial_commit_on_permitted_gate_saves_exact_frozen_payload` の inspector は FakeStore であり、実 INSPECTION の write 許可を証明しない。 |
| non-materialization | `resolve_not_materialized` は全 attempt の proven noncommit・物理回収・保存継続停止・exact 本文 handoff を要求する。受領先の本文責任が AppClose に残り、同意だけで消えない。`test_nonmaterialization_requires_complete_lineage_stop_policy_and_real_data_handoff` が検証する。 |
| 退避照合と送信 gate | `EmergencyBackup.compare_recovery` は全 entry の ALREADY_SAVED と完全な identity 観測を要する。永続 disposition、書戻し、断念、削除は行わない。 |

実装入口: [Storage](../app/services/conversation_store.py)、
[Turn owner](../app/services/turn_persistence.py)、[Emergency projection](../app/services/emergency_backup.py)、
[Emergency files](../app/services/emergency_files.py)、[既存 UX](../app/services/unsaved_data_ux.py)。

## 現行製品の準備状況

| 要求 | 状態 | 今回の実装・現行の限界 |
|---|---|---|
| 永続 disposition | NO | 未着手。照合成功も再起動後の永続解決にはならない。 |
| 元 Conversation 復旧 | NO | 未着手。copy / export / 非変更照合は既存機能。 |
| 明示断念後の安全な再開 | NO | 未着手。NOT_MATERIALIZED や終了同意を gate 解除へ変換できない。 |
| 明示 rescan | NO | 未着手。起動 scan と既存記録への再照合だけでは、新しい inventory の再取得と transient issue 解消を満たさない。 |
| retention / quota | PARTIAL | 既存の file / 領域 / scan 上限と失敗表示はある。30日整理、最新 disposition / 未完責任確認、安全な容量整理は未実装。 |
| C1AX | NO | `StartResult` は admission / ready / detail / stages。要求された安定した typed failure taxonomy と再試行 UX は未実装。detail parsing は禁止。 |
| 恒久障害時の終了 UX | PARTIAL | 既存の退避、原文確認、copy、export、退避 retry、警告を維持。未解決 logical / physical 責任が残れば BLOCKED。永久未帰還を安全終了として扱わない。 |

default persistence sending は引き続き disabled。通常起動は legacy、明示 `--persistent` は既存 opt-in。
既存 persistence / Navigation / AppClose / Storage・Settings 所有権 / Qt owner-thread 契約は変更していない。
DB 初期化・migration・repair・restore・強制終了、実 API / GPU / TTS、upstream 書込みは実施していない。

## 承認対象として具体化すべき設計（提案・未承認）

新 ADR は recovery write の範囲と、volatile request の復元を伴わない責任引継ぎを定義する必要がある。
承認する場合も、次の安全条件を維持する。

1. C1AX を先に整備し、fixed store / schema / integrity / 単独 ownership / mandatory settlement を検証する。正常初回 bootstrap と既存 DB 欠損を別分類にし、非 READY から通常受付を開けない。
2. 同一起動中の exact live obligation 継続と、restart 後の歴史的 copy 復旧を区別する。保存は既存 Storage owner に集約し、semantic winner は既決 payload を保持する。provider / Speech / runtime authority を復元しない。
3. ALREADY_SAVED は重複保存しない。UNKNOWN / ABSENT / PENDING だけで retry を許可しない。未帰還 attempt、並行 process、変化した identity / 順序 / DB 状態は拒否する。terminal が未生成の copy に新 winner を推定しない。
4. 永続 disposition は checkpoint identity / generation / digest と元 store / Conversation / Turn に結ぶ。未確認・要確認・復旧待ち・DB保存済み・復旧完了・明示断念を区別し、write return loss は解決済みにしない。disposition は保存 authority や物理帰還証拠を代替しない。
5. 明示断念は frozen payload、全関連 request / attempt / target と現在 DB の整合性を再検証する。安全に本筋から除外できる場合だけ、既存 Input / Navigation owner へ exact handoff し、最後の保存済み地点から再開する。原文を直ちに消さず、UNKNOWN / late COMMIT 可能性には gate を保つ。
6. rescan は世代付きの読み取り専用 inventory 更新とする。遅延 callback / 再入 / 複数 process に対する結果の現在性を再検証し、本文確認・copy・export を維持する。DB write 操作と分ける。
7. retention は確認済み解決時刻から30日、最新 disposition と未完責任を削除直前まで排他的に検証する。新しい entry / partial / unreadable / UNKNOWN を期間や quota で削除しない。通常 Conversation DB は対象外。既存 private ACL と原文 checksum を維持し、GUI 外で処理する。
8. 終了意思、disposition、退避成功、logical settlement、physical cleanup を別に扱う。Storage / Settings 排他、executor post-return receipt、Qt owner-thread、AppClose 最終 barrier を維持する。永久未帰還で force quit を追加しない。

C1AX、read-only rescan、disposition の独立部分は契約を緩和せず先行できる可能性がある。
今回は中心機能の設計停止を報告するため、それらを部分実装して Recovery Completion の完成と扱わない。

## 検証と Git 保護

focused は現行境界6件、`test_emergency_recovery.py`、`test_main.py` を実行した。
実 MainWindow / Qt event loop / 一時 SQLite / fake provider / 隔離 process の既存 E2E を含む。
結果: **31 passed (43.17s)**。新しい復旧・断念・disposition・retention の E2E 成功を意味しない。

最初の sandbox 内実行は **4 passed / 27 setup errors**。新規 tmp_path の子 directory 作成が
拒否され、当該27件の製品処理には到達しなかった。テストを変更せず、新規専用 temp を使用した
sandbox 外の許可済み実行で上記31件を検証した。既存 cache の内容・ACL は変更しない。
関連回帰8ファイルは **195 passed / 34 failed (606.77s)**。多くは test helper の通常
`pathlib` 読書きでの FileNotFoundError / exists=False と、それに続く assertion failure だった。
代表の checkpoint は path 長270文字、通常 path の exists=False に対し、Win32 extended-length
path の exists=True / read成功を独立に確認した。file 消失とは断定しない。長 path を通常形式で
扱う test helper / 診断経路の制約は未解決 follow-up とし、最初の失敗結果を隠さない。
最終 exact HEAD 全件 pytest は短い新規専用 temp で行う。assertion / timeout / ACL / product code
は変更しない。明示 long-path テストも除外しない。結果はチャットの最終報告に記録する。
既知 Clipboard / TTS 待機不安定性 / 過去 native abort の根因は、この調査では解決していない。

開始時の HEAD / main / origin/main はすべて基点 SHA と一致し、verify_repo_state は PASS。
作業 branch は `codex/recovery-completion`。製品コード・既存 tests・Accepted ADR の変更はない。
文書のみを local commit の対象とする。merge / push / branch 削除 / rebase は実施しない。
既存 `scripts/phase_d_prepare_local_manifest.py` は保護し、開始時 SHA-256 は
`CB72D09DFCC8F69AD0EEBD0C559BCDE2BD473AA885E67A631B8B8CB9787F5604`。
既知 `.pytest_cache_n1_n2` / `.pytest_cache_owner_correction` のアクセス拒否は修復しない。

開始 Usage は共有 Codex 枠 **12% used / 10080分窓**。終了 Usage は最終報告に記録する。
この率をタスク単独の消費量に換算しない。

## Astra High 向け Review Handoff

判定: **実装レビューには未準備。設計判断のレビュー対象。**
blocking: ADR-0003 の inspection-only 境界と restart 後 payload / ticket 再構成禁止を維持したまま、
元の frozen terminal 結果を復旧する承認済み write admission / 責任引継ぎが未定義。
既存 B1 の `unclean_exit` と frozen result 復旧を区別して新 ADR の可否・範囲を判断する。
Sol が通常の修正として write gate を迂回したり、旧 runtime ticket を復元したりする解決は不可。

承認後の必須回帰: 元 Conversation の実 row / identity / seq、ALREADY_SAVED / UNKNOWN の重複防止、
断念の安全拒否、restart / rescan、disposition の failure / return loss / 再入、30日 / quota 境界、
削除直前変更と複数 process、C1AX 各分類、AppClose 再入と Qt 物理帰還、stale selection、
legacy default / explicit persistent の分離。UI 表示だけで成功扱いせず provider 呼出し数も確認する。

未解決: 新 ADR 承認、全要求の製品実装と新規 E2E、既知環境・native 安定性 follow-up、
default 有効化の独立 Astra 審査。現時点では標準有効化準備完了と判断できない。
