# S27 entry帰還・event最終進行の単回診断結果

2026-11-18、HERNEWWINGS。承認された[固定計画](s27-shutdown-diagnostic2-plan.md)を1回実行した。
**実生成・保存は完了したが、ACK後10秒の帰還期限超過により正式UNKNOWN。**
既存Job停止後に全対象の物理回収を確認した。今回と過去4回の正式UNKNOWNは変更しない。

## 実行と保存

- 実行commit：`820a0620d1ecf5b98d40a23a586355521172134c`。
  plan SHA256：`ed41d1ddcaf8f11305bfeacf6b0cce508bbe86e4c257e32a4aed3bbad6956a6c`。
- clean HEAD、当日承認、未使用root、79 pins、57,455ファイルのruntime file-set/hash/linkを
  既存operatorが直前照合してから開始。準備時の期待値再利用と今回の実行前照合を区別する。
- RTX 5070 Tiの同一child内identity/BF16確認後、worker・preload・base claim・生成・shutdown各1回。
  固定短文、16 steps、seed1234、候補1、参照音声/LoRAなし。追加生成・自動再試行なし。
- 透かしencode、波形検査、返却相関を通過し、SafeSink受領1件。
  WAVは48 kHz、mono PCM16、170,880 frames（3.56秒）、341,838 bytes。
  SHA256：`ddf1ef02ef754273d1e2053867e7a7bcbcd9e936f896da82bc33ff367b187d2d`。
  これは独立decodeや聴感品質の確認ではない。
- Controller/audio/storage全closure後にDBをread-only/immutableで照合し、integrity ok、
  MAIN1・turn1・SUCCEEDED1・固定本文一致1。DB hashは前後不変、所有WAV残存0。
- **実再生0・音声device接続0・外部API0**。非再生operator・SafeSink・固定local経路で実施。
  音声・本文・モデル・inventoryはGitへ追加しない。

## 追加観測による切り分け

親process内のmonotonic値から計算した。event時刻は成功したpumpの後に採取する処理時刻であり、
eventの発生時刻やchildの処理進捗ではない。

| phase | close開始から | event累積数 | 最後の成功pump時刻 |
| --- | ---: | ---: | ---: |
| started | 0秒 | 399 | 197045.468 |
| shutdown_ack / return_wait | 1.891秒 | 399 | 197045.468 |
| abort_wait | 11.891秒 | 464 | 197053.109 |
| returned | 12.016秒 | 468 | 197058.234 |

ACKのmonotonic値は197048.234、abortは197058.234、returnedは197058.359。
ACKからabortまでに成功pumpは**65件増加**し、最後の成功は**ACK後4.875秒**だった。
残り**5.125秒には新たな成功pumpの記録がない**。停止後の4件はこの期限前の値に混ぜない。
後半に空pollを続けていた、未処理eventが存在しなかった、childだけが停止していた、とは証明しない。
eventの種類・全時系列・空poll回数・stackは取得していない。

childは `worker_returned`、`dependencies_released`、`runtime_released`、新しい `entry_returned` を記録した。
4点ともmonotonic値197048.234。同tickは処理時間ゼロではなく、既存時計観測の公称分解能は15.625ms。
**以前の最終marker保存と `assemble_entry` の正常帰還を通過した**ことを確認できた。
残る候補区間は `entry_returned` 自身の同期I/O、S11 mainの帰還時処理、Python/native/DLLの最終化、
親Nativeの帰還観測・回収である。markerを物理終了へ読み替えず、特定の最終化処理を原因と断定しない。

## 正式判定と物理回収

ACK後10秒で `audio_worker_timeout`、operator/result/closureは `UNKNOWN / s11_close_failed` で一致。
abort時cached accountingはtotal4/active3、direct/tree/両EOFは未成立だった。
既存のJob停止後0.125秒でexact4件すべてwait0、Job active0、exit 124が3件・0が1件、
exception証拠既知で0件、stdout/stderr EOF・writer完了を確認した。
Controller/audio/storageはすべてclosed、evidence_failed=false、全体600秒期限超過なし。
同一workerのcleanup再確認で回収し、shutdownや生成を追加していない。

親launcherはWaitForExit後exit2、親2件とJob4件のPID不在も補助観測で確認した。
外側からの親強制停止は不要。早期resultの `owner_retained=true` はその時点の記録として保持し、
後着closureによって書き換えない。物理回収完了は自然な正常終了PASSを意味しない。

## 証拠・レビュー・残件

S=`C:\Users\aotog\Documents\Codex\worktrees\puella-s27-shutdown-return\Puella-Partner`。
Q2=`S\outputs\s27-shutdown-diagnostic2-preparation-20261118`、T2=`S\outputs\s27-shutdown-diagnostic2-20261118-once`。
T2の27原証拠とQ2の `b-operator-return.json`、`live-verification.json`、`live-shutdown-analysis.json`、
`live-process-return-check.json` を参照する。原証拠と機械計算・解釈を分離した。
過去86件＋今回27件の原証拠はhash不変。Q2の `live-integrity-check.json` に記録した。
独立Astra / High指定レビューは証拠整合・分析についてGO、blockingなし。
判定・範囲はQ2の `live-independent-review.json` に保存した。正常終了の合格判定ではない。

今回の製品コード・timeout・owner・停止・保存・成否契約の変更は0件。
同じsourceの既存134件Fake PASSを再利用し、形式的な全件回帰や追加実試験を行わない。
今回のオフライン照合では回数、判定、closure、DB、exact帰還、原証拠hashと観測の計算を検証した。

具体的な終了遅延の原因、自然終了時間の安定性、実取消、長文/連続生成、音質、透かし独立decodeは未確認。
次に原因調査を進める場合は、固定依存の終了hook・thread/process所有者・同期waitをオフラインで対応付ける。
同条件の実再試行やtimeout延長を今回の証拠だけで正当化しない。
通常RealTTS NO-GO、SilentCipher正式許諾UNKNOWN、透かしskip禁止、upstream read-onlyを維持する。
今回の計画/root/単回枠は消費済み。追加実生成は新計画と別承認が必要。

Task開始共有Usageは94%。終了Usage、実Model/Effort、最終local commitとGit状態は
Q2の `live-task-completion.json` と完了報告へ記録する。merge・push・branch削除は行わない。
