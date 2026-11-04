# S24 S11 operatorの現main互換性修正

基準main: `a8ff4bc9fa6688be7dd07ea8ad7427229ced4929`。
対象はS11専用operatorと、S16以降の初回MAIN明示作成仕様の接続。
実GPU・モデルロード・実TTS・実API・資格情報・依存環境変更は行わない。

## 再現と原因

基準コードの既存S11模擬Native統合テスト
`test_one_synthetic_turn_uses_normal_worker_native_and_no_speaker` は1 FAIL。
新規NormalStoreには会話がなく、preload/claim後のsendが拒否され、
`s11_send_failed`、accepted_turns=0、generate=0、UNKNOWNとなった。
S11単体の過去の230 PASSは当時の記録として維持し、現mainの成立証明へ読み替えない。

## 修正

`app/s11/operator.py` に、startup後のMAIN作成待ち段階を追加した。

1. 正式な `NormalController.create_main()` を一回だけ呼ぶ。
2. 同じStorageWorkerによる非同期保存が完了し、idle boundaryへ戻るまで待つ。
3. 選択中の会話が固定合成キャラクターのMAINで、送信可能であることを確認する。
4. その後だけ既存の音声準備、READY、固定Fake会話、模擬Native生成、保存、終了へ進む。

作成拒否・不成立・不正roleでは追加作成や音声起動をしない。
`conversation_pending` も既存のUNKNOWN処理へ渡し、同じController/DB所有を維持する。
自動再作成・自動reconcile・別DBへのfallback・期限延長は追加していない。
通常GUI、DB schema、StorageWorker、Native、gate/entry、固定文章・回数は変更していない。

## 検証

合成保存先を `outputs/s24-offline/` に隔離した。
runnerはネットワーク、Registry資格情報、実子process、実Native loader、
torch/Irodori/SilentCipher等のimportとlive operatorを拒否する。
模擬NativeとSafeSinkのみを使い、実音声deviceへ接続しない。

- S11 operator: 既存8件＋追加6件の14 PASS。
- 関連回帰: 上記14件、S11 gate、S10模擬Native、
  S16会話store・通常GUIを合わせて152 PASS（重複を除く）。
- MAINの明示作成、DB保存待ち中のTTS非起動、1会話/1生成/1保存、SQLite整合性を確認。
- MAIN作成中の期限超過、作成不成立、結果不明、例外、不正roleで追加生成・再作成がないことを確認。
- UNKNOWNのfault試験は、DBが保持されていることを観測後、
  テスト側から同じDBのreconcileだけを実施して終了する。
  最初のUNKNOWNは後の終了成功でPASSに変更されない。
- 初期の追加fault試験は、worker未作成時のcount表現に対する期待値の誤りと、
  テスト側のUNKNOWN解除不足があったため中断した。
  試験専用processだけを特定して停止し、新しい保存先でテストを訂正・再検証した。
  中断runを正常終了やPASSへ読み替えていない。
- Astra / High指定の別コンテキストread-only独立レビューはPASS、blocking findingsなし。
  独立実行のoperator 14件もPASS（上記152件と重複するため合算しない）。
  最終3ファイルと、通常MAIN仕様・one-shot・CLOSED・UNKNOWN所有保持を確認した。
  レビュー後の製品コード・テスト変更はない。

対象結果は `repro.xml`、`operator-r2.xml`、`regression.xml` と
各合成DB/evidenceに保持する。既存S11のplan・証拠は変更しない。

## 実試験へ残る条件

本修正は実TTS実行の承認ではない。通常launch/entry、S11 live、
その他のCLOSED、RealTTS NO-GO、旧Native READY保留を維持する。
GPU診断UNKNOWN、SilentCipher checkpoint許諾UNKNOWN、実DLL/ABI、
実READY・CUDA途中取消・物理GPU帰還・音質、Qtの原因未特定範囲は未解決。

既存S11改訂計画は実行可能plan未確定で、古い実行SHA・operator hash・日付を持つ。
実試験前に現コードの独立レビュー、確定した実行SHAとplan/operator hash、
GPU/資産/runtime inventory、権利判断、保存先、期限・中止条件への別承認が必要。
