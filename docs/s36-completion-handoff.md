# S36 有料接続・利用状況の完了引継ぎ

2026-11-23 JST。**通常Windows GUIの有料接続1件の限定受入はPASS**。製品基準は `576d27a4efce0e758e73fb123c74d75fd84fd91a`、実行commitは `f81cb393ddd7b83919d560a6699cad812c86eedb`。固定計画のSHA-256は `6c3b4aaef6a8de3de79d1214b5a990d119dbfcb94d0f826c952aa482ae6e401a`。 [固定計画](s36-paid-once-plan.md) · [原判定](../outputs/s36-paid-once/evidence/acceptance-result.json)

## 確認結果

- 本人が通常GUIで適用モデル・送信範囲・料金目安を見て同意し、固定の合成入力で送信した。`gpt-5.4-mini-2026-03-17`、`reasoning.effort=none`、標準tierで実API 1 POST、キー値の読取り1回、再試行0、音声OFF。
- 入力303、出力47、合計350 tokens。保存した標準単価に基づく推計は USD 0.00043875、運用上限 USD 0.02以内。請求明細は未照合。
- 返答全文と使用量を保存した。再起動後は接続CLOSED・送信枠0で、会話画面の「利用状況」から1クリックで同じ使用量・推計額・請求明細の未照合を確認した。両プロセスの終了コードは `0`。本人の所感は「特に迷わなかった」。 [初回保存・終了](../outputs/s36-paid-once/evidence/send-return.json) · [再起動・終了](../outputs/s36-paid-once/evidence/review-return.json)
- 準備時の回帰は191 PASS、旧製品結合の既知8 FAIL。独立再レビューは Astra / xhigh、準備についてGO。先行するショートカットの本人再確認も模擬環境で別途PASS。 [準備検証](s36-paid-once-plan.md#準備時の検証) · [ショートカット確認](../outputs/s36-usage-shortcut-participant-20261122095636144/evidence/participant-result.json)

## 証拠と検証範囲

- 原記録はGit管理外の `outputs/s36-paid-once/` と `outputs/s36-paid-once-operator-20261123/` に保全する。最終結果のSHA-256は `167b5102207f713ae056a31e3151b2e55f6023cf3d0c465502092de4bb2202ba`。ショートカット本人再確認の原記録は `4a3ee95797ef059ad15cb2a973415692b86028ac9acece94361de2bfb9f7dad0`。会話本文は隔離データで保全し、キー値は記録しない。
- 単一モデル1件の受入。請求明細との突合、長時間・複数件の有料利用、実ユーザーデータの移行、実TTSは対象外。過去の正式判定・既知FAILを保持する。 [既存回帰の整理](s32-daily-text-acceptance.md#回帰と過去記録)
- 製品の表示変更はmainへ統合済み。残る統合差分は試験用入口・固定計画・オフラインテスト・本書。今回の実行枠は使用済み。
