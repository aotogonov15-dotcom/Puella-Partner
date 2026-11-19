# 発話末尾の限定品質診断

[S28の初回・再受入の比較](audio-tail-quality-followup.md)で、1件目の透かし済みWAVのSHA-256は両回とも `66dc5a09ab4ecc9ae8e97549bc0e36ad4c97b8ecf5398e916115365663d499b9` だった。過去のWAVは試験先に残っていない。新しい専用rootで1件だけ生成し、今回保存した同一バイト列を2経路で比較する。S27・S28の正式判定と通常RealTTSのNO-GOを引き継ぐ。

## 固定条件

| 項目 | 条件 |
| --- | --- |
| 素材 | S28の1件目。応答の音声部分は「最初の合成返答です。」。S28と同じモデル・codec・設定・seed 1234・base/no_ref。 |
| 生成枠 | HERNEWWINGSのRTX 5070 Ti、CUDA ordinal 0、BF16。モデルロード1回、固定生成1件、再生0回、shutdown 1回。既存全体期限600秒、ACK待ちとACK後物理帰還待ち各10秒。 |
| 透かしと保存 | 必須のSilentCipher検査を通したPCM16 WAVのみ、比較用に同一バイト列1点を専用rootに保持。正式許諾UNKNOWN下のローカル限定リスクと、子起動ツリーだけの `_NO_DEBUG_HEAP=1`、既存runtimeの通信抑止範囲を生成承認に含める。 |
| 比較枠 | AW920H BTのS28と同じ端末IDとWindows既定出力、Windows音量10%、本人確認済みの低音量。両経路のgain 0.05。参照playerを先に1回、その技術完了後にGUI playerを1回。比較中に追加生成・出力切替・fallbackを行わない。 |
| 出力先 | worktree内の未使用 `outputs/s29-audio-tail-quality-live-once/`。4段階計測と生成・帰還は `evidence/`、比較は `comparison/`、比較用WAVはroot直下の `watermarked-comparison.wav`。原本・DB・WAVはローカル保持。 |
| 固定識別 | `outputs/s29-audio-tail-quality-preparation/trial-binding.json` の実行commitと正規化SHA-256を直前照合する。同ディレクトリの承認テンプレートは未承認状態。 |

## 生成と4段階の測定

1. 固定実行commit、対象OSとPython、未使用の出力先、直接pin、runtime全体のファイル集合とSHA-256を照合する。生成には新しい計画digestへの明示承認が必要。信頼済み呼出し側は `QualityGenerationApproval` を使って既存の `run_approved_trial` を呼び、SafeSinkで受領する。準備用CLIは照合だけを行う。
2. 同一生成で `decoded`（codec帰還時）、`trimmed`（既存trim後・透かし前）、`watermarked`（既存透かし検査後）、`wav`（PCM保存後）を観測する。既存数値計測で各段階のサンプルレート、フレーム数、末尾50/100/200msのピーク・RMS、末尾の−60 dBFS以下の長さと最終隣接差を記録する。平坦検出位置と予定長から既存trimの結果を検証する。未透かし波形はメモリで数値へ変換する。
3. 透かし済み保存WAVのサイズ・SHA-256を照合してから、子がまだ一時WAVを保有している間に比較用コピーを排他的に作成する。一時WAVの解放と削除は既存ownerが行う。コピーとSafeSink receipt、四段階証拠、正常な物理帰還が揃う場合にのみ比較できる。過去ハッシュとの一致は再現性の参考に記録し、今回の両player間でのファイル一致を必須とする。

## 同一ファイルの比較

生成完了後に、別の明示承認と当日の本人確認を得る。試聴前にWindowsの既定出力がAW920H BT、Windows音量10%、ヘッドホン側も低音量であることを確認する。信頼済み呼出し側は独立したQt applicationを保持し、そのowner threadで `QualityPlaybackApproval` を使って `run_approved_quality_playback` を各経路に1回呼ぶ。各経路の直前にruntime在庫、生成証拠とコピーを再照合する。不一致なら受付前に中止して理由を残し、再開しない。

1. **参照player** は取得した同一WAVを読み、48 kHz・モノラル・PCM16を `QAudioSink` に渡す。選定端末でこの形式をサポートしない場合は停止する。ソフトウェアのIdleを観測してから0.5秒だけ待って解放する。WAVに無音を追加せず、待機を物理出音の保証として扱わない。
2. **GUI player** は参照の開始・完了・解放証拠が揃った後に、Puella GUIが使用する `AudioPlayer / QMediaPlayer` で同じWAVを1回再生する。既存の完了・解放処理を使い、製品の再生経路を変更しない。
3. 各経路はWindowsの読み取り共有で保護した同じファイルから、SHA-256、端末ID、開始・完了・解放の順、WAVから求めた長さ、利用できるplayerの再生位置を記録する。再生・解放完了まで各30秒を上限とする。異常時は同じownerが停止と解放を行い、追加の確認待ちは最大10秒。受付後の期限超過、機器変更、証拠不一致、解放未確認では当該経路をUNKNOWNとし、追加再生を閉じる。開始記録だけ残った場合もUNKNOWNとして扱う。解放未確認のownerは引き続き保持する。再試行、WPR、外部APIは0回。本人は各回で最後に聞き取れた音節と切れ方を記録する。

参照経路だけで末尾まで聞こえればGUI／Qtのメディア処理を候補にする。両経路で同じ欠け方なら、生成波形または共有する出力経路が残る。数値差が出た場合は最初の差を記録する。末尾が低振幅であることやソフトウェアの完了・解放だけから、発話の自然さやBluetooth経由の末尾到達を判定しない。未再現や判別不能は未確定とし、音声処理の変更や有線比較はこの計画の範囲外。
