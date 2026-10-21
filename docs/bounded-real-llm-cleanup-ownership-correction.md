# Bounded Real LLM — Cleanup Ownership Correction

2026-10-21 JST。対象はAstraのF1/P2、Live Execution準備transportのHTTP/SDK cleanup責任。
開始HEAD `825e4afeb8e23c309a332c85c17b31877fb5f9ce`。
推奨Model/EffortはGPT-6.1 Sol / Very High。実設定のexact値は取得できない。
独立再レビュー待ちであり、実API・実認可・Git統合を許可する変更ではない。

## 根因と修正

従来は継承元の`_close_client`がclose例外をログだけにし、constructor失敗時のHTTP closeも
`except BaseException: pass`だった。最外finallyがleaseをreleaseしてattemptをclearするため、
HTTP未回収でも次の送信が可能になり、worker帰還後のAppClose observationにも責任が残らなかった。

既存`PreparedLiveExecutionTransport`内にexact attemptを連続保持する。ContextVarは実行中のcursorに限定し、
同じtransportが資源・lease・spend proofを保持する。第二の汎用cleanup owner、worker、独立終了状態機械は作らない。
HTTP/SDK instanceは`__new__`後、`__init__`の副作用前に登録する。HTTPがtransportをpublishする前に失敗しても
回収対象を失わないよう、transportも先に保持する。SDKの部分構築時は既存HTTP/transportを回収する。

正常な同期close帰還だけを回収確認とし、確認後にleaseを一度だけ解放する。close/releaseの失敗・return lossでは
exact資源とattemptを残し、新規受付を閉じる。httpxはtransport closeの前に`is_closed`を立てるため、
その値、Future/callback完了、worker帰還、registry retirementでは解放しない。
重複・同期再入は同じattemptへ合流し、二重close・二重release・二重送信を行わない。

既存`OpenAIChatService`に本文なしのcleanup count/generation観測を加え、既存adapterの`pending_cleanup`と
`obligation_generation`へ合成する。AppCloseは既存の`persistence.execution` blockerとして保持し、
通知喪失時も既存pollingが再観測する。Storeの正常close/アプリquitを許可しない。
既決terminal/winnerとinitial/terminal保存責任はそのまま進め、cleanup例外で完成応答をFAILEDへ変えない。
3送信の消費は返さず、UNKNOWNから再送・資格情報再取得・client再生成へ進まない。

不明なcloseを安全に再実行できる一般契約はないため、自動cleanup retryや外部の`is_closed`による解除は導入しない。
後からtestが物理closeしても、失われた正規帰還証拠には置き換えない。正常な遅延closeの帰還は、
同じattemptの終了・lease解放へ進める。AppClose開始済みなら受付は閉じたまま。

## 検証・安全境界

SDK/HTTP Mock、固定Dummy credential、Fake Speechだけを使用する。
実issuance/entryの二つのsource seal、別real domain、外部台帳、登録/Store照合、容量、予算、保存/Recovery契約を維持する。
実API/token counting、実キー取得・読取・保存、実GPU/TTS、upstream書込み、依存/venv/OS/ACL変更は実施しない。
実ユーザーSQLite/HKCU/LOCALAPPDATA、既存backup/log/cacheは操作しない。

新規`tests/test_bounded_client_cleanup.py`は正常close、正常応答後/constructor失敗後のclose失敗、
部分HTTP constructor、close副作用前例外、副作用後return loss、transport return loss、lease解放失敗、
遅延帰還・同期再入・重複通知、既存AppClose barrierを検証する。
新規別PID probeは実Qt/隔離SQLite/InputAdmission/registry/adapterと正規`ProductExecutionObserver`を使い、
正常応答後・constructor失敗後・Stop競合・AppClose競合のterminalとdurable本文をassertする。
保存完了/worker帰還/registry retirement後にもcleanupが残り、draftとleaseを保ち、AppCloseが未完であることを確認する。
故障probeの最後は外側testがMock資源をcloseして専用processを終了する。製品の正常AppClose成功とは数えない。

Astraの同じ独立probeは`outputs/cleanup-ownership-correction/`へコピーし、旧review成果物を変更せず前後比較する。
修正前のguard正常初期化済み実行は2 FAIL / 3 PASSで両反例を再現した。
実行ログ/JUnit、本文なしの別PID facts、外部台帳before/afterは同directoryへ保存する。

| 選択検証 | 結果 |
|---|---|
| cleanup障害注入とAstra独立probe | 21 PASS |
| 部分SDK constructor事前登録・AppClose同期再入の最終追加検証 | 3 PASS（上段と2件重複） |
| 別PIDのcleanup故障4経路 | 4 PASS |
| 既存Live Execution/source seal/3枠/競合/別PID製品E2E | 48 unique PASS（47＋拒否E2Eの単独再実行1） |
| OpenAI service/Execution/Shutdown/Input/Bridge/Speech/AppClose | 482 PASS、既知長path node 1件を除外 |
| 台帳/別PID root巻戻し/未登録Store/COMMIT UNKNOWN/return loss | 10 PASS |
| v1凍結/容量/期限/R5 VERIFIED_RETAINED/Recovery・Startup別PID | 14 PASS |

重複を除く**580 unique PASS**。継続full suiteではない。pytest SKIP/teardown ERRORは今回なし。
除外・途中失敗・UNKNOWNをこのPASS件数で相殺しない。
正常製品E2EはPID 2156で2送信、PID 39228で同じStore/Conversationの3送信目、
50,000文字、履歴0→1→2、final-only Fake Speech、exact Stop、4回目draft保持と正常AppClose/全物理帰還を確認。
拒否経路の単独再実行PID 22632はcredential/client/Speechが0、accepted terminal/draft保持と正常終了を確認した。
故障probeはnormal PID 23348、constructor PID 30916、Stop PID 28720、AppClose PID 34648。
各1枠消費、registry退役/worker帰還後もcleanup=1とlease/attempt/draftを保持し、
durable terminalは順にSUCCEEDED/FAILED/CANCELLED/INTERRUPTEDだった。

途中観測は次のとおり保持する。

- 最初の修正前ハーネスはbaseline snapshot書込みとの競合でsitecustomize初期化ERROR。
  fixture自身の通信遮断はあったが、この実行は採用しない。guardの明示import必須へ修正した。
- 次のハーネスはargv処理で対象test pathを落としたため、収集中の今回の子processだけを停止した。
  最終ハーネスではguard必須化と対象引数保持を確認し、修正前2 FAIL/3 PASSを改めて取得した。
- focused初回9 FAIL/12 PASSは新規受付拒否で取消型を返していた不整合。製品preflightの通常エラーに修正し21 PASS。
- 故障製品probe初回3 PASS/1 FAILはAppCloseの期待値をCANCELLEDとしていたため。
  既存core契約のINTERRUPTEDへtestを合わせ、該当1件を単独再実行してPASS。製品winnerは変更しない。
- 既存Live Execution初回47 PASS/1 FAIL。拒否E2Eがprovider entry前のStartup/errorで30秒watchdog exit 93。
  credential/client/Speech=0。同じ長さの新規basetemp、timeout/製品コード不変の単独再実行は1 PASS。
  初回Startup失敗の根因はUNKNOWN。cleanup修正による解決や長path問題との同根性は主張しない。

共有7-day Usageは開始0%→終了確認1%（window 10,080分）。共有枠の差分でありTask単独消費とは断定しない。
変更は製品3 file、test/probe 2 file、本記録と準備文書2 fileの計7 file。
branchは`codex/current-v2-bounded-real-llm-prep`、修正local commitの完全SHAはTask終了報告に記録する。
main/origin/mainは`09bc549267a33dda074665cae6e58fb34c9d8365`、保留branchは
`1278bf7f7a8dd61453b483dec698794e6b3e1a09`のまま。remote設定fetch/pushは
`https://github.com/aotogonov15-dotcom/Puella-Partner.git`を維持し、実remote先のtipは未照会。
保護manifestはuntrackedのままSHA256 `CB72D09DFCC8F69AD0EEBD0C559BCDE2BD473AA885E67A631B8B8CB9787F5604`を維持する。
既知pytest cacheのACL警告は継承し、cache/ACLを変更しない。merge/push/branch削除は行わない。
外部台帳の既存**1,517行/8,826ファイル**はlogical rows・file identity・size・SHA256不変。
新規追加**119 Fake登録/803ファイル**は今回の隔離fixtureだけで、登録は全てoffline-fakeかつreal_api_authorized=False。
既存のauthority/backupは削除・restoreせず、今回の故障fixtureや新規backupも保持する。
独立probeの`attempt_cleared=True`は修正後もContextVar cursorのresetを指す。
新規focused/製品probeが別途確認するexact attempt holderの保持と区別する。

## 継続する未検証事項と再レビュー

長pathの`test_input_barrier_with_real_sqlite_qthread_close`はmain/feature共通の既存FAIL/teardown ERROR、
根因UNKNOWNを継承する。本修正の選択回帰ではこの1 nodeを明示除外し、正常AppCloseは別PID製品E2Eで確認する。
短path PASSでこの問題を解決済みとはしない。
過去6 PID未分類exit、native 0xC0000409/0xC0000005、clipboard、Qt app-data、junction/hardlink、
watchdog、Editor性能、continuous full suiteは今回も未解決/未検証。
2026-10-17開発方針の独立原文は今回添付/repositoryから特定できず出典UNKNOWN。
実在AGENTS/README/architectureとADR0006/0007/0009、最新Astra報告に従う。

Astraでは、部分constructorのexact資源保持、SDK closeの正常帰還と物理回収の対応、
HTTP `is_closed`の先行状態、lease解放のreturn loss、同期再入/重複通知、registry退役後のAppClose generation、
完成terminalとStop/AppClose winnerの非置換を重点再確認する。
未知closeの責任を正常終了へ移すrecovery APIは追加しておらず、その導入は別途検証を要する。
