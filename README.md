# Irodori-Partner

キャラクターAIパートナーアプリ

Irodori-TTSの音声生成機能を利用し、会話・立ち絵・記憶・検索機能を統合する。

## セットアップ

Python 3.10 以上と uv を用意して、依存関係を同期します。

```powershell
uv sync
```

## 起動

```powershell
uv run python -m app.main
```

## 構成

デスクトップUIは `app/main_window.py` が全体の左右レイアウトとWidget間の最小限の連携を担当します。
再利用しやすい画面部品は `app/widgets/` に分け、`CharacterPanel` が立ち絵表示、`ChatPanel` が会話履歴・入力・送信操作を担当します。

## テスト

```powershell
uv run pytest
```
