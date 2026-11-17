# S27 assembly帰還後の終了処理調査

2026-11-18、HERNEWWINGS。基準 `1a0bc6aa5f2917772b01862050080bd5045e6e66`。
**実runtimeの10秒超過原因は未確定。オフラインで再現したNative期限判定の2不備を修正した。**
実GPU・CUDA初期化・モデルロード・実TTS・再生・外部API・依存導入は実施していない。
過去5回の正式UNKNOWN、原証拠、exact physical returnと同一creatorの所有権契約を維持する。

## 証拠から確定している区間

[追加観測の実診断](s27-shutdown-diagnostic2-result.md)では、旧最終markerの保存とassembly正常帰還を通過した。
ACK→abortの10秒間に成功pumpは65件増加し、最後はACK後4.875秒、残り5.125秒に新しい成功記録はない。
これはeventの発生時刻、空poll頻度、childの停止地点、特定threadの状態を示すものではない。
既存Job停止後0.125秒でexact4件を回収した事実も、自然終了の成功や原因解消とは区別する。

残る区間は新marker自身の同期I/O、S11 main帰還時の参照解放、Python終了hook・thread待ち、
native/DLL最終化、親側の帰還観測・回収である。今回、実processのstackや終了hook実行記録を追加取得していない。

## 固定sourceの所有権と待機経路

以下はファイルの静的確認であり、実試験中のthread一覧ではない。
固定runtimeは `C:\Users\aotog\Documents\Codex\Tools\PuellaTTS\s27-20261117`。
Irodori sourceは同rootの `sources\Irodori-TTS\Irodori-TTS-aba0a1d28077c199ac3ab1c8af2c4592f1d0f5de`、
依存sourceは `venv\Lib\site-packages`、Python標準libraryは `C:\Users\aotog\Documents\Codex\Tools\Python311\Lib`。
実際に確認したファイルのpath/hashと旧固定inventoryとの一致はQの `source-review.json` を参照する。

| 対象 | 確認した開始・解放／待機の責任 | 診断への意味 |
| --- | --- | --- |
| Puella assembly | `app/normal/irodori_entry.py` の `configured_engine_factory` は `InferenceRuntime.from_key` を直接使用しcompile無効。`assemble_entry` がworker・依存patch・runtime scopeを順に戻す | global runtime cacheを使う経路ではない。各markerはscopeの通過証拠 |
| watermark相関 | `_WatermarkCompletions.synthesize` がfinallyでactive参照clear/reset、`bind_local_dependencies` がclass patchを復元 | receiptの保持だけを原因とする根拠はない。必須の相関検査は維持 |
| Irodori worker/engine | `local_worker.py` のshutdownでcache/engine close後にACK。`voice_engine.py:217` はruntime参照を切り、unloadを呼ぶ | ACK後区間を、その前のmodel unload自体の時間と混同しない |
| Irodori runtime | `inference_runtime.py:1648` でcache detach、model/tokenizer/codec削除、GC、device cache解放。watermarker属性は明示削除しないが、engine close帰還でruntime参照が解放される構造 | watermarkerのglobal保持や参照cycleは確認できず、明示削除の欠如だけでは不具合と判断しない |
| CPython thread終了 | `threading.py:1541` の `_shutdown` は登録済みthreading-atexit関数を呼び、non-daemonのtstate lockを待つ。`concurrent/futures/thread.py:23` はqueueへ終端通知後join | main帰還後に待ち得る。ただし実診断の残存Python thread・executorは未観測 |
| Python process終了 | `multiprocessing/util.py:323` の `_exit_function` がfinalizer、daemon停止、active children joinを実施 | 実経路で該当childが残った証拠はない。Jobのprocess数だけでpool待ちを推定しない |
| Torch compile pool | 固定 `torch/_inductor/config.py:996` は当該明示envのWindowsでcompile_threads=1。`async_compile.py:244` 以降のpool生成条件は満たさず、warm_poolもreturn | compile無効の今回経路でcompile pool終了待ちを積極候補から外す。登録関数の存在とpool稼働を区別 |
| tqdm monitor | 固定 `tqdm/_monitor.py:31` はdaemon、atexitは非joinのsignal。明示exitメソッドのjoinとは別 | 旧版一般論の「終了時monitor join」を今回の原因にしない |
| native計算 | Puella `_audio_snapshot` のCPU float32 clone/reduction、codecのDACVAE/Torch、SilentCipher `server.py` のSTFT/conv/resample | Pythonに見えないTorch/OpenMP等のnative threadは候補に残る。65eventsを特定poolに対応付ける証拠はない |
| Native回収 | `NativePeer.close` →同じcreatorのpoll。`Win32Backend` は `job.pump(0)`、pipeの非blocking completion、process/tree確認、全releaseへ進む | 明示的な5秒待ちや長いjoinは見当たらない。OS呼出し遅延・scheduler停止までは静的確認で除外できない |

Irodori／installed dacvae・SilentCipher・audiotoolsの対象生成経路から、直接生成するPython thread/executorは
確認できなかった。Transformersのmodel-loading poolやconversion threadはtokenizer-onlyの採用経路とは別である。
一方、compiled extension内のthread・native destructorはこの検索では網羅できない。
旧CPU/CUDA準備probeはモデルなしの終了対照として再利用するが、大波形・codec・透かし処理後の性能対照ではない。
旧stdlib Fakeはpython/conhost/pythonの3process構成だったため、実試験のactive3もML worker3個を意味しない。

## 再現した不備と最小修正

両方とも実診断がUNKNOWNになった原因とは別の、期限超過を成功扱いし得る潜在不備である。

1. shutdown ACK後、最後の `_poll()` 内で期限を越えて `returned=True` になると、
   loop先頭の検査だけではlate returnを成功採用していた。
   poll直後に同じ期限を再検査する。すでに物理帰還したtreeへの追加stopは不要だが、
   `audio_worker_timeout` と失敗履歴を残す。帰還済みの後の不要sleepも除き、
   期限内のreceiptをそのsleepだけで期限超過へ変えない。
2. bootstrap書込み完了pollがstart期限を越えた場合、`_start` はその期限を再検査せず
   次のpreload用予算へ移れた。`_send` 帰還直後に元のstart期限を検査し、
   遅れたbootstrapの後にpreloadを送らず同じbackendを回収する。
   startはbootstrap送信関数の帰還までを含むadmission予算である。

変更は `app/normal/native_peer.py` の既存検査2か所と不要sleepの条件化のみ。
timeout値、ACKと帰還の別予算、正常判定、所有権、stop/保存責任は緩和しない。
新しいowner・thread・watchdog・finalizer差替えは追加しない。

## Fake検証と独立レビュー

- 各期限をFake時計で直前・同時刻・直後に跨ぐ反例を追加。
  それぞれ修正前2 FAIL / 1 PASS、修正後は合わせて6 PASS。
  late return後の正常exitでも失敗履歴が残り、同じbackendの再closeでshutdown/stopを追加しないことを確認。
- stdlibだけのWindows Native Fakeで、main帰還後のnon-daemon waitとatexit waitを別々に構成。
  前者は `thread_waiting → main_returned`、後者は `main_returned → atexit_waiting` を記録。
  両方で既存期限超過、同一ownerのJob停止、exact帰還、EOF、全release、失敗履歴とshutdown1回を確認した。
  この2 PASSは原因候補の反例であり、実runtimeの遅延原因を再現した証拠ではない。
- Native・S10統合・S11 operator・限定GUI・Windows Native Fakeの最終関連回帰は166 PASS / 22.87秒。
  新期限6ケースとNative Fake8ケースを含む。Qの `final-regression.log` に保存した。
- Astra / High指定の独立レビューは原証拠・source・独立Fake probe・修正差分を照合し、GO、blockingなし。
  判定と対象hashはQの `independent-review.json` に記録する。

## 保持したものと次の条件

S=`C:\Users\aotog\Documents\Codex\worktrees\puella-s27-shutdown-return\Puella-Partner`、
Q=`S\outputs\s27-shutdown-offline-20261118`。
原証拠113件と過去5回の正式UNKNOWNは保持し、Qの `integrity-check.json` で照合する。
旧計画・approval・試験rootを新HEADで再使用しない。今回のFake生成物・probeはQ内の新規保存先だけを使う。
通常RealTTS NO-GO、SilentCipher正式許諾UNKNOWN、透かしskip禁止、upstream read-onlyを維持する。

今回修正した期限判定は、実際の終了を速くする修正ではない。実runtimeの自然終了と安定性は未検証のままである。
次の実診断が必要なら、単に同条件を反復する前に、Python thread/hook待ちとnative最終化を区別できる
観測対象・保存する最小情報・固定source/pins・停止条件を決め、新しい計画に対する実行承認を得る。
その観測実装・実診断は今回自動追加しない。

Task開始共有Usageは94%。終了Usage、実Model/Effort、最終commit、Git状態はQの `task-completion.json` に残す。
merge・push・branch削除は行わない。
