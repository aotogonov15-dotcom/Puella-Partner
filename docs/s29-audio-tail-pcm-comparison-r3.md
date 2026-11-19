# S29 GUI再生の語尾とPCM再比較 r3

## 切り分け

前回のr2では2,600 msの同じ透かし済みWAVを同じAW920H BTで再生し、両経路のソフトウェア上の完了と解放が技術PASSだった。聴感では参照playerは最後まで聞こえ、GUI playerに限って語尾がぶつ切りに聞こえた。完了から解放まで参照側は0.515秒、GUI側は0.016秒。参照側には0.5秒のIdle観測が含まれる。聴感差、到達位置、解放時刻を含む[ローカル完了記録](../outputs/s29-audio-tail-quality-preparation-r2/live-playback-completion.json)と[旧計画](s29-audio-tail-recomparison-r2.md)を保持する。

Puellaの旧経路は `EndOfMedia` を受けて完了を通知し、`stop()`、空のsource設定、出力切り離し、backend破棄へ進む。Qt 6.11.1のFFmpeg実装では最後に通知する位置はmediaのdurationで、通知された位置は音響到達を示さない。FFmpeg rendererの最終処理はsinkのIdleや空き容量から残時間を推定する。PlaybackEngineは終了通知の前にrendererの破棄を要求し、音声rendererの破棄はsinkをresetする。WindowsのWASAPI出力にはQtのring bufferとは別にhostのバッファがあり、resetでは出力を止めてキューを破棄できる。従って `EndOfMedia` を受けた後の単純な待機や `stop()` の省略だけでは、Qt内部が先にresetする経路を避けられない。 [FFmpegの終端通知](https://github.com/qt/qtmultimedia/blob/v6.11.1/src/plugins/multimedia/ffmpeg/qffmpegmediaplayer.cpp#L73-L85) · [PlaybackEngineの終了順序](https://github.com/qt/qtmultimedia/blob/v6.11.1/src/plugins/multimedia/ffmpeg/qffmpegplaybackengine.cpp#L50-L77) · [rendererの出力解放](https://github.com/qt/qtmultimedia/blob/v6.11.1/src/plugins/multimedia/ffmpeg/playbackengine/qffmpegaudiorenderer.cpp#L239-L255) · [WASAPIの停止とhost buffer](https://github.com/qt/qtmultimedia/blob/v6.11.1/src/multimedia/windows/qwindowsaudiosink.cpp)

このコード経路は早期の出力切断を説明できる。r2ではQtのring buffer、WASAPIの残量、Bluetooth経由の到達サンプルの採取を行っておらず、正式記録にはQtのmedia pluginのロード元も含まれない。実際の欠落点は未確定。1回ずつの固定順比較のため、Bluetoothの状態差も残る。

## 製品側の変更範囲

Windowsで出力機器が対応する48 kHz・モノラルPCM16 WAVは最大8 MiBまで、AudioPlayerがPCMをそのままQAudioSinkへ渡す。既存のRIFF検証を使い、対応外の形式と機器は既存のQMediaPlayerへ渡す。PCM経路の再生開始後に別のbackendへ切り替えたり繰り返し起動したりしない。WAVの生成、透かし、保存内容、音声サンプルは変更しない。

同じQt ownerが入力EOF、全フレームの消費、エラーなし、連続して観測したIdle 0.5秒を確認した後に完了を通知する。0.5秒は同じWAV・出力先で末尾まで聞こえた参照playerと同じ値で、物理出音の保証には使わない。状態は20 msごとに確認する。開始時に短い入力が既に消費されていた場合はフレーム数の証拠で開始も確認する。終了前の異常、デバイス変更、Idle後の再始動は完了と扱わない。 [Windows Qtの消費フレーム計数](https://github.com/qt/qtmultimedia/blob/v6.11.1/src/multimedia/audio/qaudiosystem_platform_stream_support.cpp#L158-L214)

取消・置換・終了は直ちに停止処理へ進む。Windows Qtの `reset()` で出力workerの同期帰還を要求し、停止を確認してからbufferを閉じる。解放通知は既存のbackend破棄の観測後。停止や解放に失敗すれば同じownerが引き続き責任を持つ。次の再生開始、元WAVの削除許可、保存責任は既存の所有権契約に従う。

## 固定再比較

- `outputs/s29-audio-tail-quality-preparation-r3/trial-binding.json` の実行commitと正規化計画SHA-256を承認単位とする。生成PASS、初回UNKNOWN、r2の各技術PASS、およびWAVのSHA-256を直前照合する。保全WAVは1点、249,678バイト、SHA-256 `66dc5a09ab4ecc9ae8e97549bc0e36ad4c97b8ecf5398e916115365663d499b9`。元ファイルを読み取り共有で保護し、新規生成とコピーは行わない。
- 実再生の別承認後に、AW920H BTをWindows既定出力にし、Windows音量10%、ヘッドホン側低音量を本人確認する。固定IDのままアプリ内gain 0.05で参照player → GUI playerを各1回。同じWAVを使う。GUI側は製品PCM出力の実装を指定して、機器・形式が非対応なら開始を拒む。参照側はr2と同じPCMとIdle観測を使い、解放時はGUI側と同じ同期resetを使う。参照側の完了・解放と試験プロセスの終了が揃った場合だけ、別プロセスでGUIを開始する。
- 各経路は30秒以内の完了・解放を要求する。回収観測は最大10秒。同一ID、入力、証拠、完了・解放の順序に相違があれば停止し、開始済み経路の判定を既存の検証器に従って残す。追加再生・自動再試行・生成・外部API・WPRは各0回。
- 新しい証拠は `outputs/s29-audio-tail-quality-recomparison-r3/comparison/` に保存する。開始、参照側Idleと解放、GUI側の全フレーム消費を伴うIdleと完了・解放、owner帰還、ファイル照合を技術記録に残す。本人の最後の音節と自然さは別に記録する。両方で最後まで聞こえれば同じ入力と環境で対策を支持する1件となる。GUIだけで再発すればPCM出力経路と端末側の切り分けが残る。両方に違和感が出るか、判別できない場合は品質は未確定とする。
- `scripts/prepare_s29_pcm_comparison.py verify <commit>` はオフライン照合専用。実行承認後にだけ、信頼済みローカル呼出し側が正規化計画を読み、別途得た当日承認と本人確認で `QualityPlaybackApproval` を作成し、Qt owner上の `run_approved_quality_playback` を各経路で1回呼ぶ。

初回の正式UNKNOWN、生成PASS、r2の技術PASSは維持する。S27・S28の正式判定、SilentCipherの正式許諾UNKNOWN、通常RealTTS NO-GO、元の証拠とその他の保護対象を維持する。
