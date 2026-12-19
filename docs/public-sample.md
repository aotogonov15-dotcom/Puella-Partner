# 公開用キャラクターと素材の扱い

## 最初の設定から変えたこと

[Issue #7](https://github.com/aotogonov15-dotcom/Puella-Partner/issues/7) で、話し方や返答の方針を画面や通信処理から独立して変更できるようにすることを決めました。[PR #8](https://github.com/aotogonov15-dotcom/Puella-Partner/pull/8) では、設定を JSON から読み込み、必要な項目を検査してから応答生成に渡すようにしています。

初期の試作には、既存作品を参考にした可能性のあるキャラクター設定がありました。当時の Issue、PR、過去のファイルには試作時の名称や設定が残っています。現在の[あかりの設定](../config/characters/akari.json)は、星を観察しながら小さな発見を記録する相手として書き直しました。観察したことと推測を分け、必要なら短い具体例で補う話し方です。

この設定は従来の開発画面 `app.main` 用です。`app.normal` と Windows 配布版にはそれぞれの会話ストアがあり、この JSON を書き換えても保存済みのキャラクターには反映されません。

## 画像と音声

| 対象 | 内容 |
|---|---|
| [星を抱くうさぎ](../app/art/starlight.svg) | Puella Partner 用のイラスト。[v0.1.0 に含まれる SVG](https://github.com/aotogonov15-dotcom/PuellaPartner/blob/v0.1.0/app/normal/lab_art/starlight.svg) と同じファイルを開発画面にも使用 |
| [試作画面](puellalab-preview.png) | 配布版のもとになった PuellaLab の初回画面。会話を送る前の状態 |
| 開発画面のあかり | 音声 ID と LoRA を指定せず、参照音声を読み込まずにテキストで選択可能 |
| [音声定義の書式例](../config/voices/example.json.example) | 説明用の架空のパスを記載した例。自動では読み込まれず、対応する音声ファイルは同梱しない |
| Windows 配布版 | [保存済みの返答を手動で読む処理](https://github.com/aotogonov15-dotcom/PuellaPartner/blob/v0.1.0/app/normal/partner_reader.py) が利用者の PC にある Windows 音声を使用 |

このサンプルには個人の録音、学習済み音声モデル、Live2D のモデルや SDK を含めていません。手動の音声検証では、利用する権利のあるファイルを自分で指定する必要があります。実験用ライブラリなどの権利表示と出典は [資料一覧](../app/smoke/stage_b_notices/manifest.json) に、配布版のライブラリは [THIRD_PARTY.txt](https://github.com/aotogonov15-dotcom/PuellaPartner/blob/v0.1.0/docs/partner/THIRD_PARTY.txt) に記録しています。

## オフラインで確認する

[開発環境](../README.md#セットアップ) で、次のコマンドを実行します。

```powershell
uv run python -m pytest -q tests/test_public_character.py
```

[テスト](../tests/test_public_character.py) では、一時フォルダーから設定を読み込み、音声サービスを呼び出さずに選択の準備ができることを確認します。音声を設定した別のテスト用キャラクターには音声の選択肢が残ること、同梱の SVG が実際の Qt 画面部品に表示されることも検査します。手動検証用のスクリプトには参照音声を指定せず、音声処理の開始前に終了することを確認します。

[README に戻る](../README.md)
