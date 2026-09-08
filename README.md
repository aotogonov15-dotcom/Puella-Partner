# Irodori-Partner

キャラクターAIパートナーアプリです。

立ち絵表示とテキスト会話を行います。ユーザーが入力した文章はOpenAI Responses APIへ送信され、生成されたテキスト応答を会話履歴へ表示します。

## セットアップ

Python 3.10以上とuvを用意して、依存関係を同期します。

```powershell
uv sync
```

## OpenAI APIキー

OpenAIのテキスト応答を利用するにはAPIキーが必要です。APIキーはコードへ直接書かず、環境変数`OPENAI_API_KEY`へ設定してください。

PowerShellの例:

```powershell
$env:OPENAI_API_KEY="sk-..."
```

モデルは環境変数`OPENAI_MODEL`で変更できます。未設定時は`gpt-5-mini`を使用します。

```powershell
$env:OPENAI_MODEL="gpt-5-mini"
```

`.env`はGit管理対象外です。APIキーや秘密情報をGitへコミットしないでください。

## キャラクター設定

AIの表示名や返答の性格づけは`config/characters/madoka.json`で設定します。

主な項目は以下です。

- `character_id`: キャラクターを識別するID
- `display_name`: 会話履歴に表示する名前
- `first_person`: AIが使う一人称
- `personality`: 性格の特徴
- `speaking_style`: 話し方の特徴
- `relationship`: ユーザーとの関係
- `response_rules`: 返答時に守るルール

JSONを編集すると、表示名、性格、話し方、返答ルールを変更できます。APIキーなどの機密情報はキャラクターJSONには書かず、`OPENAI_API_KEY`などの環境変数で管理してください。

音声設定の`voice.enabled`が`true`の場合、アプリのevent loop開始直後にIrodori-TTS worker/modelを事前読み込みし、OpenAIの返答完成後に音声を生成します。事前読み込みに失敗してもtext chatは利用でき、後続の音声生成で再試行します。参照音声はproject root基準の相対pathで指定し、private assetは`assets/private/`へ配置してください。

既定では、隣接する`../Irodori-TTS` repositoryと、その`.venv/Scripts/python.exe`を使用します。別の場所を使う場合は`IRODORI_TTS_ROOT`と`IRODORI_TTS_PYTHON`で上書きできます。生成timeoutは`IRODORI_TTS_TIMEOUT_SECONDS`で変更できます。

実modelを使った手動確認は、private参照音声を配置したうえで`uv run python -m scripts.manual_tts_smoke`を実行します。既定ではpreload後に生成し、比較用のcold generateは`--no-preload`、同一workerでの繰り返しは`--repeat 2`で確認できます。

TTS有効時は、`[ChatTiming]`ログの`user_submit`、`assistant_reply_complete`、`tts_request_start`、`tts_generation_complete`、`playback_start`で、入力から実再生開始までを追跡できます。`app_tts_elapsed`はPartnerがTTS requestを受け付けてから成功responseを確定するまでのwall time、`worker_generation_seconds`はIrodori-TTS workerが報告する生成処理時間です。

## 起動

```powershell
uv run python -m app.main
```

`OPENAI_API_KEY`が未設定でもアプリは起動できます。その場合、送信時に画面へ設定が必要であることを表示します。

## 構成

デスクトップUIは`app/main_window.py`が全体の左右レイアウトとWidget間の連携を担当します。

再利用しやすい画面部品は`app/widgets/`に分けています。`CharacterPanel`は立ち絵表示、`ChatPanel`は会話履歴・入力欄・送信操作を担当します。

OpenAIとの通信は`app/services/openai_chat_service.py`、バックグラウンド実行は`app/workers/chat_worker.py`が担当します。

## テスト

```powershell
uv run pytest
```
