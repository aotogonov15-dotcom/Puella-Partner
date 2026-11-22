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
- Codex Usage の定例取得・記録は省略し、大きな節目、利用上限接近時、その他必要な場合に確認する。取得した共有枠の使用率を Task 単独の消費量と断定しない。実 Model / Effort、成果、検証結果、残課題の記録は継続する。

## 安全境界

- `Irodori-TTS` と `Aratako/Irodori-TTS`、その他の upstream repository は読み取り専用。upstream への書き込みは禁止。
- 実API、実GPU/TTS、LoRA学習、依存関係の導入・更新やOS・runtime設定等の環境変更は、別途明示された承認範囲でのみ行う。既存環境で承認された通常の編集・テストまで環境変更扱いに広げない。
- private な音声、モデル、データ、認証情報を commit しない。会話本文や秘密をログや repository 文書に載せない。

## Git操作

- branch 切替・add・commit など状態を変更する Git 操作の前にも repository root、branch、status を確認する。
- 許可された開発タスク内では feature branch の作成・切替、編集、テスト、diff/status、必要な add と local commit を行える。Puella の通常 push はユーザーが対象を個別に明示して承認した場合だけ行える。
- force push、履歴書換え、破壊的 reset/clean、無許可の remote/Git config 変更は既定で禁止。例外には対象と影響を明示した別のユーザー指示が必要。
- merge、local/remote branch の削除、remote の削除・付替え、tag/release 公開、指定された Puella 対象以外への push は、それぞれ事前の明示的なユーザー承認が必要。
- 特に merge と branch 削除を通常の feature 作業の一部として扱わない。

## 設計と検証の入口

- 現行コード・従来経路の契約は [docs/architecture.md](docs/architecture.md)、判断理由は [docs/decisions/](docs/decisions/) から確認する。最新運用方針、明示採用された2026-11-02仕様補遺・S0との優先関係と所在は [開発運用方針](docs/development-policy-2026-11-02.md) を参照する。
- 環境構築、起動、テストのコマンドは [README の開発節](README.md#開発) を参照する。
- テストは観測可能な振る舞い、実装は現在の実際の動作の証拠。文書・テスト・実装が食い違う場合は矛盾と承認済み変更履歴を確認し、意図した動作を確定してから必要な箇所を揃える。

## Codex 開発運用

詳細は [2026-11-02 開発運用方針](docs/development-policy-2026-11-02.md) に従う。操作上の安全・Git境界を維持し、明示採用された仕様・保証の改訂と段階的再設計を、各Taskで許可された範囲内で進める。設計承認だけで実装・実行の許可が増えることはない。

### Implementation — Sol

- Task の目的・acceptance criteria をもとに、調査・設計・実装・テスト・自己修正・local commit まで自律的に進める。通常の実装判断で逐一ユーザー承認を求めない。
- 未承認の重要な設計変更・保証緩和・scopeの大幅拡張が必要なら、その操作前に相談する。承認済みS0に沿う責任分離やOwner置換など、許可されたTask内の実装判断だけで再承認を求めない。
- サブエージェントは独立調査・検証・レビューに有効な場面で活用し、人数や役割は固定しない。主担当が結果を検証・統合する。

### Independent Review — Astra

- 内部の自己レビュー・サブエージェント確認と、重要変更へのAstra / Very High独立レビューを区別する。全Taskに固定のレビュー回数を課さず、再レビューは修正と影響範囲に集中する。

- 実装報告を鵜呑みにせず、実コード・ADR・テスト・必要な独立 probe から評価する。blocking findings は再現条件・原因・期待動作・修正方向を示す。
- 最後に Sol へ直接渡せる簡潔な Review Handoff（判定、blocking findings、必要な回帰検証、未解決事項）を付ける。
- review-only Task では実装変更や commit をしない。

### Review Handoff

- Sol は Astra の finding を実コードで検証し、修正方法を自ら判断する。必要な修正・回帰テスト・自己検証・local commit まで自律的に進める。
- 単純な修正のたびに新しい設計調査 Task を作る必要はない。未承認の設計変更が必要な場合は、その変更の実施前に承認を求める。

### User / ChatGPT

- 製品目標・優先順位・重要な architecture decision・レビュー結果・統合可否を判断する。Codex への Task は目標・制約・acceptance criteria を中心に簡潔にする。
