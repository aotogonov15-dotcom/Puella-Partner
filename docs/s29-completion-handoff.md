# S29 完了引継ぎ

2026-11-20、HERNEWWINGS。**S29は固定再比較 r3 の技術PASSと、同じWAV・AW920H BTでの聴感改善をもって完了。** r2でGUI playerだけに報告された語尾のぶつ切りは、r3の本人試聴では再現しなかった。

## 正式判定と聴感

| 区分 | 実行commit・固定計画の正規化SHA-256 | 技術記録 | 本人の聴感 |
| --- | --- | --- | --- |
| 生成・4段階計測 | `08104ed314817f54dc275972a7569a8de548a92c` · `1f6bfc71888fd16f35b1948fe354a96fa740315272924b3840998f3c8a23b288` | **PASS**。RTX 5070 Tiでロード・透かし付き生成各1回。再生0回。shutdown ACKから0.765秒で4プロセス自然終了、両pipe EOFとwriter帰還を確認。 | 試聴対象外 |
| 初回比較 | 生成と同じcommit・計画。再生は生成とは別に承認 | **UNKNOWN / `s29_player_terminal_unconfirmed`**。参照playerを1回実行。PySide6 6.11.1が `QAudio::State` 通知をPython側に渡せず、終端の技術記録が成立しなかった。GUI未実行。 | 参照は自然。最後の音節の個別確認は未実施。 |
| 再比較 r2 | `a15b7b314a7707a6bf096d4a650ce9829d60970a` · `a3f841f49151a4f28c25cbff60f4cd3f26c4c073aaf5406db8e5c8ce7a642a0e` | **技術PASS**。参照経路を状態getterの観測に変更。参照→GUIを各1回。両経路が位置2,600 ms、完了、解放を記録。GUIは従来のQMediaPlayer。 | 参照は最後まで聞こえ、GUIは語尾がぶつ切りに聞こえた。 |
| 再比較 r3 | `a77de66be36bb8624d5776dbdb760c7a195910a8` · `03e416a5061e6c90f60bd3f228e29b9993505cec7187bde2a329e2bbd20c1fc5` | **技術PASS**。参照→GUIを各1回。参照の完了・解放・プロセス終了後にGUIを開始。GUIはPCMの全フレーム消費と0.500秒のIdleを観測して完了。両経路の試験プロセスの終了と各経路後のWAVの排他的読み取りを確認。 | 両方とも最後まで聞こえた。r2の語尾のぶつ切りはこの条件では再現しなかった。 |

生成はS28の1件目を使った。decode、trim、透かし、WAV保存の各段階は48 kHz・124,800フレーム・2.600秒で、trimによる削除は0フレーム。保全WAVはS28初回と再受入の1件目のWAV記録ともSHA-256が一致する。ファイル末尾の指標は生データの量的証拠として保持する。 [生成判定](../outputs/s29-audio-tail-quality-live-once/evidence/result.json) · [閉鎖](../outputs/s29-audio-tail-quality-live-once/evidence/closure.json) · [4段階計測](../outputs/s29-audio-tail-quality-live-once/evidence/audio-tail.json) · [生成照合記録](../outputs/s29-audio-tail-quality-preparation/live-generation-completion.json)

承認された再生は、同じ透かし済みWAV、同じAW920H BTの端末ID、Windows音量10%、アプリgain 0.05、本人確認済みの低音量で行った。r2・r3での追加生成、WPR、外部API、再試行は各0回。 [初回の正式結果](../outputs/s29-audio-tail-quality-live-once/comparison/reference-result.json) · [初回の聴感と記録](../outputs/s29-audio-tail-quality-preparation/live-playback-completion.json) · [r2の技術・聴感記録](../outputs/s29-audio-tail-quality-preparation-r2/live-playback-completion.json) · [r3の技術・聴感・終了記録](../outputs/s29-audio-tail-quality-preparation-r3/live-playback-completion.json)

## 実装と再利用の境界

Windowsで機器が対応する48 kHz・モノラルPCM16のWAV（8 MiB以下）は、通常のAudioPlayerからQAudioSinkへPCMを渡す。全フレーム消費と0.5秒のIdle観測を経て完了し、出力workerの同期帰還を要求してからbufferを閉じる。取消は待機を打ち切り、停止未確認時のowner保持と、backendの破棄後にだけsource解放を通知する契約を維持する。形式・端末が対象外なら通常は既存QMediaPlayerを選ぶ。PCM開始後のbackend切替や再試行は発生しない。 [AudioPlayer](../app/services/audio_player.py) · [PCM出力](../app/services/pcm_playback.py)

r3のGUI比較は通常のAudioPlayerと同じPCM backend生成関数を使い、固定条件でPCM経路を指定する。非対応時は試験を拒否する。通常GUI全体の実機受入、別の発話・長時間連続再生・他の端末やWindows以外、フォールバック経路での聴感は未検証。r2の聴感差とr3の改善は1点のWAV・1台の端末での観測であり、WASAPIやBluetooth上の欠落サンプルは採取していない。 [切り分けと固定条件](s29-audio-tail-pcm-comparison-r3.md)

生成時の数値採取・透かし済みWAVの保全、再比較の端末固定・回数制限・順序確認はS29の明示承認付き診断に限定する。通常起動から呼ばれる製品変更は対応するWindows PCMの出力経路。準備スクリプトは固定計画の作成と照合に使う。 [生成・比較の計画](s29-audio-tail-quality-plan.md) · [r2計画](s29-audio-tail-recomparison-r2.md) · [r3準備スクリプト](../scripts/prepare_s29_pcm_comparison.py)

## 原証拠と後続作業

保全WAVは `outputs/s29-audio-tail-quality-live-once/watermarked-comparison.wav` の1点。249,678バイト、SHA-256 `66dc5a09ab4ecc9ae8e97549bc0e36ad4c97b8ecf5398e916115365663d499b9`。未透かしのWAVは保存していない。原証拠・各固定計画・判定・保全WAVはHERNEWWINGSの `puella-s29-audio-tail-quality` worktreeのGit管理外にある。別worktreeからは実行時worktreeで相対リンク先を参照する。各rootは消費済みで、将来同じWAVを用いる場合は今回の原証拠を保存し、新しい固定計画と別の実行承認を得る。

初回の正式UNKNOWN、生成PASS、r2・r3の技術PASS、[S27の技術PASSと過去8件の正式UNKNOWN](s27-completion-handoff.md)、[S28初回UNKNOWNと再受入PASS](s28-completion-handoff.md)を維持する。SilentCipherの正式許諾はUNKNOWN、通常RealTTSはNO-GO。保護対象、透かし、保存、物理終了、所有権の契約を維持する。
