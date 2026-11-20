# S30 通常GUI側の完了引継ぎ

2026-11-20、HERNEWWINGS。**S30の通常GUI側はオフライン受入PASSとAW920H BTでの限定技術PASSをもって完了。** 2出力比較の正式記録は `INCOMPLETE`。Mi Monitor経由の有線ヘッドホンは試聴できる状態を確保できず、開始0回の `NOT_RUN`。今回の統合準備は有線試験を完了条件に含めない。

## 通常GUIのオフライン受入

実行commitは `5833f30ec5dad0fa191db596064842521604e402`。隔離SQLite、合成HTTP応答とWAVを使い、通常の `NormalWindow → NormalController → AudioPipeline → _QtPlayer → AudioPlayer` を通した。Qtの出力・sink・media backendをFakeにし、AudioPlayerの既定選択を使った。 [受入条件](s30-normal-playback-acceptance.md) · [対象Fake](../tests/test_s30_normal_playback.py) · [結果と独立レビュー](../outputs/s30-output-comparison-preparation/offline-completion.json)

| 入力と出力の条件 | 選択を確認したbackend |
| --- | --- |
| 対応機器、48 kHzモノラルPCM16 WAV | PCM経路 |
| 非対応機器、同じ48 kHz WAV | 既存QMediaPlayer |
| 対応機器、44.1 kHz WAV | 既存QMediaPlayer |

各条件で同一MAIN・同一音声workerで1件目完了→2件目のSQLite `SUCCEEDED` を照合後、GUIから音声だけ停止→3件目完了。各試行の開始・終端・解放順、解放前のWAV保持と解放後の削除、音声owner・worker・SQLiteの帰還を確認した。終了後、同じ保存先を新しい通常GUI／controllerで開き、同じMAINと保存済み3件が復元され、音声と有料接続はOFF、自動生成・再生は0回だった。再開は同一テストプロセス内で検証した。対象オフライン回帰288件PASS。実装時のAstra / xhigh独立レビューはGO、最終対象12件PASS。

## 限定実機の技術記録と聴感

固定計画の正規化SHA-256は `d22d9f7444c76124e519c7062d1fe79cbf69bb6ca7a5d1673e70255934189bdf`、実行commitは上記 `5833f30`。AW920H BTの既定出力・端末IDを照合し、Windows音量10%とヘッドホン側の低音量を本人確認した。S29の透かし済み保全WAVを通常AudioPlayerの既定選択でPCMとして1回再生した。 [固定計画](../outputs/s30-output-comparison-preparation/trial-plan.json) · [正式結果](../outputs/s30-output-comparison-once/bluetooth-result.json) · [終了証拠](../outputs/s30-output-comparison-once/bluetooth-exit.json)

- **技術PASS**。2,600 ms分の処理と0.500秒のIdle、完了→解放、exit 0・プロセス不在を記録した。終了後にWAVを排他的に読み取れることを確認した。
- **本人の聴感**。「ちゃんと聞こえた」と回答。聴感はこのWAV・この出力での1回分を記録した。
- **有線は未実施**。2回目の起動・再生・判定は0件。追加生成、モデルロード、WPR、外部API、再試行はいずれも0回。 [比較の状態と聴感](../outputs/s30-output-comparison-preparation/live-comparison-status.json)

実機は再生専用operatorを使い、通常GUI全体の操作や実TTSを実機で通す試験は未実施。長時間・多数回、別の音声・出力端末、有線とBluetoothの聴感差、フォールバックの実出音は未検証。後日に有線だけを確認する場合は、新しい固定計画・出力先と聴取条件の本人確認・別承認が必要。元の試行ID、正式判定、記録は保持する。

## 統合範囲と証拠保全

S29統合済みmain `82e3ec4b9ac343b542ffa3944ca9609c3079484c` からの実装差分は、通常経路のFake回帰、再生専用のbackend選択観測、固定計画の準備と入場確認。通常GUI・音声owner・AudioPlayerの製品側の選択実装はS29と同じ。比較用の呼出しでは通常selectorでPCMが選ばれたことを確認し、フォールバックが選ばれた場合は開始を拒否する。準備CLIは `freeze` / `verify` で、実再生は承認付きoperatorから明示的に呼び出す。 [診断用player](../app/s11/quality_players.py) · [固定計画の準備](../scripts/prepare_s30_output_comparison.py)

原記録はHERNEWWINGSのS30実行worktreeの `outputs/` にある。main側から参照する場合は実行時worktreeを使う。WAV本体はS29実行worktreeにあり、249,678バイト、SHA-256 `66dc5a09ab4ecc9ae8e97549bc0e36ad4c97b8ecf5398e916115365663d499b9`。保全WAVと原記録はGit管理外に保持する。固定計画は実行commitに結び付く。

S29初回UNKNOWN・生成PASS・r2/r3技術PASS、S27の技術PASSと過去8件の正式UNKNOWN、S28初回UNKNOWNと再受入PASSを維持する。SilentCipherの正式許諾はUNKNOWN、通常RealTTSはNO-GO。透かし・保存・所有権・安全な終了処理の契約を維持する。 [S29完了引継ぎ](s29-completion-handoff.md)
