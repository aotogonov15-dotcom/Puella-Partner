# S27 Python終了phase・再生なし単回診断計画

2026-11-18、HERNEWWINGS。基準 `aca92c0a4bd6d176d90f3b544aeae7e61f1998f5`。
**今回のTaskは観測実装・オフライン検証・計画固定まで。実GPU・モデルロード・実TTS・再生は未承認。**
最終実行commitとplan SHA256はQの `trial-binding.json` に固定する。計画完成は実行承認ではない。

## 目的と観測の範囲

[既存の実診断](s27-shutdown-diagnostic2-result.md)はassembly正常帰還後に10秒期限を超えた。
[オフライン調査](s27-shutdown-offline-analysis.md)では具体的な終了処理を特定できず、
別件の期限判定漏れ2点を修正した。過去5回の正式UNKNOWNを保持し、今回の結果で書き換えない。

固定Windows CPython 3.11のS11 childにだけ、次の3到達点を追加する。
新しいthread/owner/watchdog、既存終了hookの差替え、thread強制終了は追加しない。

| marker | 登録・到達点 | 解釈できる範囲 |
| --- | --- | --- |
| `thread_shutdown_entered` | 正常assembly・`entry_returned`後、`threading._register_atexit`へ遅く登録 | 登録時点で先に存在したthreading終了callback／non-daemon joinより前の到達点 |
| `atexit_entered` | 同じ時点で通常atexitへ遅く登録 | 通常atexit段階へ到達。threading hookが例外で中断する場合もあり、全join正常完了の単独証明ではない |
| `atexit_tail` | child proof確認後、runtime importより前に通常atexitへ早く登録 | early/late間に登録された通常callbackの呼出し区間を通過。各callbackの成功、早期登録前のhook、全Python/native終了の証明ではない |

LIFO順序は登録済みcallbackに対するもの。後から他threadが登録するhookを含む全体の最初／最後とは呼ばない。
tail後も、先に登録済みのatexit callback、Python module/GC処理、native/DLL/OS最終化、親側の回収が残り得る。
既存のchild4点・Native snapshot・最後の成功pump時刻・exact handle/Job/EOF/release証拠もそのまま使う。
thread名・ID・stack・私有本文・モデル内容は記録しない。Python/native thread数を推測するcounterも追加しない。

## 記録故障と判定

新3点は固定schema、plan、phase、monotonic時刻、実callback呼出し順のsequenceだけを記録する。
同tickは許容するがsequenceで逆順を検出する。以前の時計観測はGetTickCount64、公称分解能15.625msであり、
同tickを経過時間ゼロと解釈しない。観測I/Oの時間も既存の帰還予算内に含まれる。

新markerは `.pending` へwrite-onceし、flush/fsync/closeが完了してから同じdirectoryの `.json` へ
Windowsの上書きしないrenameで公開する。失敗したpendingは削除しない。
callback全体はBaseExceptionを捕捉し、後続の既存終了hookやjoinを中断しない。
記録失敗後は後続markerの公開を控える。publish済みのfileは保存完了後の正の観測として親が独立確認する。
rename成功後に呼出し側が例外を受けた場合も、完全な公開済み記録自体を失敗へ読み替えない。
これはOS crash/power-lossまで含む永続化保証や、すべてのPython例外の監査ではない。

正常なNative物理帰還を得たPASS候補について、同じ親経路で既存4点＋新3点をbounded readし、
schema/plan/phase/finite時刻/順序/sequence/pending残留を検証する。
exit0でも欠落・破損等は `s11_evidence_failed` のUNKNOWNとなる。所有資源の回収を先に完遂する。
すでにtimeout・request失敗等でUNKNOWNの終了では部分観測を保持し、予定どおりの欠落を新たな記録故障と断定しない。
後の全回収や記録到着で早期UNKNOWNをPASSへ変更しない。

| 得られた最後の観測 | 次に絞る区間／留意点 |
| --- | --- |
| `entry_returned`まで | late登録・main帰還・threading開始まで、または観測故障。欠落だけで停止地点を断定しない |
| `thread_shutdown_entered`まで | threading終了callback／non-daemon待ち、または後続観測故障 |
| `atexit_entered`まで | early/late間の通常atexit callback、またはtail観測故障 |
| `atexit_tail`まで・exact帰還なし | 残るPython終了処理／native最終化／OS帰還／親の回収。特定DLLやnativeのみへは断定しない |
| 7点整合＋期限内正常exact帰還＋他の既存合格条件 | 今回1回のPASS候補。過去UNKNOWNや終了時間の安定性保証とは別 |

## 承認後の実行範囲と停止条件

同じS11/S24 operator・SafeSinkを使用する。RTX 5070 Tiの同一child内identity/BF16確認後、
worker1、モデルpreload最大1、base/no_ref claim最大1、固定短文の実TTS生成最大1、shutdown最大1。
model/codecはCUDA/BF16、16 steps、seed1234、候補1、参照音声/LoRAなし。
生成固有の計算・透かし経路を通過した後の終了を調べるため実生成1件を含める。
実再生0、音声device接続0、外部API0、自動再試行0、fallback0。音量確認や追加GPU小演算は不要。

透かしencode・波形検査・返却相関を必須とし、skipしない。SilentCipher正式許諾UNKNOWN、
通常RealTTS NO-GOを維持し、将来の承認も非公開ローカル実験の限定範囲とする。
合成MAIN1/turn1を同じController/StorageWorkerで保存し、SafeSink受領後にsource所有WAVを解放する。

期限はstart10/preload180/prepare60/generate180秒、shutdown応答待ち10秒とACK後帰還待ち10秒を維持。
`aca92c0` の期限再検査も使う。全体600秒は追加受付・停止要求の期限であり、物理終了保証ではない。
不一致・予定外要求・生成/透かし/保存/証拠の失敗や不明・期限超過では既存の停止・回収へ進む。
2秒通知は非最終WAITING。期限超過後は当該Jobを停止し、exact tree/EOF/全releaseまで同じcreatorが保持する。
同一workerのcleanup再確認は既存の最大1回。追加生成・新worker・shutdown再送は行わない。
外側からの親強制停止が必要なら、その時点のexact identityと影響を示して別途判断を求める。

## 固定化・証拠・検証

S=`C:\Users\aotog\Documents\Codex\worktrees\puella-s27-shutdown-return\Puella-Partner`。
Q=`S\outputs\s27-finalization-preparation-20261118`、T=`S\outputs\s27-finalization-20261118-once`。
**準備ではTを作成しない。** Qに未承認plan/binding、全decisionがFalseの承認雛形、builder/verifier、
期待inventory、Fakeログ・独立レビュー・Usage/完了記録を保存する。承認済みwrapperは今回作らない。

Tは将来の承認後のみ作成し、`evidence/`にauthority・親子の単回要求・child7点とpending・Native snapshot・
WAITING/result/closureを保存する。DBは `chat/conversations/conversations.sqlite3`。
全closure後にread-only/immutableで保存内容を照合し、WAV残存・物理帰還・operator返却を確認する。
原証拠と後の分析を分け、旧PC・移行保全・旧trial/approvalは変更しない。

非app runtime期待値は前回のpin・承認実行証拠へ結び付けて再利用し、今回の全runtime再測定とは扱わない。
現appはfresh hash、観測moduleは必須pin。従来と同一のoperatorが将来の実行直前に
全runtime file-set/bytes/hash/link・全pins・clean HEAD・当日承認・未使用rootを照合し、不一致なら開始しない。

Fakeでは登録/記録故障、実呼出しsequence、同tick、親の欠落/破損→UNKNOWNを検証する。
stdlib Nativeでは正常終了、thread待ち、通常atexit待ち、全3点後の別hook待ちを区別し、exact回収を確認する。
これは実runtimeの原因・性能・透かしdecode・音質の確認ではない。最終件数と独立判定はQの完了記録を参照する。
Task開始共有Usageは97%。終了Usage・実Model/Effort・最終commitも同記録へ残す。merge・push・branch削除は行わない。
