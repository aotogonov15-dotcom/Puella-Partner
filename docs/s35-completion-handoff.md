# S35 テキスト先行版の2日間本人試用 完了引継ぎ

2026-11-21・22（日本時間）。**固定計画による本人試用は総合PASS。** Windows 1台の通常GUIで、本人が合成キャラクター2名に4回送信し、各返答の会話品質を確認した。各回の構造・会話品質・技術判定はすべてPASS。 [固定計画](s35-two-day-pilot-plan.json) · [試用手順](s35-two-day-pilot.md) · [最終照合記録](../outputs/s35-user-text-pilot-once/evidence/s35-final-verification.json)

## 確認できた範囲

| 日・会話 | 送信した直前履歴 | 会話品質の観測 | 原判定 |
| --- | ---: | --- | --- |
| 1日目・紬 MAIN | 0 | 穏やかな敬体で集合場所を伝え、持ち物を一つ提案した | [第1段階](../outputs/s35-user-text-pilot-once/evidence/step-1-result.json) |
| 1日目・紬 空SUB | 0 | 共有メモとSUB専用情報を本人の発話で伝え、係員の引用と動作描写を分けた。MAINの情報は混入しなかった | [第2段階](../outputs/s35-user-text-pilot-once/evidence/step-2-result.json) |
| 2日目・紬 MAIN再開 | 1 | 前日の集合場所・実際に選んだ品・共有メモを引き継いだ。SUB専用情報は送信履歴にも返答にも混入しなかった | [第3段階](../outputs/s35-user-text-pilot-once/evidence/step-3-result.json) |
| 2日目・リク 空MAIN | 0 | リクの口調で工作を提案した。紬の会話や共有メモは送信履歴にも返答にも混入しなかった | [第4段階](../outputs/s35-user-text-pilot-once/evidence/step-4-result.json) |

4件とも確定返答・GUI表示・SQLiteで全文が一致した。初日終了後の別プロセスで、元の隔離保存先と初日の送信回数・使用量を引き継いだ。日別バックアップを検証し、別フォルダー `recovery-check` のSQLiteと対象ファイルが初日のバックアップと一致することを確認した。元のSQLiteは成功4件、復元先は初日の成功2件。復元先でのPOST・キー値読取は0件。SQLiteの整合性・外部キーは正常で、両日のプロセス終了コードは `0`。音声はOFF、残留WAVは0件。 [初日の終了記録](../outputs/s35-user-text-pilot-once/evidence/day-1-process-exit.json) · [2日目の終了記録](../outputs/s35-user-text-pilot-once/evidence/day-2-process-exit.json)

| 日 | POST | HKCUキー値読取 | 入力tokens | 出力tokens | 推計USD |
| --- | ---: | ---: | ---: | ---: | ---: |
| 1日目 | 2 | 2 | 1,201 | 164 | 0.00163875 |
| 2日目 | 2 | 2 | 1,082 | 227 | 0.00183300 |
| 合計 | 4 | 4 | 2,283 | 391 | 0.00347175 |

対象モデルは `gpt-5.4-mini-2026-03-17`、`reasoning.effort=none`、`service_tier=default`。再試行0、キャッシュ入力0、推論出力0。推計は応答のusageと当日照合した標準単価に基づく。運用上限はUSD 0.05。プロバイダーの請求明細は未照合。 [当時の単価・試用条件](s35-two-day-pilot.md#条件と承認)

## 原証拠と統合準備

- 実行commitは `30ef0bc886e2b941a1e1a713364342a97e54cfcd`。承認済み2日間の枠は使用済み。固定計画、起動器、台帳のSHA-256を実行commitのGit blobと現行ファイルの両方で照合した。 [実行条件の原記録](../outputs/s35-user-text-pilot-once/evidence/binding.json)
- 原証拠はGit管理外の `outputs/s35-user-text-pilot-once/` に保全する。最終照合記録のSHA-256は `51d3d6a615bebbffe808778284ea127eb53a92a19a5762a459671d65339a9d66`。パスをルート相対の `/` 区切りにして昇順に並べ、各行 `パス:sha256` とLFを連結した、69ファイル全体のSHA-256は `8aa4d1cd7a1f352e3a68d80fdf89d53b7bd03e71f60e1575b6ce03c55848517a`。照合には試用台帳、各判定、使用量、終了記録、元データ、日別バックアップ、復元先を含めた。起動監督ログもGit管理外に保持する。会話本文は隔離データに保全し、キーの値は記録しない。
- 準備時の関連回帰286 PASS、Astra / xhighの独立レビューGO（対象回帰30 PASS、ブロッカー0件）を再利用した。完了整理では実行証拠を読み取り専用で再照合し、統合差分を確認した。 [準備時の回帰結果](../outputs/s35-final-verification.xml)
- 統合元は `codex/s35-two-day-text-pilot`。確認時のローカルmainと `origin/main` の追跡refはともに `0d1b26d7f5a99bbbfb5ac4c19b86dee47148c147`。直線履歴でff-only可能。mainとの差分はS35専用ランチャー・永続台帳・固定計画・回帰・引継ぎ文書と、HTTP本文の任意フィールド `service_tier=default` の許可。通常GUIの既定要求は従来どおりこのフィールドを付けず、S35の送信枠は通常GUIに適用されない。統合時は別承認の対象SHA・実リモートSHA・公開範囲を照合する。
- S27〜S34の既存判定・原証拠・保全WAVを照合した。S7の過去6 FAILと現行6 PASS、旧製品結合8 FAIL、旧実験器17セットアップエラーは区別して保持する。通常RealTTS NO-GO、SilentCipher正式許諾UNKNOWN、S30有線比較INCOMPLETEを維持する。 [既存回帰の整理](s32-daily-text-acceptance.md#回帰と過去記録)

## 残課題と次の優先Task

今回確認したのは、固定入力、音声OFF、単一モデル、Windows 1台、合成キャラクター2名、2日で4件の通常GUI操作。自由入力での長時間・多数ターン、他環境や実データの移行・復元、実請求との突合、実TTS接続は未検証。復元先の確認はデータ照合までを対象とした。

次の優先Taskは **通常GUIでの有料接続・使用量表示の日常運用整備**。現行の送信回数表示は起動単位で、通常GUIの参考単価は今回使ったモデルを扱わない。利用者が送信直前に適用モデル・送信範囲・料金目安を確認し、再起動後も保存済みの使用量、推計費用、未照合を見分けられるようにする。起動時CLOSED・本人同意・自動再送なしを維持し、推計と請求、通常GUIの起動ごとの枠とS35の固定予算を画面上で混同しない。まず隔離DBと模擬HTTPで、設定から送信・終了・再開までと、料金未登録・usage欠落時の表示を確認する。実API、実データ移行、実TTSは個別の承認範囲とする。 [通常GUIの設定と単価表](../app/normal/settings.py) · [テキスト先行版の利用ガイド](text-first-guide.md)
