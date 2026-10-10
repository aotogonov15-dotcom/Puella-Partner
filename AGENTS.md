# Puella-Partner 作業ガイド

## 対象と作業環境

- このガイドの対象は Puella-Partner repository のみ。
- 主な開発環境は Windows と PowerShell。
- 開発者向けの説明文書は主に日本語で書く。識別子、API、コマンド、標準技術用語は英語を使ってよい。

## 開始・終了確認

- 作業開始時と終了時に `scripts/verify_repo_state.ps1` で repository、branch、変更、untracked、remote を確認する。スクリプトが使えない場合は同等の読み取り専用 Git コマンドで確認し、理由を報告する。
- 期待 branch、許容する untracked path、`origin/main` と `HEAD` の一致要否などの動的条件は各タスクの指示から渡す。
- 予期しない差分や remote の変化は報告して影響を評価する。自動で reset、clean、stash などを使って修復しない。
- 変更後は対象に見合う検証を行い、変更内容、テスト結果（未実施なら理由）、`git diff` と `git status` による Git 状態、local commit SHA、未検証・未解決事項を報告する。
- Task の開始・終了時に確認可能な Usage を取得し、最終報告に記録する。取得できない場合はその旨を示す。共有枠の使用率を Task 単独の消費量と断定しない。

## 安全境界

- `Irodori-TTS` と `Aratako/Irodori-TTS`、その他の upstream repository は読み取り専用。upstream への書き込みは禁止。
- 実 OpenAI API、実 GPU/TTS、LoRA 学習は、そのタスクで明示的に許可された場合だけ実行する。
- private な音声、モデル、データ、認証情報を commit しない。会話本文や秘密をログや repository 文書に載せない。

## Git操作

- branch 切替・add・commit など状態を変更する Git 操作の前にも repository root、branch、status を確認する。
- 許可された開発タスク内では feature branch の作成・切替、編集、テスト、diff/status、必要な add と local commit を行える。Puella の通常 push はユーザーが対象を個別に明示して承認した場合だけ行える。
- force push、履歴書換え、破壊的 reset/clean、無許可の remote/Git config 変更は既定で禁止。例外には対象と影響を明示した別のユーザー指示が必要。
- merge、local/remote branch の削除、remote の削除・付替え、tag/release 公開、指定された Puella 対象以外への push は、それぞれ事前の明示的なユーザー承認が必要。
- 特に merge と branch 削除を通常の feature 作業の一部として扱わない。

## 設計と検証の入口

- 現在承認された設計は [docs/architecture.md](docs/architecture.md) から読む。重要な判断の理由は [docs/decisions/](docs/decisions/) を参照する。
- 環境構築、起動、テストのコマンドは [README の開発節](README.md#開発) を参照する。
- テストは観測可能な振る舞い、実装は現在の実際の動作の証拠。文書・テスト・実装が食い違う場合は矛盾と承認済み変更履歴を確認し、意図した動作を確定してから必要な箇所を揃える。

## Codex 開発運用

以下は既存の設計・検証・安全・Git 規則を緩和せず、各 Task の許可範囲内で適用する。

### Implementation — Sol

- Task の目的・acceptance criteria をもとに、調査・設計・実装・テスト・自己修正・local commit まで自律的に進める。通常の実装判断で逐一ユーザー承認を求めない。
- 重大な architecture 変更、既存契約の緩和、scope の大幅拡張が不可避なら、その変更へ進む前に停止して相談する。

### Independent Review — Astra

- 実装報告を鵜呑みにせず、実コード・ADR・テスト・必要な独立 probe から評価する。blocking findings は再現条件・原因・期待動作・修正方向を示す。
- 最後に Sol へ直接渡せる簡潔な Review Handoff（判定、blocking findings、必要な回帰検証、未解決事項）を付ける。
- review-only Task では実装変更や commit をしない。

### Review Handoff

- Sol は Astra の finding を実コードで検証し、修正方法を自ら判断する。必要な修正・回帰テスト・自己検証・local commit まで自律的に進める。
- 単純な修正のたびに新しい設計調査 Task を作る必要はない。未承認の設計変更が必要な場合は、その変更の実施前に承認を求める。

### User / ChatGPT

- 製品目標・優先順位・重要な architecture decision・レビュー結果・統合可否を判断する。Codex への Task は目標・制約・acceptance criteria を中心に簡潔にする。
