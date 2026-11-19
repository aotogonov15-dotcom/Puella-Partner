# S30 通常GUIの音声選択・停止・再開と固定出力比較

基準は統合済みmain `82e3ec4b9ac343b542ffa3944ca9609c3079484c`。S29はr3の技術PASSと聴感改善で完了しており、初回UNKNOWN、生成PASS、r2・r3技術PASSを保持する。 [S29完了引継ぎ](s29-completion-handoff.md)

## 通常GUIのオフライン受入

隔離SQLite、合成HTTP応答、合成WAV、無音のQt出力を使う。商用の会話・生成経路は起動しない。通常の `NormalWindow → NormalController → AudioPipeline → _QtPlayer → AudioPlayer` を使い、media factoryの強制指定を行わず、Qtの出力先・sink・media backendをFakeにする。

48 kHzモノラルPCM16対応機器、同形式の非対応機器、対応機器での44.1 kHz WAVの3条件。各条件で同じMAINと同じ音声workerを使って3件を送信する。1件目は完了し、2件目はSQLiteのSUCCEEDEDを読み取り確認した後に通常GUIの停止を押して音声だけを取り消し、3件目は完了する。再生IDごとの開始・終端・解放順、解放前に一時WAVが残ること、解放後の削除、owner・音声worker・SQLiteの物理帰還を確認する。開き直した通常GUIは同じMAINと3件の履歴を表示し、音声も有料接続もOFFで自動生成・再生は0回。 [対象Fake回帰](../tests/test_s30_normal_playback.py)

## 実機用の固定計画

HERNEWWINGSのS30 worktreeで固定した `outputs/s30-output-comparison-preparation/trial-plan.json` と `trial-binding.json` の対応するcommitおよび正規化SHA-256が承認単位。原本はS29 worktreeの `outputs/s29-audio-tail-quality-live-once/watermarked-comparison.wav`。249,678バイト、SHA-256 `66dc5a09ab4ecc9ae8e97549bc0e36ad4c97b8ecf5398e916115365663d499b9`。再生するのは同じ透かし済みWAVの1点。新規生成・変換・コピーを行わず、読み取り共有で保護する。通常会話の一時WAV削除担当には渡さない。

| 順序 | Windows既定出力 | 本人の試聴条件 |
| --- | --- | --- |
| 1 | ヘッドホン (AW920H BT)。S29 r3と同じID | AW920H BT装着、Windows音量10%、ヘッドホン側低音量 |
| 2 | Mi Monitor (NVIDIA High Definition Audio)。固定ID | モニターの音声出力端子に有線ヘッドホンを接続、Windows音量10%、出力側も低音量。モニター経由でそのヘッドホンを試聴できること |

アプリgain 0.05、入力は48 kHzモノラルPCM16・124,800フレーム・2.600秒。両経路で通常AudioPlayerの既定の選択ロジックを使い、開始前にPCMが選択されたことを確認する。通常GUIのオフライン受入とは別の再生専用operatorで、会話DB・音声worker・GPU・モデル・実APIを開始しない。正確な出力ID、既定設定、本人確認、PCM対応のいずれかを照合できなければ停止する。フォールバックは通常経路のFakeで検証済み。今回の端末比較では同じPCM経路を条件とし、フォールバックを再生しない。

- 別承認後、通常権限の別Qtプロセスで各出力最大1回、合計最大2回。各出力について既定先と低音量の本人確認を行う。実行時に新規の `outputs/s30-output-comparison-once/` へ開始、技術判定、帰還を経路別に記録する。再生処理は各30秒以内、異常時の同一owner回収観測は最大10秒。開始した枠は再試行しない。
- 1回目の完了、pcm全フレーム消費と0.5秒以上のIdle、解放、exit 0・実プロセス不在、WAV排他的読み取りを確認してから本人が出力を切り替える。オペレーターは `bluetooth-exit.json` に `exit_code=0`、`process_absent=true`、`exclusive_wav_read=true`、`operator_pid`、正式resultのraw `result_sha256` を記録する。証拠が揃った場合だけ、別プロセスで2回目を開始する。2回目も同じ帰還確認を行う。
- 既定先の変化、端末不一致、ソースの不一致、完了・解放未確認の場合は後続を停止する。試験中のゲート異常は新しい証拠にUNKNOWNとして残す。記録に失敗した場合もPASSへ進めない。物理帰還を確認できない場合は同じownerを保持して停止し、追加の再生・WPR・外部API・新規生成の回数は0とする。
- 技術記録には開始→完了→解放、到達位置、Idle、プロセス終了、WAV照合を残す。試聴では最後の音節と切れ方を出力ごとに別記録する。同じWAV・同じPCMで出た差は出力経路を次の候補にする。両方で語尾まで聞こえた場合はこのWAVと2出力の結果を記録する。別の発話、他機器、長時間、フォールバックでの実聴感は引き続き未検証。
- 準備スクリプトのCLIは `freeze <commit>` と `verify <commit>` のみ。固定IDには準備時に読み取った端末情報を使い、実行時は対象の端末だけを再照合する。本人が有線側に移る際にBTを切断しても、第1経路の終了証拠は有効。実行承認後に信頼済みの呼出し側が両証拠と正規化SHAを照合し、当日・指定出力の本人確認済み承認を渡して `run_approved_output` を呼ぶ。終了記録は呼出し側がOSで確認して作成する。 [計画と入場API](../scripts/prepare_s30_output_comparison.py)

通常RealTTS NO-GO、SilentCipher正式許諾UNKNOWN、S27・S28の判定、透かし・保存・所有権・物理帰還の契約、原証拠を維持する。
