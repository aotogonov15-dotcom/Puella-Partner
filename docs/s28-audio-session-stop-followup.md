# S28 途中停止の切り分けと次回の限定受入

## 初回の正式判定

初回は `5b12dad3b9f918f1693f10adc6354992b017af80`、計画の正規化SHA-256は `3f12c5d04f4779f69a94d304f64e7a53568dfc4776dbdd4c62df7e9d267f91f2`。正式判定は `UNKNOWN / s28_stop_unconfirmed` のまま保持する。

| 根拠（S28作業ツリー内のローカル記録） | 確認した事実 |
| --- | --- |
| `outputs/s28-audio-session-live-once/evidence/saved-2.json`、`result.json`、`closure.json` | 同一MAINに2件を保存。2件目も `started → completed → released`、受理済み停止を示す `stop.json` は存在しない。3件目と別プロセス再開は未実施。 |
| 同 `native-close-returned.json` | ACK後0.906秒でJob全4プロセス、両pipe、writerが帰還。一時WAVは閉鎖後0件。 |
| `outputs/s28-audio-session-preparation/live-task-completion.json` | プレーヤー診断上の2件目WAVは10.20秒。操作記録では停止ボタンを1回押した。アプリへの入力到達時刻は原証拠にない。 |

2件目の保存ファイルから正式判定ファイルまでの更新時刻差は約10.89秒で、自然完了の記録と整合する。この差からは停止クリックの時刻や出力デバイスの再生位置を特定できない。旧経路は停止ハンドラーの入口でプレーヤーの通知を取り込み、先に終端が観測されれば停止を受理しない。通常GUI由来の停止ボタンは保存・再生開始の前にも有効になるため、ボタンの表示だけではS28の受理条件を満たしたか分からない。

無音Fakeでは、2件目の停止を先に受理すると `cancelled`、同じ停止ボタンの入力直前に自然完了をキューへ入れると初回と同じ `s28_stop_unconfirmed` を再現した。初回で入力未到達、入力より先の完了、ハンドラー内での完了取り込みのどれが起きたかは確定できない。 [限定GUIと停止経路](../app/s11/session_operator.py) · [無音Fake回帰](../tests/test_s28_session_operator.py)

## 次回の固定条件

[初回の限定計画](s28-audio-session-acceptance.md) と同じ固定3件、同一MAIN、同一worker、生成・保存・再生の所有権で検証する。実行commitと正規化SHA-256は新しい `outputs/s28-audio-session-preparation-r2/trial-binding.json` で照合する。正式証拠の出力先は未使用の `outputs/s28-audio-session-live-once-r2/`。初回の計画・出力は保全する。

1. HERNEWWINGSのRTX 5070 Ti、AW920H BTの固定端末ID、アプリgain 0.05を照合する。再生前にWindowsの既定出力、Windows音量10%、ヘッドホン側の低音量を本人確認する。fallbackは0回。
2. 限定GUIでMAINを1件作成し、準備を1回実行する。1件目を送信し、保存・再生完了・参照解放を確認する。
3. 「2件目を送信・音声停止を予約」を1回押す。GUIが予約を記録し、2件目の `SUCCEEDED` 保存、生成出力帰還、同一再生IDの開始を確認する。保存と開始の遅い方から1.000秒以降の最初の処理機会に、同じGUI ownerが同じ停止経路を1回呼ぶ。通常の停止ボタンは「試験を中断」と表示する。
4. 停止予約、受付時刻、当該IDの `cancelled`、参照解放を照合して3件目を手動送信する。停止の受付前に自然完了した場合、または予約・保存・端末・停止・解放のいずれかが不成立の場合は `UNKNOWN` として追加送信を閉じ、既存ownerが終了・回収する。
5. 3件目の保存・再生完了・参照解放後に終了する。shutdown ACK、10秒以内の物理帰還、Job全exit 0、両EOF、writer、SQLite閉鎖を確認する。別GUIプロセスで同じMAINと3件の履歴を読み取り確認し、音声の自動起動なしで閉じる。正式検証器は `stop-armed.json`・`stop.json`・保存と再生の時刻順を含む原証拠を照合する。

上限はモデルロード1回、固定送信・生成・再生開始各3回、音声停止1回、shutdown 1回、別GUI再開1回、全体600秒。自動送信、再試行、WPR、外部APIは0回。期限超過後の回収で当日の正式UNKNOWNを書き換えない。実行には新しいcommit・計画の組、実GPU・モデルロード・透かし付き実TTS・実再生、予約による途中停止、SilentCipher正式許諾UNKNOWN下の限定リスク、子起動ツリーの `_NO_DEBUG_HEAP=1` に対する別の明示承認が必要。

## 発話末尾の品質

AW920H BTでは、初回の1件目と2件目の両方でセリフの最後が途切れたとの聴感報告があった。Qtの `EndOfMedia` からはヘッドホンで発話末尾まで聞こえたか分からない。S28のWAVは参照解放後に残っておらず、[S27の別短文での末尾計測](s27-completion-handoff.md#音声終端とwavの現存確認) からS28の原因は判定できない。将来、別承認の品質試験で同一の透かし済みWAVの末尾指標と出力経路での聴感を照合する。S28停止受入の正式判定は聴感から変更しない。

S27固定GUIの技術PASS、過去8件の正式UNKNOWN、S28初回の正式UNKNOWN、通常RealTTS NO-GO、SilentCipher正式許諾UNKNOWN、透かし・保存・物理終了・所有権の契約は維持する。
