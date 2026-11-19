# S27 完了引継ぎ

2026-11-19、HERNEWWINGS。**S27は固定GUI受入試験の技術PASSをもって完了。** 適用範囲は、承認済みのローカルruntime・GPU・出力先・固定短文での単回試験。発話末尾の自然さと、AW920H BTでの最後のサンプルの出音・バッファ排出は品質課題として残る。

## 固定GUI受入の成立条件と実測

実行commitは `b3e1dad1ab04546d9f54a413c179f74667caa69e`。計画SHA-256は `17810b2e381279986f0e66eb07faf80a3e503e77356dbcb9e175166844df244c`。開始前にruntimeと資産の固定値、未使用の出力先、本人の限定承認を照合。AW920H BTをWindowsの既定出力として端末IDを確認し、Windows音量10%、アプリgain 0.05、本人確認済みの低音量で実施した。RTX 5070 Ti、CUDA ordinal 0、BF16でモデルロード1回、固定短文生成1件、実再生1回。 [受入計画](s27-gui-acceptance.md) · [実行完了記録](../outputs/s27-gui-acceptance-preparation-20261119/live-task-completion.json)

- **生成と再生**。透かしencodeと返却波形の相関を検査したWAVを1件受領。同じ再生IDで `admitted → started → terminal(completed) → released` を確認した。本人は音が聞こえ、末尾の切れ方が少し不自然かもしれないと報告した。Qtの完了・解放記録からヘッドホンへの末尾の到達は判定できない。 [GUI最終判定](../outputs/s27-gui-acceptance-20261119-once/evidence/result.json) · [再生・聴感の照合](../outputs/s27-gui-acceptance-preparation-20261119/live-verification.json)
- **保存**。試験専用SQLiteを閉鎖後にimmutable・読み取り専用で照合し、MAIN 1件、所定の `SUCCEEDED` turn 1件、integrity正常、外部キー違反0、照合前後のDBハッシュ一致。プレイヤーと音声の保有参照が解放され、所有WAV残存0。 [保存・解放の照合](../outputs/s27-gui-acceptance-preparation-20261119/live-verification.json)
- **期限内の自然終了**。shutdown開始→ACKは0.188秒、ACK→物理帰還は0.859秒、合計1.047秒。同じcreatorが直接プロセスを含むJobの4プロセスについて、保持した各ハンドルのwait 0とexit 0を照合した。Job active 0、stdout・stderrのEOF、writer完了、Controller・音声・保存担当の閉鎖を確認。強制回収0。両待ちの期限は各10秒、全体期限は600秒。 [Native帰還の原証拠](../outputs/s27-gui-acceptance-20261119-once/evidence/native-close-returned.json) · [終了証拠](../outputs/s27-gui-acceptance-20261119-once/evidence/closure.json)

## 終了遅延対策と再利用できる成果

- 保存済みETWでは、期限超過した実workerのACK後に複数のDLLの `DLL_PROCESS_DETACH` 配下で `RtlFreeHeap` のCPUサンプルが集中した。分析で扱った区間の4,618サンプル中4,557件に該当フレームがあった。関与した個別の割当てやDLLの不具合は未特定。Native Fakeで同じdebuggerとJobを保ち、子の `_NO_DEBUG_HEAP=1` で診断用ヒープの対象ビットが0になり、合成ヒープ解放ケースのACK後帰還が約0.73–0.75秒から0.031–0.032秒に短縮した。期限超過の対照ケースは失敗を保持して回収した。 [ETW分析](../outputs/s27-etw-design-reassessment-20261119/etw-agent/analysis.md) · [Native Fake比較](../outputs/s27-etw-design-reassessment-20261119/heap-agent/summary.json) · [独立設計評価](../outputs/s27-forward-review-20261119/review.md)
- 設定の適用は承認済みS27試験の子起動ツリーに限定した。実workerのデバッガ有効と対象ビット0、PID・作成時刻を帰還証拠と照合した。固定GUI受入と再生なし単回診断の両方が期限内に自然終了した。診断用ヒープ検査が減るため、他の走行条件での安定性や実runtimeでの設定単独の効果量は未確認。 [子の実効値](../outputs/s27-gui-acceptance-20261119-once/evidence/worker-debug-heap.json) · [単回診断の帰還照合](../outputs/s27-audio-tail-diagnostic-20261119-r1-preparation/live-verification.json)
- 後続の限定試験では、S11/S24の固定計画・SafeSink・限定GUI経路、Native FakeとS9 Fakeの終了回帰、原証拠の照合を再利用できる。S9 Fakeではshutdownを試みる前の予期しない子の終了を失敗として保持する。終了契約は停止要求、shutdown ACK、期限内の物理帰還をそれぞれ記録し、同じcreatorがJob・パイプを回収する。判定は公開済み `closure.json` のハッシュで最終 `result.json` に結び、期限を越えた試験の正式UNKNOWNは後着の回収成功後も保持する。 [証拠公開・照合](../app/s11/evidence.py) · [S9 Fake回帰](../tests/test_s9_tts_worker.py) · [Native Fake回帰](../tests/test_s27_native_windows.py)

## 音声終端とWAVの現存確認

再生なし単回診断の実行commitは `59a3de873006d8266a7ddc1501ed176ebd18c94a`、計画SHA-256は `4148777fd5f06836e60c775de22f8d31def37d752abe7d1d0d89cee3556cc82c`。同じ固定短文を1件生成し、デコード直後・trim後・透かし後・WAV保存後の4段階を計測した。全段階で48 kHz、170,880フレーム、3.560秒。trimによる短縮は0フレーム。保存WAVはモノラルPCM16で、末尾約61 msのサンプル絶対値はすべて−60 dBFS以下。ファイル境界で強い波形が途切れた形跡はなかった。再生・音声デバイス接続は0回。同じcreatorがACK後0.734秒でJobとパイプの物理帰還を確認し、保存・所有権解放も含めて技術PASSだった。 [固定診断の計画](s27-audio-tail-diagnostic-plan.md) · [診断結果](../outputs/s27-audio-tail-diagnostic-20261119-r1/analysis.md) · [末尾50・100・200 msの数値原証拠](../outputs/s27-audio-tail-diagnostic-20261119-r1/evidence/audio-tail.json)

両試験の保存時・受領時に記録された透かし済みWAVは、サイズ341,838バイト、SHA-256 `ddf1ef02ef754273d1e2053867e7a7bcbcd9e936f896da82bc33ff367b187d2d` で一致する。2026-11-19の読み取り確認では両試験の音声一時領域は空で、mainと関連worktreeの計6か所の `outputs` でも同一SHA-256のWAVは見つからなかった。現存WAV 410件を照合し、拡張子を問わず同サイズのファイルも0件だった。解放と残存0の試験時の記録に加え、所定の保存先に現在WAV本体がないことを確認した。確認範囲外での存在は未確認。 [GUIのWAV受領・残存記録](../outputs/s27-gui-acceptance-preparation-20261119/live-verification.json) · [診断のWAV受領・残存記録](../outputs/s27-audio-tail-diagnostic-20261119-r1-preparation/live-verification.json)

発話末尾の自然さと、AW920H BTの実出音・末尾バッファ排出は、将来の品質検証で観測する。同一WAVを使う経路比較には記録ハッシュと一致する原本が必要。現在再利用できるのは各段階のフレーム数・末尾指標と、再生完了・解放のイベント記録。新しい実生成や再生を伴う品質検証は、目的・条件・回数・証拠保管を定めて別途承認を得る。連続利用、実取消、透かしの独立復号も未検証。 [聴感と再生経路の分析](../outputs/s27-audio-tail-analysis-20261119/analysis.md)

## 判定と資産の保護

- **過去8件の正式UNKNOWN、SilentCipherの正式許諾UNKNOWN、通常RealTTSのNO-GOを維持する。** 許可済みの単回ローカル実験では透かし必須。通常経路の開放には別の製品判断と承認が必要。保存、物理終了、所有権の契約は引き継ぐ。 [GUI完了時の保持記録](../outputs/s27-gui-acceptance-preparation-20261119/live-task-completion.json) · [診断完了時の保持記録](../outputs/s27-audio-tail-diagnostic-20261119-r1-preparation/live-task-completion.json)
- `outputs/` のリンク先はHERNEWWINGSの `codex/s27-shutdown-return` worktreeにあるローカル証拠。統合先のcheckoutから参照するときは、実行したworktreeで同じ相対パスを開く。Gitで引き継ぐのは本書と実装・計画の履歴で、試験の原証拠・ETL、モデル資産、試験DB、実ユーザーDBは保護対象とする。移行資料・モデルの所在は[再開時の引継ぎ](s27-resume-handoff.md)を参照する。
- 本書作成時に両計画のSHA-256、最終判定と終了証拠の結び付き、GUI原証拠31件・単回診断の原証拠28件・両試験の専用DBのハッシュ、過去8件の正式判定を読み取り確認した。
