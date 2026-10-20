# Long Character Prompt v2 — Integration Gate Diagnostics

2026-10-20。判定は **BLOCKED / main NOT_READY**。P2のテスト追従漏れは修正した。
Recovery後のStartup再入場には既存の製品不具合があり、製品状態機械の変更は本Taskで行わない。
案B、長文投入、v1/v2の保存契約、Speechの再設計は行っていない。

後続の承認済み製品修正は[Recovery → Startup再入場是正](recovery-startup-reentry-correction.md)を参照する。
本書のFAIL・native異常・広域中断は当時の診断記録として保持する。

## 実行設定・前提

- Task: Long Character Prompt v2 — Integration Gate Diagnostics。
- 推奨: GPT-6.1 Sol / Very High。exactな実行Model/Effort metadataの取得手段がなく、一致確認不可。
- 共有7-day Usage: Start **54%** → commit前 **55%**。終了取得値もチャット最終報告に記録する。
  共有枠の変動を本Task単独の使用量としない。
- branch: `codex/long-character-prompt-v2`。
- 開始HEAD/feature tip: `124f47e5e3c1fe41323252f81c650330c3c80e73`。
- main / origin/main / 実remote main: `5ab242a27214440178569320a778a1e2c4e5f055`。
- 前feature比較: `736dd0f8a8529e46ca3350de8034ec293ef6e9fd`。
- 実在AGENTS.md、architecture、ADR-0007/0009、v2契約・実装報告、Qt fixture cleanup契約を参照。
  別文書の「最新版開発方針」は特定できず、実在AGENTS.mdを適用した。
- Astraのチャット「Review retained backup safety」と保存済み
  `outputs/long-character-v2/ir20/`、`review-20261020/`、`correction-20261020/`、
  `rereview-20261020/`、`retained-20261020/`を照合した。
- Windows build 26200 / Python 3.10.20 / PySide6・Qt 6.11.1 / pytest 9.1.1 / offscreen。

今回の診断source、stdout/stderr、per-node JSONL、集計はignored `outputs/ig21/`。
3版のsourceはGit archiveのcommit commentを完全SHAと照合して別directoryへ展開した。
各PIDで実Store moduleと共有test fixtureの読込先をassertし、`PYTHONPATH`とpytest `pythonpath`
を指定した。専用TEMP/TMP、cacheprovider無効、`-B -X faulthandler`を使用した。
R5のfixtureは製品が許可する新規 `outputs/long-character-v2/ig1/` 以下だけで実行した。
共有rootへのcheckout/branch切替、既存出力の削除・上書きは行わない。

## 修正したP2

対象は `tests/test_conversation_create.py` の既存2テストだけ。

1. fresh v2再openの順序観測を `conversation_schema_v2.verify` に接続した。
   実verifierの正常returnを記録し、RO検証1回が完了する前にはwritable reopenできず、
   最終呼出し列が `read_only=[True, False]`、open列が `[False, True]` であることをassertする。
2. 検証失敗注入をschema 1/2でparameter化し、実dispatch先のverifierを差し替えた。
   SQLiteの実user_versionとread_onlyを記録し、exactに `[(1, True)]` / `[(2, True)]`
   の1回を要求する。RO接続だけ、StartResult.ready=False、phase非READY、
   createのREJECTED/ADMISSION_CLOSED/NOT_COMMITTEDを確認する。
3. seed作成、再open、欠落DB起動のownerも、start assertionを含むtry/finallyで必ずcloseする。
   `observe().physically_closed`、`QThread.wait(0)`、`not isRunning()`を要求する。
   Future完了やtimeoutを物理終了の代わりにしない。

`p2-final.log`は **3 PASS / exit 0**。assertionとRuntimeErrorを両テスト本体へ注入した
`test_p2_cleanup.py` / `cleanup-probes.log`は **4 PASS / exit 0**で、全生成ownerの実帰還を確認した。
後者は診断用probeであり製品コードを変更しない。v1 verifier/DDL/checksum/domainは無変更。
新しい「未検証DBのwritable READY」は再現していない。

## Recovery 8 FAILの根因

`run.py`の同じ9 node順序（対象8件→既存Startup draftテスト）をmain、前feature、開始HEADの
別PIDで実行し、**各版8 FAIL / 1 PASS / exit 1**を再現した。
`main.log`、`previous.log`、`current.log`を保存している。

8件に共通する経路は次のとおり。

1. 元Turnへの限定保存/次回起動での断念処理とdurable dispositionは完了する。
   Recoveryの最新certificate、inventory coverage、identity確認、PENDING不在、coreの未解消責任0を
   独自probeでも照合した。StoreはREADY、file worker/queue/notificationは空、Settings読込済み。
2. `EmergencyBackup._promote().complete()`はexact owner/scan/action世代の一致を確認した後、
   Startupを `_ready=False, _view_confirmation=None, _routed=True` にして
   `startup.character_selection()`を呼ぶ。
3. 失敗起動の `_entry_pending=True` が残っているため、Startupの `_action` decoratorが
   `character_selection()`と`open_saved()`を本体実行前に戻す。
   通常の `_enter_startup()`にも `_routed=True` と旧非READY StartResultのため到達しない。
4. `open_original()`はこの無実行を成功と区別せずTrueを返す。Navigation/Binding/viewは作られず、
   `sending_ready=False` のままテストが待機期限に達する。

これは待機時間不足や保存workerの滞留によるFAILではない。mainのschema 1とfeatureのfresh schema 2
で同じ入口閉鎖を確認した。未upgrade v1の正当なUPGRADE_REQUIREDとは区別する。
今回原因を特定した製品findingはこの既存の再開不能であり、本Taskのテスト差分に起因する
新規製品不具合や未検証writable openは確認していない。
`test_recovery_gate_diagnostic.py`は復旧と次回起動の断念の2ケースで、gateを一切迂回せず、
最新certificate/durable stateを再読取した後にもNavigation世代が進まないことをassertする。
main/前feature/開始HEADでそれぞれ **2 PASS**。このPASSは不具合の再現証拠であり、会話継続成功ではない。
mainの互換観測修正後の証拠は `main-gate-observed.log/.jsonl`。

| 未到達の元回帰 | 件数 | 未検証部分 |
|---|---:|---|
| `test_real_main_window_recovery_rebuilds_history_context_and_closes_qt_owners` | 1 | 元履歴からのcontext再構築、後続送信、本体の正常終了 |
| `test_peer_publication_never_reuses_old_inventory_through_actual_send[after_ready/before_admission]` | 2 | Recovery後の実sendとpeer追加の競合 |
| `test_alias_abandon_next_start_allows_real_continuation_and_qt_close` | 1 | 断念処理後の会話継続、本体の終了 |
| `test_send_lease_serializes_peer_publication_until_formal_input_acceptance` | 1 | 正式Input受付までのlease順序 |
| `test_admission_ready_notification_cannot_outlive_generation_or_appclose[rescan/close/view]` | 3 | 復旧後の古い通知・世代・AppClose競合 |

8件のFAIL後も正式fixture teardownは各版すべてPASSした。前feature/開始HEADのJSONLでは
rootのnative破棄、quit 1回、Store物理close、Settings物理帰還、close-job帰還、
Emergency settled、adapter settledを確認した。mainでも独自probeの同じ帰還assertがPASSした。
未到達の本体検証を、このfixture cleanupで代用しない。

## Startup / native / 広域中断

既存ログは保持し、今回のPASSで失敗履歴を取り消さない。

- `correction-20261020/08-related-e2e.log`は **1786 PASS / 22 FAIL / 2 SKIP / 1 teardown ERROR**、
  終了コード `0xC0000409`。Startup draft解消待ち（当時line 654）と、その後のfixture AppClose待ちが
  失敗している。当時の詳細owner snapshot/native stackがなく、根因は **UNKNOWN**。
  今回の3版比較では同じdraftテストがすべてPASSしたが、元の原因解決とはしない。
- `review-20261020/09-ui-storage.log`はaccess violation（`0xC0000005`）。Python stackには
  executor F2テストから `PersistenceShutdownParticipant` のStore close launch、
  `call_external`、`Thread.start` の観測位置がある。native faulting stackはなく、
  Thread.startや特定のQt関数を原因とは断定しない。Store/AppCloseと無関係とも断定しない。
- Astraの `ir20/regression.log`は1843ケースの約85%で診断中断。結果記号は1584件分で、
  最後の進捗行以降のnode開始・終了記録がない。collect順では近傍に
  `test_terminal_callback_ack_failure_blocks_even_with_zero_workers` と
  `test_finished_signal_does_not_prove_runner_physical_return` があるが、停止nodeを特定した証拠ではない。
  **進捗停滞・完走未確認 / 原因UNKNOWN**で、deadlockとは分類しない。

今回の監視再実行とmain/開始HEADの終了経路比較は下表に記録する。
watchdogによるprocess停止は、実ownerの正常終了の証拠には使用しない。
監視回帰は **1842 PASS / 2 SKIP / 1 deselected / exit 0**、412.09秒で完走した。
元の順序を保持し、P2のschema parameter追加により実行対象は1844件になった。
per-node JSONLにもcall/teardownが各1844件あり、FAIL/ERRORは0件。420秒の全体監視には到達していない。
main/開始HEADの同順終了経路267件は各 **267 PASS / exit 0**（155.08 / 156.93秒）。
Storage/Settings lifetime、Startup draft、exact shutdown、実Qt帰還gate、元native観測のF2を含む。
今回のこれらの実行にはnative異常もteardown ERRORもなく、テストした責任経路でfeatureによる
未回収責任の増加は観測していない。P2 cleanup修正と過去のnative/停止との因果は未確定。

## 今回の検証と残件

| 実行 | 結果 | 証拠 |
|---|---|---|
| P2正規注入 | 3 PASS | `p2-final.log` |
| assertion/途中例外のowner cleanup | 4 PASS | `cleanup-probes.log` |
| Store create・保管・F4・v2是正 | 124 PASS / 2 SKIP / exit 0 | `storage-retention-f4-final.log` |
| Recovery 8件＋Startup draft、3版同順 | 各8 FAIL / 1 PASS / exit 1 | `main/previous/current.log` |
| 入口閉鎖のdurable証拠probe、3版 | 各2 PASS / exit 0 | `*-gate-confirmed.log`、`main-gate-observed.log` |
| 監視付き元1843件相当（P2 parameter追加で+1） | 1842 PASS / 2 SKIP / 1 deselected / exit 0 | `monitored-regression.log/.jsonl` |
| main / 開始HEADの終了経路同順比較 | 各267 PASS / exit 0 | `main/current-shutdown-tail.log/.jsonl` |
| v1 golden・upgrade v2・v1限定terminal Recovery | 3 PASS / exit 0 | `v1-schema-compatibility.log` |

124 PASSには別PIDの既存main/sub→R5→50,000文字の全文送信→rename→AppClose→
新PID同Conversation継続・backup identity/hash維持を含む。
保管物欠落/改変拒否、条件付きREADY、F4 reply/通知喪失、pending AppClose、
保管異常後のterminal保存・exact Stop・Store/Settings/file workerの物理帰還も含む。
無変更の長文/Speech全面テストは反復しない。

focusedの2 SKIPはhardlink作成WinError 5とjunction作成不可。
監視回帰の2 SKIPは別の既存junction作成不可2件。既存のhardlink拒否テストのFAILは
Astraが3版ともos.linkでWinError 5を記録しており、本Taskではその環境権限を変更せず、
本体のhardlink拒否が証明済みとはしない。Qt app-data layoutの既知FAILも解決していない。
実ユーザー領域へのアクセスを避けるため、監視回帰は元と同じlayoutテスト1件を除外した。

診断準備の失敗も新規ログに保持した。`p2-fixed.log`はcreate拒否をFuture不在と誤認した
probe assertionの2 FAIL（修正後は正規receipt契約をassert）。
`storage-retention-f4.log`は隔離namespace外へのfixture配置により70 FAIL / 56 PASS。
`*-gate-proof.log`は外部probeへのqapp fixture import不足で各2 setup ERROR。
初回mainの補助snapshotのTypeError、互換field不足のAttributeErrorもJSONLに残し、
共通fieldに直した観測で補った。いずれも製品findingへ数えず、後続結果とは別の実行として保存する。

## 統合前の最小次Task

**Recovery→Startupの正規再入場handoff修正**を別途承認する必要がある。
既存EmergencyBackup/Startupの間で、durable Recovery完了・最新inventory・exact owner/generation・
通常READY・Settings・AppClose未開始を再確認して、title/起動先/新しいBinding/historyの正規経路へ戻す。
`_entry_pending`の一律解除、旧StartResultの無条件READY化、open_originalの楽観的なTrueだけで
送信gateを開く修正を受入条件にしない。
8元回帰を後続send・競合・物理終了まで到達させ、同期再入/世代変更/close中は再入場しないことと、
未upgrade v1はUPGRADE_REQUIREDを維持することを重点検証する。
Recovery全面refactor、新owner、案Bの変更は必要範囲に含めない。

native異常・元広域中断の根因UNKNOWNは独立残件。今回の対照で新規未回収責任が観測されなかった場合も、
過去異常の解消や全順序での安全性を断定しない。再現時はexact node・物理owner snapshotと
native evidenceを保持する限定Taskへ分ける。

## Gitと安全境界

変更は既存テスト、本報告、実装報告から本報告へのリンクの3ファイルだけ。
製品sourceのdiffは空。AST parseとgit diff --checkもPASS。
今回の全監視childはprocess終了コードを回収した。終了時のGet-Processにはpython/pythonwがなく、
補助のCIM inventoryは権限エラーだったため照合証拠には使用していない。
local commit SHA、終了verify/diff/status、Usage最終値は
チャット終了報告に記録する。main統合、push、branch削除、reset/clean、remote/config変更は行わない。
実API/GPU/TTS/checkpoint/依存追加、実ユーザーSQLite/HKCU/LOCALAPPDATA、upstreamへの書込みなし。
合成SQLite/INI、Fake provider/Speech、新規ignored出力だけを使用した。

保護manifestはuntrackedでSHA-256
`CB72D09DFCC8F69AD0EEBD0C559BCDE2BD473AA885E67A631B8B8CB9787F5604`を維持する。
保留branch `codex/stage-c-native-worker-feasibility` は
`1278bf7f7a8dd61453b483dec698794e6b3e1a09`を維持する。
originは `https://github.com/aotogonov15-dotcom/Puella-Partner.git`。
開始時のsandbox内ls-remoteは通信エラー、許可済みread-only再照合で実remote main一致を確認した。
