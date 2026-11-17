# S27 再生なし単回shutdown診断計画

2026-11-18、HERNEWWINGS。**実行前の確認用計画であり、実GPU・モデル・生成の承認は未取得。**
[帰還遅延調査](s27-shutdown-return-investigation.md)の観測を使い、shutdown ACK後の遅延区間を絞る。
基準コードは `28d5d5584a050bf6dc9f18fd3352e6607d5439d3`。今回は製品コードを変更せず、
既存S11/S24の再生なしoperator、現在の終了判定、追加済みchild/Native観測を使う。

## 実行範囲

| 項目 | 固定する内容・必要性 |
| --- | --- |
| GPU/runtime | 既設専用環境のRTX 5070 Ti、CUDA ordinal 0のUUID/名前/BF16を同一子process内で確認。model/codecともCUDA・BF16。別のCUDA小演算やNVML診断は追加しない |
| モデルロード | 1 worker・preload最大1回。Irodori-TTS-500M-v3と既存codec/tokenizer/SilentCipherを既定の同一経路でロード。新規download・依存導入・fallbackなし |
| 生成 | base/no_ref claim最大1回、既存S11固定短文を最大1件。16 steps、seed1234、候補1、参照音声・LoRAなし。生成後の終了経路を再現するためロードだけでは終えない |
| 透かし | SilentCipherのencode完了・波形検査・返却波形相関を必須とし、skipしない。正式許諾UNKNOWNと通常RealTTS NO-GOを維持。承認時には従来どおり非公開ローカル実験に限定する |
| 保存・受領 | 新規合成MAIN1件・turn1件を同じController/StorageWorkerで保存。SafeSinkがWAVの構造/hashを検査し、source解放後は既存契約どおりWAVを削除する |
| shutdown | 最大1要求。同じcreatorがJob・全exact process・pipe・handleの帰還まで所有する。既存の同一worker cleanup再確認は必要時のみ1回で、新規workerやshutdown再送ではない |
| 再生・API | **実再生0、音声device接続0、外部API0**。NormalWindowや実playerへ接続せず、既存の再生なしS11 operatorを用いる。OS/ヘッドホンの音量確認は不要 |
| 再試行 | 試験開始枠は1回だけ。失敗でも枠を戻さず、追加生成・再起動・追加試験は別承認 |

過去の再生なし実試験でもACK後約9.88秒の帰還待ちがあったため、GUI実再生を再実行せずにこの経路を選ぶ。
直前の実再生試験と同じ遅延を必ず再現する保証はなく、1回で原因が確定しない場合も証拠をそのまま残す。
根拠は [再試験結果](s27-real-tts-retrial-result.md)、[実再生結果](s27-aw920h-playback-result.md)、
[終了判定](s27-closure-verdict-and-playback-plan.md)、[operator](../app/s11/operator.py)、[gate](../app/s11/gate.py)。

## 期限・停止・判定

- 既存budgetはstart 10秒、preload 180秒、prepare 60秒、generate 180秒。
  shutdown応答待ち10秒とACK後の物理帰還待ち10秒は別々で、どちらも延長しない。
- 試験全体600秒は追加受付を閉じ停止要求する期限であり、物理終了時刻の保証ではない。
  事前のread-only inventory照合時間は試験開始前。2秒通知は従来どおり非最終WAITINGとする。
- 事前のSHA・pin・runtime・GPU identity不一致、既使用root、予定外要求、生成/透かし/WAV/保存の
  失敗・不明、証拠I/O故障、期限到達では中止し、追加生成しない。実行済みならUNKNOWNを保持し、
  同じownerの既存停止・回収処理を継続する。
- ACK後10秒超過時は既存 `abort_and_wait` が当該Jobを停止して回収する。その場合、
  後に全processが帰還しても正常終了PASSにしない。ACK・論理exit event・EOF・窓の消失だけでは帰還を認定しない。
- 親の外部強制終了等が必要なら、その時点のexact identityと影響を示して別途判断を求める。
  過去のPIDや停止許可は再使用しない。旧PC・保全データ・upstream・既存試験証拠は変更しない。
- 成否はresult、closure、operator返却、Native exact return、閉鎖後DBのread-only照合を合わせて判断する。
  SafeSinkのstarted/completedは受領イベントであり、実再生成功ではない。

## 観測と保存先

作業rootは `C:\Users\aotog\Documents\Codex\worktrees\puella-s27-shutdown-return\Puella-Partner`（S）。

- 承認前準備Q：`S\outputs\s27-shutdown-diagnostic-preparation-20261118`。
  `trial-plan.json`、`trial-binding.json`、`frozen-runtime.json`、`operator_candidate.py`、
  全decisionがFalseの`approval-unapproved.json`、候補検証・レビュー・今回のUsage記録。
- 承認後の未使用試験root T：`S\outputs\s27-shutdown-diagnostic-20261118-once`。
  **準備段階ではTを作成しない。** `evidence/` にchild固定3marker、Native各phase、
  start/authority/要求回数、WAITING/UNKNOWN/result/closureをwrite-onceで保存する。
  合成DBは `T\chat\conversations\conversations.sqlite3`。終了後にread-only/immutableで検査する。
- 終了区間は `worker_returned → dependencies_released → runtime_released` とNative側の
  `shutdown_ack → return_wait → returned / abort_wait` を照合する。
  Nativeの単調時刻、累積debug event数、cached Job accounting、有限process状態も使う。
  marker欠落とphase未到達を同一視せず、観測I/O負荷を含めて解釈する。
  `runtime_released`はcontext復元後を示し、entry全体・interpreter・OS終了の証明ではない。
- 過去3回の正式UNKNOWNと原証拠はread-only。今回の結果は別root・別計画の新規記録にする。

## 実行前の照合と承認

code/docのlocal commit後、既存builder/operatorをQへ最小適応して、最終実行SHA、plan hash、
10資産とcode/DLLのdirect pin、runtimeの全file-set/bytes/hash/link数を固定する。
実行SHA・plan hash・件数は `Q\trial-binding.json` を正本とする。private資産やinventoryをGitへ入れない。
CPU04/CUDA02は過去の準備記録として参照し、今回の実測にしない。既存親venvのhardlink許容範囲は変えない。
旧計画と旧当日承認は流用せず、今回の同じSHA/plan・実行当日の明示承認を受けてから一回だけ呼び出す。
runtime通信抑止は既存local-only guardの信頼範囲で、OS全通信遮断の保証には拡張しない。
必要な環境修復や計画変更が生じたら実行前に止め、差分と承認範囲を再確認する。

本準備の検証・レビュー・Model/Effort・Task前後の共有UsageはQの完了記録とユーザー向け報告へ記録する。
merge・push・branch削除、実GPU/CUDA・モデルロード・実TTS・実再生・外部APIは本準備では行わない。
