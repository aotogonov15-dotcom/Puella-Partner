# S27 AW920H BT 実再生結果

2026-11-17、HERNEWWINGS。[AW920H固定計画](s27-aw920h-playback-plan.md)に対し、
本人の出力・低音量・開始確認後、通常GUIの限定接続から一回の試験を実行した。
**実生成1件・実再生1回を確認したが、正式判定はUNKNOWN。正常終了PASSではない。**

## 実行と観測

- 実行commit：`91c5a0883e86099e8b44f3effb49caa10a260d3e`。
  plan hash：`da0fd67576d2af661480eff14414d28288f88777ed9146f571f887bd79cdcaa5`。
  旧Mi Monitor計画は未実行のまま保持し、新しいAW920H計画だけを一回呼び出した。
- 実行直前の既存candidateで全runtime inventoryとpinを照合し、GUIを起動した。
  GUI操作はMAIN作成→音声準備→READY→固定送信1回→保存・再生完了→音声無効化→終了。
  固定ローカル応答を使用し、外部API・追加生成・追加再生は行っていない。
- 実GPUはRTX 5070 Ti、BF16。worker/preload/claim/generate/playback/shutdown各1。
  同じplayback IDで`admitted → started → terminal(completed) → released`を確認した。
  生成WAVは48 kHz・mono PCM16・3.56秒、341,838 bytes。
  返却波形のSHA256は`ddf1ef02ef754273d1e2053867e7a7bcbcd9e936f896da82bc33ff367b187d2d`。
- 透かし処理はskipせず、固定コードのencode完了・有限／非無音／変更波形・返却波形相関の
  必須検査を通過する生成経路を使用した。これは成功経路による証拠であり、透かしの独立decode確認ではない。
- 閉鎖後のSQLiteをread-onlyかつimmutableで確認した。MAIN1件、turn1件、`SUCCEEDED`、固定本文一致、
  `integrity_check=ok`。検査前後のDB hashは同じ。所有WAVの残存は0。

## 終了判定

`result.json`、`closure.json`、operator返却はすべて`UNKNOWN / s11_close_failed`で一致した。
2秒のGUI通知は非最終WAITINGとして記録され、その後、実際のNative期限超過を検出した。

| 観測 | JST（証拠ファイルの更新時刻） |
| --- | --- |
| Native close開始 | 23:39:21.828 |
| shutdown ACK | 23:39:24.083 |
| ACK後10秒の期限超過・abort待機 | 23:39:34.084 |
| Native物理帰還 | 23:39:34.208 |
| 全担当のclosure | 23:39:34.253 |

ACKからabortまで約10.0003秒。既存の`abort_and_wait`がJob内を停止し、Native exit codeは124。
exact process4件のwait完了、Job active=0、stdout/stderr EOF、writer完了を確認した。
同一担当へのcleanup再確認は1回で、新しいworker・shutdown・生成・再生を開始していない。
最終的にcontroller・storage・audioはすべて閉鎖し、wrapperはexit 2で返却した。
今回の親2件・Job子4件のPIDの残存も観測されなかった。別の既存Fake GUIは操作・終了していない。

これは期限超過後の停止・物理回収の証拠であり、自然な正常終了の証拠ではない。
早期resultの`owner_retained=true`は、その時点の観測として保持する。
最終closureによって今回や過去2回の正式UNKNOWNをPASSへ書き換えない。
時刻差はファイル更新時刻に基づく観測であり、専用の性能計測ではない。
帰還遅延がPython終了処理・子process・GPU等のどこで生じたかは、この証拠だけでは確定していない。

## 聴感と実行後の修正

本人から、AW920H BTで音は聞こえたが、音量が小さく十分には聞き取れなかったとの回答を得た。
低音量は本人の設定によるものとの申告であり、原因を独立に診断したものではない。
聴取は確認済み、短文の明瞭度・音質は未確認として、技術的な再生完了と分ける。
音量を上げた追加試聴は行っていない。

実試験のREADY画面に、通常Fake経路由来の「実TTSではありません」という否定句が残っていた。
試験後に限定live画面の既知READY文言だけを修正し、Fake／通常経路の意味を維持した。
この表示修正は実行commitとは別の変更であり、実モデルでは再試験しない。
停止・保存・所有権・timeout・UNKNOWN判定の変更や保証緩和は行わない。
新規の表示回帰は修正前にlive条件だけで失敗し、修正後はFake／模擬live表示と既存GUI経路を合わせて4件PASS。
出力先変更時の13件PASSとは実行時点・対象が異なるため、件数を合算しない。
一時的な通常Fakeタイトル表示も目視したが、独立再現はしておらず、この文言修正には含めていない。

## 証拠と次の条件

試験原記録は`outputs/s27-gui-playback-20261117-once/evidence/`に保持する。
新計画・wrapper・返却・DB照合・聴感・独立レビューは
`outputs/s27-gui-aw920h-preparation-20261117/`の`live-verification.json`、
`live-process-return-check.json`、`live-independent-review.json`を参照する。
試験前の準備完了記録・未承認templateも当時の状態として保持し、今回の承認で上書きしない。

次はACK後の帰還処理を分解して調べ、必要な観測・修正をFakeで確認することが先になる。
実TTS／再生を伴う追加試験には、新しい実行SHA・計画、調査目的、回数、AW920Hの音量条件を示す別承認が必要。
今回の単回枠とrootは使用済みで、再利用しない。通常RealTTS NO-GO、正式なSilentCipher許諾UNKNOWN、
透かしskip禁止を維持する。連続生成、長文、意図的な途中停止、Bluetooth切断、負荷時の終了余裕、
透かしの独立decode／耐性は未検証。
