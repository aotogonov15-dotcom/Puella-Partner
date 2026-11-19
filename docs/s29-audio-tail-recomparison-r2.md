# S29 発話末尾の再比較 r2

## 初回に観測したこと

初回の参照playerはAW920H BTで聴取でき、本人は自然で問題なかったと報告した。技術記録は `UNKNOWN / s29_player_terminal_unconfirmed`。PySide6 6.11.1がQtの `QAudioSink.stateChanged(QAudio::State)` をPythonへ渡せず、期限内に終端を確認できなかった。GUI playerは未実行で、経路間の聴感差は未確定。生成段階の技術PASS、初回の正式UNKNOWN、S27・S28の正式判定は保持する。

同じ環境で、未開始の `QAudioSink` に状態通知だけを送るオフラインprobeを行った。通知は `QAudio::State` が未知の引数型として拒否され、Python側の受信件数は0だった。一方、直接の `state()` は `QtAudio.State.StoppedState`、`error()` は `NoError` を返した。参照経路は同じQt owner上で、開始直後と既存の20 ms周期で直接getterを観測するよう変更した。

完了にはActiveの観測、PCM入力消費後のIdle、エラーなし、観測上0.5秒以上のIdle、同じownerの解放が必要。最後のpollと停止処理の間にも状態変化が起き得るため、自ら停止する直前にIdle・入力終端・エラーを再確認する。Activeを観測できない場合や、入力途中のIdle、停止、エラー、Idle後の再始動は完了と扱わない。pollの間に起きて元へ戻る変化は観測できない。ソフトウェア観測とWAV参照の解放を記録し、ヘッドホンでの発話末尾は本人の聴感として別に記録する。

## 固定する実行条件

- 実行commitと計画の正規化SHA-256は `outputs/s29-audio-tail-quality-preparation-r2/trial-binding.json` で照合する。旧計画、生成時の実行commit、生成PASSの正式証拠、初回の開始・UNKNOWNのハッシュを新計画に結び付ける。旧 `comparison/` と正式証拠は保全し、新しい証拠は未使用の `outputs/s29-audio-tail-quality-recomparison-r2/comparison/` に作成する。
- 使用するのは旧試験rootに保全済みの `watermarked-comparison.wav` 1点。249,678バイト、SHA-256 `66dc5a09ab4ecc9ae8e97549bc0e36ad4c97b8ecf5398e916115365663d499b9`。新たな生成・WAV複製・透かしの変更は行わない。Windowsの読み取り共有で再生中のWAVを保護する。
- 別承認後、AW920H BTがWindows既定出力、Windows音量10%、ヘッドホン側も低音量であることを本人確認する。同一端末ID・gain 0.05で、参照player（48 kHzモノラルPCM16のQAudioSink）→GUI player（既存のPuella AudioPlayer）の順に各1回。参照側の完了・解放の記録が揃った場合だけGUIへ進む。
- 各経路は固定runtime、本人承認、旧証拠、WAVを直前照合する。承認された経路は各30秒以内の完了・解放を要求し、異常時の同一ownerによる回収観測は最大10秒。期限、出力ID、元証拠、再生順、終了・解放が不整合なら停止する。追加生成・再試行・WPR・外部API・出力切替は各0回。

準備用CLIは照合専用。承認後の信頼済み呼出し側は固定計画から新しい `QualityRecomparisonPlan` と `QualityPlaybackApproval` を読み、Qt applicationの同一ownerで `run_approved_quality_playback` を経路ごとに1回呼ぶ。試聴では最後に聞き取れた音節と自然さを経路ごとに記録する。差が出ればGUI／Qtメディア経路を調査候補に絞る。差が出ないか判別できなければ、原因は未確定のまま保持する。
