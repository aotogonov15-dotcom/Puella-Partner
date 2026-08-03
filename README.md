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
