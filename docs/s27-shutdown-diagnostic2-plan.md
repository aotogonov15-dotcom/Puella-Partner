# S27 entry帰還・event最終進行の単回診断計画

2026-11-18、HERNEWWINGS。基準は `c78a63eabbd2a7b77351a9f66f022120aeb4f073`。
**今回は計画準備のみ。実GPU・CUDA初期化・モデルロード・実TTS・再生・外部APIの実行は未承認。**
既存の[診断結果](s27-shutdown-diagnostic-result.md)と、その実行後に追加した観測2点を利用する。
製品コード、owner、timeout、成否判定、停止・保存契約は今回変更しない。

## 目的と再利用する根拠

前回は全context復元後にACKから10秒で期限超過し、既存Job停止後0.125秒でexact帰還した。
debug eventはACK時398件からabort時462件へ64件増加したが、その時間配置は分からなかった。
正式UNKNOWN、原result/closure、使い切った試験rootは保持し、新しい計画で上書きしない。

- `entry_returned`：S11 mainが `assemble_entry` の正常帰還後に記録する。
  以前の `runtime_released` marker保存とcalleeの帰還を通過した正の証拠になる。
  新marker自身の同期I/O、mainの帰還、interpreter/OS終了の完了は証明しない。
- `last_debug_event_pumped_at`：親creatorが既存pumpを成功させた後の単調時刻。
  初期値None、空poll・pump失敗で更新しない。eventの発生時刻や種類、childの処理進捗ではない。
- 同じsourceに対する前回の関連113件＋UNKNOWN/証拠故障21件、計134 PASSと独立GOを、
  現ファイルのhash一致を確認して再利用する。今回は同じ製品テストを形式的に繰り返さない。
- 時計は既存のmonotonicを使う。前回のbase Python観測はGetTickCount64、公称分解能15.625ms。
  同tickを処理時間ゼロとせず、event数やmarkerだけでphysical returnを代替しない。

## 期待する観測と解釈

結果をあらかじめ成功・失敗のどちらかに誘導せず、次の分岐を記録する。

| 観測 | 切り分けられること／残る限界 |
| --- | --- |
| `runtime_released` と `entry_returned` が両方ある | 旧最終marker保存・assembly帰還を通過。残る候補は新marker I/O、mainの帰還時処理、Python/native/DLL最終化等 |
| `runtime_released` があり `entry_returned` がない／不正 | 旧最終marker I/O、assembly帰還時処理、例外、新markerの記録故障が候補。欠落だけで特定の地点に停止したとは断定しない |
| ACK→abortでevent数が増え、最後の成功時刻が得られる | `last_debug_event_pumped_at - ACK時刻` と `abort時刻 - last_debug_event_pumped_at` を親process内で報告。進行が早期に終わったか、期限直前まで続いたかを具体的な値で整理 |
| event数が増えない／最終時刻がNone | 増分0と、成功pump未観測のNoneを区別して保持する。正の件数があるのに時刻Noneなら時刻観測の未確認・不整合として扱い、通常の未処理へ読み替えない。未処理event不在やchild停止の証明にはしない |
| 期限内に自然帰還し全合格条件を満たす | 今回の1回のPASSとして記録。過去UNKNOWNの変更、原因解消・安定性保証にはしない |
| 期限超過・証拠故障・結果不一致 | UNKNOWNを保持し、同じownerで回収を続ける。後着closureは別証拠。追加生成しない |

Nativeのstarted/shutdown_ack/return_wait/abort_wait/returned、childの既存3marker＋entry_returnedを照合する。
abort前のsnapshotとJob停止後のsnapshotを分ける。停止後の最後のevent時刻を、期限前の進行証拠として用いない。
event種類・全時系列・空poll回数・stackは今回も取得せず、特定の最終化処理までは確定しない可能性がある。

## 次回に承認を求める実行範囲

[既存の再生なし計画](s27-shutdown-diagnostic-plan.md)と同じS11/S24 operator・SafeSinkを使用する。
RTX 5070 Tiの同一子process内GPU identity/BF16確認、model/codecともCUDA/BF16、
worker1・preload最大1・base/no_ref claim最大1・固定短文生成最大1・shutdown最大1。
16 steps、seed1234、候補1、参照音声/LoRAなし。生成後の終了経路を調べるため実生成1件を含める。

透かしを必須とし、正常encodeと波形検査・返却相関を維持する。SilentCipher正式許諾UNKNOWN、
非公開ローカル実験の限定範囲、通常RealTTS NO-GOを維持する。
合成MAIN1・turn1を同じ保存担当で保存し、SafeSinkで受領、source解放後に所有WAVを削除する。
**実再生0・音声device接続0・外部API0・自動再試行0。** 音量確認や追加CUDA小演算は不要。

期限はstart10/preload180/prepare60/generate180秒、shutdown応答待ち10秒とACK後帰還待ち10秒を別々に維持。
全体600秒は追加受付と停止要求の期限で、物理終了の保証ではない。2秒通知は非最終WAITING。
不一致・予定外要求・生成/透かし/保存/証拠の失敗や不明・期限超過では中止し、既存の停止・回収へ進む。
ACK後10秒超過では当該Jobを停止するが、回収成功でUNKNOWNをPASSに変更しない。
外側からの親強制停止が必要なら、その時点のexact identityと影響を示して別途判断を求める。

## 固定化と証拠保存先

S=`C:\Users\aotog\Documents\Codex\worktrees\puella-s27-shutdown-return\Puella-Partner`。
Q2=`S\outputs\s27-shutdown-diagnostic2-preparation-20261118`、
T2=`S\outputs\s27-shutdown-diagnostic2-20261118-once`。**準備ではT2を作成しない。**

- Q2：builder/operator/verifier、固定plan/binding、期待runtime inventory、全decisionがFalseの承認雛形、
  候補検証・レビュー・完了/Usage記録。最終実行SHA・plan hash・pin件数は `trial-binding.json` が正本。
- T2（承認後のみ）：`evidence/`にauthority・単回消費・親子要求・child4 marker・Native snapshot・
  WAITING/result/closureをwrite-once保存。合成DBは `chat/conversations/conversations.sqlite3`。
  全closure後にDBをread-only/immutable照合し、所有WAV解放・exact帰還・operator返却との整合を確認する。
- 非app runtimeの期待file-set/bytes/hash/link記録は、前回計画のmanifest pinと承認実行証拠へ結び付けて再利用する。
  今回の全runtime再測定とは扱わない。現appは新規hashで固定し、direct pinsとレビューsourceを照合する。
  **将来の実行直前には既存operatorが全runtimeのfile-set/hash/linkと全pinsを照合する。**
  検査対象や実行gateを緩和せず、差異があれば開始しない。OS/driverとlocal-only通信抑止の既存信頼範囲も同じ。
- 旧4回の正式UNKNOWNと全原証拠、旧Q/T・approval・manifestはread-only。新しい実行承認を作らず、
  本計画の同じSHA/hashに対する実行当日の明示承認を待つ。変更が必要なら差分を示して固定し直す。

準備のsourceは `c78a63e`、最終実行HEADは本計画の文書commitを含むSHAとなる。private資産・inventoryはGitへ入れない。
merge・push・branch削除は行わない。実Model/Effort、Task前後の共有Usage、再利用と今回検証の区別はQ2の完了記録に残す。
