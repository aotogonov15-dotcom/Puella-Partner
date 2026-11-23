# S44 登録音源の通常GUI単回試聴

S43 `9da3da0d08e660178e99ac153d8d79bad8f7ecbd` が製品基準。現在のIrodori-TTSと透かし処理を使い、通常GUIの「キャラクター音声」に渡した登録WAVで固定文1件を試聴する。S38の実機試験と区別するため、S44専用の計画・開始印・終了証拠を使う。 [S43の接続](s41-managed-voice-acceptance.md#s43の通常gui接続) · [S38の完了記録](s38-completion-handoff.md)

## 固定案

- 新規の隔離GUIで固定のあかりを選び、MAINを1件だけ作成する。入力「音声の動作を確認してください。」に対して「これは音声の動作確認です。」の固定返答を表示・SQLite保存する。実LLMは0 POST、USD 0。
- 新しく許可された本人の録音を別フォルダーに一時コピーし、SHA-256・形式・用途・保持期限を固定する。起動後に通常の保存担当がそのコピーをあかりの参照音源として登録する。登録完了、パス、WAVの一致を確認してからMAIN作成と音声準備を受け付ける。候補は前回の本人の録音原本。
- モデルロード、参照準備、生成、実再生は各1回。準備済みhandleだけで生成し、同じhandleとcache hitを確認する。再試行0、モデル・音源・出力の自動切替なし。全体期限は10分。現在のIrodori-TTS・GPU・固定出力候補はS38の基準を再利用する。
- アプリゲイン0.05。実行直前に固定出力と本人の低音量を確認する。切替・取消・欠損・同一性の差異、未決着の保存・終了、出力変化・期限超過があれば次の音声操作を停止する。
- 正常終了時は生成WAVの参照解放・処分、音声とDBの帰還を確認する。入力の一時コピーと隔離保存先の登録WAVは保持期限に従って別途扱う。元の録音と会話本文は安全に保全する。

## 実行先と照合

保存先と証拠は新しい試験worktreeの `outputs/s44-managed-reference-once/`、登録元コピーと用途記録は `outputs/s44-managed-reference-once-inputs/`、固定計画とinventoryは `outputs/s44-managed-reference-preparation/`。S38の原証拠・保全WAV・実行先を再利用しない。

`scripts/prepare_s38_reference_demo.py check-base` は既存の固定基準を照合する。新しい音源の利用・保管条件を確認した後、`freeze --managed` でS44の対象SHA、音源SHA-256とbytes、保持期限を固定する。S40が登録できる24 MiBまでを受け付ける。出力先・runtime・入力を照合した後、新しい計画ハッシュと実行条件を明示して試聴の承認を得る。 [準備器](../scripts/prepare_s38_reference_demo.py)

## 判定

技術PASSには、登録したあかりの正しいWAV、GUIとSQLiteの固定本文1件、透かしの適用に成功した生成結果1件、同じ低音量出力への再生1回、source解放と正常終了が必要。透かしの独立した検出器による検出はこの単回試聴の対象外。声の近さ、自然さ、語尾、待ち時間は本人の所感として技術判定と区別する。

模擬Native・無音再生でS44の動線を確認した。登録失敗と保存担当の帰還未確認、音源差異、古いhandle、回数超過を故障注入した。Windowsの専用アクセス制限、Qtを読まない隔離子の起動条件を含む。固定した本人のWAVでの実行は、入力の固定と明示承認後の確認事項。 [オフライン受入](../tests/test_s44_managed_reference_once.py) · [隔離子の試験](../tests/test_s44_isolated_child.py)

関連回帰424件PASS。Astra / xhighの独立再レビューはGO。登録中の専用フォルダーを保護し、登録後と物理終了後のWAVを照合する。実装・検証はSol / xhigh。 [回帰結果](../outputs/s44-managed-reference-final.xml)
