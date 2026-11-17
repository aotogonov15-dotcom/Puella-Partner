# S27 再生なし単回shutdown診断結果

2026-11-18、HERNEWWINGS。本人が承認した[固定計画](s27-shutdown-diagnostic-plan.md)を1回実行した。
**実生成・保存は完了したが、ACK後10秒の帰還期限超過で正式UNKNOWN。正常終了PASSではない。**
既存Job停止後にexact資源と全担当の物理回収を確認した。過去3回のUNKNOWNも維持する。

## 実行範囲と照合

- 実行SHA：`51b013eab87c09ed47b3797eb904fc1cfe4fc4b4`。
  plan SHA256：`7047bc9ce8000588c97b137de084fdf00270cfd1bb0c5ef1e598bda56c52b256`。
- 同SHAのclean Git、当日承認、未使用root、62 pins、57,455ファイルのruntime inventoryを
  既存candidate内で直前照合してから試験を開始。parentは既存アプリvenv、childは固定専用venv。
- GPU identity/BF16確認後、RTX 5070 Tiでworker/preload/base claim/generate/shutdown各1回。
  固定S11短文、16 steps、seed1234、候補1、透かし維持。fallback・自動再試行なし。
- **実再生0・音声device接続0・外部API0**。同じController/StorageWorkerとSafeSinkを使い、
  MAIN1・turn1のSUCCEEDED保存、WAV構造とhashの受領を確認した。
- WAVは48 kHz、mono PCM16、170,880 frames（3.56秒）、341,838 bytes。
  SHA256は `ddf1ef02ef754273d1e2053867e7a7bcbcd9e936f896da82bc33ff367b187d2d`。
  encode完了と波形変更・相関の必須検査を通過した証拠であり、独立decodeや音質の確認ではない。
- 閉鎖後DBのread-only/immutable検査でintegrity ok、MAIN1・turn1・SUCCEEDED1・固定本文一致1。
  DB hashは照合前後不変。source解放後のWAV残存0。会話本文・音声・モデルをGitへ追加していない。

## 遅延区間と終了証拠

以下は新しいNative snapshotの単調時計に基づく。ファイル更新時刻だけの過去測定と区別する。

| phase | close開始から | 処理済みdebug event累積数 | 観測 |
| --- | ---: | ---: | --- |
| started | 0秒 | 398 | 物理帰還前 |
| shutdown_ack / return_wait | 約2.422秒 | 398 | ACKあり、direct/tree/両EOFは未成立 |
| abort_wait | 約12.422秒 | 462 | ACK後10秒超過、`audio_worker_timeout` |
| returned | 約12.547秒 | 466 | Job停止後0.125秒でexact帰還、exit 124 |

childの `worker_returned`、`dependencies_released`、`runtime_released` はすべて記録された。
値は同じmonotonic tickで、親ACKの値とも一致した。使用するbase Pythonの時計情報をread-onlyで確認すると、
`monotonic` は `GetTickCount64()`、公称分解能0.015625秒だった。同tickを処理時間ゼロとは扱わない。

したがって今回の待ちは、**全contextを復元した後からNativeのexact帰還までの区間**へ絞れた。
ただし最後のmarkerはwrite-onceの前に時刻を採取するため、その同期I/Oの完了、
`assemble_entry`の帰還時のlocal参照解放、S11 mainの帰還、Python/native/DLLの最終化のどこかまでは分離できない。
markerやACKはOS帰還の代用にならない。

ACKからabortまでに処理済みeventは**64件増加**した。event種類・発生/処理時刻の分布、空poll回数は未記録。
数千件のeventを処理した証拠はなく、単純なevent件数だけで10秒を説明できない。
一方でdebug servicingの影響全体を除外したわけではない。特定のPython/native終了処理を原因とは断定しない。

期限超過時のcached Job accountingはtotal4/active3。最終exact証拠は4件すべてwait0、Job active0、
exitは124が3件・0が1件、例外証拠既知で0件、stdout/stderr EOF・writer完了だった。
Controller/audio/storageもすべてclosed、evidence_failed=false、全体600秒期限超過なし。
同一workerのcleanup再確認1回で回収し、新しいworker・shutdown・生成は行っていない。
親launcherはWaitForExit後exit2。親2件とJob4件のPID不在も補助観測として確認した。
外側からの追加強制停止は不要だった。

result、closure、operator返却は `UNKNOWN / s11_close_failed` で一致した。
resultの `owner_retained=true` は早期UNKNOWN時点の記録としてそのまま保持し、
後の全closureによって書き換えない。今回も自然な正常終了を証明したものではない。

## 実行後のオフライン補強

根拠を伴う性能修正はまだなく、timeout・停止・保存・所有権・成否判定は変更しない。
残る区間の切り分けに必要な観測2点をオフラインで補強した。

- S11 mainの `entry_returned` は、`assemble_entry` が正常に戻った後だけ記録する。
  既存最終markerの保存とcallee帰還を確認する地点であり、この新marker自身のI/O、
  mainの帰還やinterpreter/OS終了はまだ別である。元例外は保持し、観測故障は固定例外でnonzeroへ伝える。
- Nativeの `last_debug_event_pumped_at` は、既存pump成功後に同じ親laneの単調時刻を保持する。
  未観測はNone、空poll・pump失敗で更新しない。event発生時刻ではなく処理成功の観測時刻である。
  追加query・owner・thread・履歴bufferは作らず、この値でもphysical returnを代替しない。

修正前の狭い反例は5 FAIL / 1 PASS、修正後6 PASS。
`test_s10_native.py` と `test_s11_gate.py` の関連回帰113 PASS、
`test_s11_operator.py` のUNKNOWN/証拠故障重点回帰21 PASS、異なるcaseを合わせて134 PASS。
ログはQの `post-trial-offline/`。このFake結果を今回の実試験へ遡って適用しない。
実行済み証拠は3 markerのままで、新形式へ書き換えていない。
実Native・GPU・モデル・実TTS・再生の追加実行はなく、製品全件テストも重複実施していない。
観測差分もAstra / High指定の独立レビューでGO、blockingなし。
`post-trial-offline/independent-review.json` に4ファイルのSHA256と判定を保存した。
これは新観測の実runtime検証ではなく、次の別承認試験に向けたオフライン検証である。

## 証拠・未確認事項

Sは今回のworktree `C:\Users\aotog\Documents\Codex\worktrees\puella-s27-shutdown-return\Puella-Partner`。
T=`S\outputs\s27-shutdown-diagnostic-20261118-once`、Q=`S\outputs\s27-shutdown-diagnostic-preparation-20261118`。
Tの26原証拠、Qの`b-operator-return.json`、`live-verification.json`、`live-shutdown-analysis.json`、
`clock-observation.json`、`live-process-return-check.json`を保持する。
過去60ファイルと今回26ファイルの原証拠は、実行後の補強・検証後もhash不変を確認した。
照合記録はQの `live-integrity-check.json`。
独立Astra / High指定レビューは原証拠・計画・回数・終了・訂正後の解釈を照合し、GO、blockingなし。
`live-independent-review.json`を参照する。DB再openや全runtime再hashをレビューのために重複実施していない。

具体的な最終化処理の原因、終了時間の安定性、実取消、長文/連続生成、聴感品質、透かし独立decodeは未確認。
通常RealTTS NO-GO、SilentCipher正式許諾UNKNOWN、透かしskip禁止、upstream read-onlyを維持する。
今回の計画/root/単回枠は消費済み。追加実生成には、修正後SHAと新しい計画・rootを示す別承認が必要。
旧計画を新しいHEADで再使用しない。

Task開始共有Usageは90%。終了Usage、実Model/Effort、最終local commitとGit状態は
Qの`live-task-completion.json`と完了報告へ記録する。merge・push・branch削除は行わない。
