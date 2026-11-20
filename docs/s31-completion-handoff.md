# S31 Structured Outputs 完了引継ぎ

2026-11-20。**改訂済み固定計画による通常GUIの限定実LLM総合受入はPASS。** S31の限定総合受入を技術的に完了とする。音声はFakeを使用した。

## 実装と改善の経緯

平文モードは返答全文を表示・保存し、閉じた本人発話を逐次抽出する。実LLM受入では、他者引用が本人発話に入れ子になるケースと、指示の修正後に本人発話の括弧が欠落するケースが空SUBで発生した。HTTP接続に追加した構造化モードは、発話・描写・引用を順序付きの区間として一度に受け取り、全区間の検証後に全文を組み立てる。GUI・SQLite・次回履歴で同じ全文を使い、本人発話だけを既存のchunkerへ渡す。設定は既定OFF。 [設計と通常GUIの契約](s31-dialogue-speech.md)

最初の構造化総合受入では、初回MAINの本人発話が1区間で、動作描写が発話前にあったため、当時の文章構成条件で会話品質FAILとなった。改訂計画は、自然な文章構成を許容しつつ、本人発話の存在、話者の意味、必要な記憶、履歴分離、全文・音声・終了の整合を評価した。複数発話の順序は模擬HTTP／Fake回帰でも検証した。 [改訂理由と判定条件](s31-structured-product-sequence-acceptance.md)

## 実LLM受入記録

| 試行 | 正式判定 | 当時の観測 | 原判定 |
| --- | --- | --- | --- |
| 平文の初回 | MAIN PASS／SUB FAIL／復帰MAIN NOT_RUN | 本人発話の中に他者引用。空SUBの音声0 | [終了照合](../outputs/s31-llm-20261120-once/evidence/operator-close-verification.json) |
| 平文の再受入 | MAIN PASS／SUB FAIL／復帰MAIN NOT_RUN | 他者引用は独立。本人発話の括弧が欠落し、空SUBの音声0 | [正式判定](../outputs/s31-llm-20261120-quote-reaccept/evidence/formal-verdict.json) |
| 構造化の空SUB単独 | SUB PASS | 本人発話・動作描写・他者引用、共有メモ、全文保存、Fake再生、終了を確認 | [正式判定](../outputs/s31-llm-20261120-structured-sub-once/evidence/formal-verdict.json) |
| 構造化の最初の総合受入 | MAIN FAIL／SUB NOT_RUN／復帰MAIN NOT_RUN | 初回MAINで当時の文章構成条件を満たさず停止。構造・保存・Fake音声と終了はPASS | [正式判定](../outputs/s31-llm-20261120-structured-sequence-once/evidence/formal-verdict.json) |
| 改訂計画での総合再受入 | MAIN PASS／SUB PASS／復帰MAIN PASS | 各段階の構造・会話品質・技術がPASS | [正式判定](../outputs/s31-llm-20261120-structured-product-sequence-once/evidence/formal-verdict.json) |

総合再受入では、初回MAINが集合場所と持ち物を自然な敬体で伝えた。空SUBでは共有メモとSUB固有情報を本人が発話し、動作描写と案内係の引用を分けた。復帰MAINは初回の持ち物を引き継ぎ、共有メモを反映した。SUBの情報は送信履歴にも返答にも混入せず、MAINで未把握の合言葉は推測しなかった。送信履歴は0／0／1組。3件のGUI・確定返答・SQLiteで全文が一致し、本人発話だけを2／2／3チャンクに分けて順にFake再生した。全参照を解放し、残留WAVは0件、通常終了後のプロセス終了コードは `0`。

- 実行HEADは `8ad6479acf9b112a6b1d9bf6a98295c9fa9998a0`、製品基準は `659acc5b927ff757ac61f7e445bac76d25038a4d`。 [固定計画](s31-structured-product-sequence-plan.json) · [検証器](../scripts/s31_structured_sub_trial.py)
- `gpt-5.4-mini-2026-03-17`、`reasoning.effort=none`。3 POST、HKCUのキー値読取3回、再試行0。入力2,018、出力260、キャッシュ入力0、推論出力0トークン。推計USD 0.00268350、計画額USD 0.029952、運用上限USD 0.05。請求明細は未照合。
- 原証拠は各試行のGit管理外 `outputs/` に保持する。会話本文は隔離SQLiteに保全する。総合再受入の正式判定のSHA-256は `ae3a7bc967b853154f29603617a5b58b11c08f2886110ac77bf6d9c5b0eb38c4`。照合対象は段階ごとの証拠、使用量、SQLite、終了記録。固定計画の単回枠と隔離先は使用済み。

## 統合準備と残件

統合元は `codex/s31-quote-followup`。準備時のローカル `main` と `origin/main` の追跡refはともに `6b6c95d24cfa934f4cfcb3c47b0a6501901f9935`。同コミットから候補までは直線履歴で、ff-only可能。製品コードは実LLM実行時のHEADおよび独立レビュー済みの製品基準と一致する。統合時は別承認の対象SHA、実リモートSHAと公開範囲、保全対象を再照合する。

構造化GUI接続と改訂計画のAstra独立レビューGO、および改訂時の関連回帰99件PASSを再利用した。完了整理では固定ファイルと証拠のハッシュ、SQLiteの整合と終了、mainからの差分を読み取り専用で確認した。また、隔離した設定とバックアップを対応前のmainの検証に通し、ON設定の拒否と、対応版でOFFを保存して作った新規バックアップの受理を確認した。設定の旧版互換性は[操作ガイド](text-first-guide.md#更新旧版との互換性と既知の制約)を参照。

長時間・多数ターン、別のキャラクターや引用表現での意味上の話者分類、実TTS接続は未検証。旧S7起動probeの既知6 FAIL、旧実験器の17セットアップエラー、旧製品結合の8 FAILは既存記録に残す。S27〜S30の正式判定・原証拠・保全WAV、S30有線比較INCOMPLETE、通常RealTTS NO-GO、SilentCipher正式許諾UNKNOWNを維持する。

統合後の優先候補は、テキスト先行版の日常運用受入。空の保存先での初回起動、複数会話の継続、途中取消、終了・再開、バックアップ復元をオフラインで一続きに検証し、現行の操作に合う起動probeを整備する。
