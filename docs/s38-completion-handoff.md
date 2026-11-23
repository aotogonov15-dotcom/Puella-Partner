# S38 参照音声デモの完了引継ぎ

2026-11-23 JST。**本人提供の参照WAVによる隔離Windows GUIデモは技術PASS**。実行commitは `ced5ae7e5a2f4c5df2f2c095500840b0b26acfde`、固定計画のSHA-256は `a1eaa499e39d5984e2b168c486d659db48a8280b2bcdd78b56bed18da038cefa`。 [固定条件と判定基準](s38-reference-voice-demo.md)

## 確認結果

- 参照準備・短文生成・透かし済みWAVの再生を各1回完了した。AW920H BT、Windows音量10%、アプリゲイン0.05。生成要求から再生開始マーカーまで約1.51秒。実LLMは0 POST、USD 0、再試行0。
- 隔離GUIの固定返答全文1件とSQLiteの一致・整合性を確認した。再生終了後はWAV参照を解放し、生成WAVの残存0件。音声workerを含むnativeプロセス4件の帰還を確認し、native側・GUIランチャーは終了コード0。
- 本人の聴感は総合所感「いいね」。声の近さ、自然さ、語尾、体感待ち時間の個別評価は未取得。別テキスト・別参照・別出力、連続利用、実LLMとの接続は未検証。
- 実行前の関連回帰422 PASS、最終の参照GUI回帰12 PASS。Astra / xhighの独立レビューは限定実行の準備についてGO。

## 証拠と次の統合判断

- 原記録は実行worktreeの `outputs/s38-reference-demo-once/evidence/` と `outputs/s38-reference-demo-preparation/` に保全する。`result.json` のSHA-256は `78dd3606ddfec7ffcf5ec76e37ed0f3d3adf6d40de47f9b3d61d82496da29fd2`、`live-technical-completion.json` は `6b41e6baaf1bbc21fcdb9a818dcd1d7a9581e006c072556acbe414bfa1873855`、`live-listening-feedback.json` は `62c7f380d707b2ea6516a33f9f9774c0685b91d9a39fdf830840eb07c36a5032`。
- 元WAVは保全した。試験用コピーは実行worktreeの `outputs/s38-reference-demo-once-inputs/` に限り、本人と合意した保持条件は試聴と結果確認の完了まで。コピーの処分は別途扱う。会話・音声データはGitへ含めない。
- 統合差分は専用の試験経路、共通のnative受渡し・証拠出力の必要な変更、準備器とテスト、引継ぎ。基準mainは `4341f1734900dd747856c9b6fc5c61bfd615553d`。実行承認枠は使用済み。通常RealTTS NO-GO、SilentCipher正式許諾UNKNOWN、S30有線比較INCOMPLETE、既存の正式判定・原証拠・保全WAVは維持する。
