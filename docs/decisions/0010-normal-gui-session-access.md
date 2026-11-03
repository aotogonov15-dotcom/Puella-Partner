# ADR-0010: 通常GUIの起動中だけのAPI有効化

日付: 2026-11-03。S7の実装判断。実API試験とGit統合は別承認。

## 背景

S1〜S6で会話/保存とResponses HTTP処理を分離した。
S6の通常GUIは外側のtrusted operator guardを必要とし、製品の手動会話としては有効化できない。
S6限定実API試験は成功したが、固定4要求のoperatorを通常利用のauthorityへ流用しない。

S7のユーザー指示は通常GUIの明示有効化・無効化を実装し、今回は模擬HTTPだけで検証することである。
旧source/issuer/実TTSは引き続きCLOSED/NO-GOであり、設計採用だけで本Taskの実通信許可は増えない。

## 判断

- 新しい通常入口だけがSessionRuntimeを構成する。起動時はCLOSED。
  接続先やモデル選択では開かず、本人の同意と有効化操作で起動中だけ許可する。
- S6のRuntime標準guardと旧sealは変更しない。新通常経路の外側operator必須条件だけを、
  その通常GUI内の明示session有効化へ置き換える。
- 許可は永続化しない。disable・設定保存・接続先変更・終了・中断/復帰・APIエラー・終了不明で失効する。
  要求は許可epochと取消状態を固定し、再有効化で古い要求を復活させない。
- workerは純粋な失効状態だけを確認し、Qt controllerの所有・更新をGUI threadへ残す。
- 資格情報は要求時だけ既存HKCU sourceから読み、遅いOpenKeyの後にも再確認する。
  既存handle/streamのcloseは許可失効から独立して必ず担当を保持する。
- 会話・保存・終了は既存の単一ownerを維持し、新しいissuer、保存owner、trial予算台帳を追加しない。
- 引数なし起動は本人に保存先を選んでもらう。旧実データ/AppDataの自動採用や移行を追加しない。

## 残る制約

GUI同意は同じローカル操作主体を信頼する製品上の境界であり、任意Python実行から秘密を隔離するsandboxではない。
失効は既にnativeへ受理された同期処理を瞬時に取り消さない。戻った値の公開を止め、終了責任を保持する。
native構築前の物理終了UNKNOWN、Qtの元クラッシュ発生命令未特定、usage欠落時の実請求不明は継続する。

## 検証

[通常GUI契約](../s7-normal-gui.md)に操作と保証を記す。
模擬Registry/HTTPとfresh Qt processで、有効化前の副作用ゼロ・失効競合・保存/停止/切替/再起動を確認する。
実APIの通常GUI確認は、最終SHAとモデル・送信内容・回数・費用を確定した別承認で行う。
