# S28 完了引継ぎ

2026-11-19、HERNEWWINGS。**S28は予約停止方式による限定実機再受入の技術PASSをもって完了。** 固定3件を同一MAIN・同一workerで処理し、2件目の保存後に音声だけを取消してから3件目へ継続し、物理帰還と別プロセスでの再開を確認した。発話末尾の聴感は[独立した品質課題](audio-tail-quality-followup.md)として引き継ぐ。

## 正式判定と適用範囲

| | 初回 | 予約停止方式の再受入 |
| --- | --- | --- |
| 実行commit | `5b12dad3b9f918f1693f10adc6354992b017af80` | `8ac4d1d31addecda5e3901ed033f2c8ba6a4dfa1` |
| 固定計画の正規化SHA-256 | `3f12c5d04f4779f69a94d304f64e7a53568dfc4776dbdd4c62df7e9d267f91f2` | `a724ef534bcf839c591d53c2081e6ed52be121684c5e9488ca930753cba953b7` |
| 正式判定 | `UNKNOWN / s28_stop_unconfirmed` | `PASS`（固定検証器） |
| 実行結果 | モデルロード1回、生成・再生開始各2回。2件目は保存して自然完了。停止受付証拠なし。3件目と別プロセス再開は未実施 | モデルロード1回、透かし付き生成・再生開始各3回、予約停止1回、別プロセス再開1回。再試行・WPR・外部APIは0回 |
| ローカル原証拠 | [固定計画](../outputs/s28-audio-session-preparation/trial-plan.json) · [正式判定](../outputs/s28-audio-session-live-once/evidence/result.json) · [閉鎖](../outputs/s28-audio-session-live-once/evidence/closure.json) · [照合記録](../outputs/s28-audio-session-preparation/live-task-completion.json) | [固定計画](../outputs/s28-audio-session-preparation-r2/trial-plan.json) · [正式判定](../outputs/s28-audio-session-live-once-r2/evidence/result.json) · [閉鎖](../outputs/s28-audio-session-live-once-r2/evidence/closure.json) · [照合記録](../outputs/s28-audio-session-preparation-r2/live-task-completion.json) |

両試験はRTX 5070 Ti、CUDA ordinal 0、BF16、固定合成応答・base/no_ref、AW920H BTの端末ID、Windows音量10%、アプリgain 0.05、本人確認済みの低音量を使用した。透かし必須、`_NO_DEBUG_HEAP=1` は承認された子起動ツリーに限定。実行範囲は試験専用の空の保存先と固定会話に限定した。 [初回の計画](s28-audio-session-acceptance.md) · [再受入の固定条件](s28-audio-session-stop-followup.md#次回の固定条件)

初回は2件目の保存後にGUIの停止を押した操作記録があるが、プレーヤーは `completed → released` を記録した。アプリにクリックがいつ届いたかは未確定。無音Fakeで完了通知が停止処理に先着すると同じUNKNOWNになることを再現した。再受入では、明示した2件目の送信で停止を予約し、保存確定と再生開始の遅い方から1秒後以降に同じGUI ownerが既存停止処理を呼ぶ。先に自然完了した場合はUNKNOWNとして3件目を閉じる。初回の正式判定は維持する。 [停止の切り分け](s28-audio-session-stop-followup.md)

## 再受入で確認したこと

- 同一worker、runtime generation、character sessionの親子生成記録が3件で一致。異なる各再生IDで `completed / cancelled / completed` と解放を確認。2件目は保存確定と再生開始の遅い方から1.000秒後に停止を受付し、0.016秒後に取消を観測。取消と解放を確認してから3件目を送信した。 [予約](../outputs/s28-audio-session-live-once-r2/evidence/stop-armed.json) · [停止受付](../outputs/s28-audio-session-live-once-r2/evidence/stop.json) · [2件目の再生](../outputs/s28-audio-session-live-once-r2/evidence/playback-2.json)
- 専用SQLiteに同一MAINと3件の `SUCCEEDED` が残り、整合性検査は正常、外部キー違反0。一時WAVはすべて解放され残存0。別GUIプロセスが同じMAINと3件の履歴を照合し、DBハッシュは一致、workerの自動起動0。 [再開証拠](../outputs/s28-audio-session-live-once-r2/evidence/reopen.json) · [照合記録](../outputs/s28-audio-session-preparation-r2/live-task-completion.json)
- shutdown開始→ACK 0.187秒、ACK→物理帰還0.844秒。同じcreatorがJob内4プロセスの全exit 0、Job active 0、両pipe EOF、writer完了、音声・Controller・保存担当の閉鎖を照合した。正式PASSは閉鎖記録と原証拠のハッシュに結び付く。初回もACK後0.906秒で物理帰還を確認している。 [再受入の帰還証拠](../outputs/s28-audio-session-live-once-r2/evidence/native-close-returned.json) · [初回の帰還証拠](../outputs/s28-audio-session-live-once/evidence/native-close-returned.json)

このPASSの範囲は、上記条件での1セッション3件と別プロセス再開1回。長時間・多数ターン、通常利用での任意発話、構成や出力経路を変えた場合、音声末尾の自然さ、透かしの独立復号は未検証。再受入の本人聴感では2件目の途中停止を確認し、発話末尾の違和感も報告された。 [品質の切り分け](audio-tail-quality-followup.md)

## 統合と証拠保全

S28専用の `session_gate.py`、`session_operator.py`、`session_verify.py` は、当日承認・固定計画・専用の未使用出力先・回数制限を実施する限定受入経路。S28のproofを子側でも照合する。通常GUIと音声・保存ownerを再利用し、通常起動からS28の実行入口へ接続しない。受入経路と読み取り検証器は後続の限定検証に再利用する。 [親子入場条件](../app/s11/session_gate.py) · [限定GUI](../app/s11/session_operator.py) · [正式検証器](../app/s11/session_verify.py)

両計画のハッシュ対象になった[初回受入文書](s28-audio-session-acceptance.md)と[再受入計画文書](s28-audio-session-stop-followup.md)は作成時の記述を保持する。初回計画の「未承認」と再受入計画の「次回」は、それぞれ固定時点の表記。現在の判定と消費済みの実行先は本書で参照する。旧承認を使った再実行は行わず、新しい限定試験には別の固定計画と明示承認を要する。

根拠の `outputs/` はHERNEWWINGSの `codex/s28-audio-session` worktreeにある。統合先からは実行時worktreeで同じ相対パスを開く。固定計画、原証拠、試験DB、音声・モデル資産はローカル保護対象。フォローアップ時に初回32件・再受入43件のJSONのハッシュを集計し、判定・閉鎖・物理帰還・DBがそれぞれ保存値と一致すること、固定検証器で再受入PASSを読み取り再確認した。

通常RealTTS NO-GO、SilentCipher正式許諾UNKNOWN、[S27の技術PASSと過去8件の正式UNKNOWN](s27-completion-handoff.md)、S28初回の正式UNKNOWN、透かし・保存・所有権・物理終了の契約を維持する。
