# S1 Fakeテキスト会話

2026-11-02のS0設計メモ `PUELLA-S0-20261102` と製品仕様補遺を適用した、隔離した合成データ用の縦切り実装。開発運用は[現行方針](development-policy-2026-11-02.md)に従う。

## 起動・使い方

S1 worktreeを作業ディレクトリにして、既存のPython環境を使用する。依存の導入・更新は不要。

```powershell
$python = 'C:\onseiAi\Puella-Partner\.venv\Scripts\python.exe'
$sandbox = Join-Path $env:TEMP 'PuellaPartner-S1-synthetic-demo'
# 初回だけ。保存先の親ディレクトリは存在し、保存先自体は未作成であること。
& $python -m app.s1 --sandbox $sandbox --create
# 同じ試験保存先を再び開く。
& $python -m app.s1 --sandbox $sandbox
```

このTaskでは合成テキストだけを入力する。`--create` は既存ディレクトリを取り込まず、再起動はS1識別ファイルのある試験保存先だけを開く。通常のAppDataや実DB・実設定を自動選択しない。試験用DBの場所はGUIに表示する。

- 合成キャラクター2人の会話を選び、複数行で入力して「送信」。Enterは改行、IME確定は送信しない。生成中も次の文章を編集できる。
- DBへのユーザー発言保存を確認後にFakeを開始する。生成途中を表示し、正常完成した全文を保存する。
- 「停止」または会話切替で旧要求を取り消す。保存済みユーザー発言は残る。生成担当の物理終了確認後に次へ進む。
- 完成保存に失敗した場合は、その起動中に完成文を表示・コピーできる。「保存し直す / 結果を照合」はFakeを再実行しない。確認済み未保存の完成文は、本人の確認後に破棄できる。
- 「終了」は処理・DB接続・保存担当の終了を待つ。未保存完成文の再保存または明示破棄を先に行う。終了未確認の表示を維持し、本人が確認した強制終了は異常終了として扱う。
- 再起動時に前回の会話選択と確定済み本文を表示する。未完了Turnは中断となり、Fakeを自動再送しない。壊れた選択設定は保全して既知の会話へ戻る。

初期上限は入力・完成返答それぞれUTF-8で32KiB、画面の履歴は直近100 Turn、要求へ固定する文脈は直近8成功往復。表示範囲の外にある成功往復も文脈選択の対象とする。入力のNULは拒否する。これらはS1の具体的上限であり、将来の実LLM・音声の上限を決定するものではない。キャラクター編集、会話の新規作成・削除、過去100件より前へのページ移動はS1に搭載していない。

## 責任と保存契約

入口は `app.s1`。既存の `app.main` とその構成を保全し、新入口は旧 `ProductPersistence`・旧Owner群・実API/TTS入口をimport/構築しない。Fakeは容量情報の期限、APIキー、モデル設定から独立している。

| 担当 | 所有・確定すること |
| --- | --- |
| `ConversationController` | Qt GUIスレッド上で要求・取消・完成の受理順を裁定。固定要求設定、未保存完成文1件、切替予約、終了受付 |
| `StorageWorker` / `Store` | 単一Pythonスレッドが接続・transaction・書込み順・結果照合・close・排他解放を所有 |
| `FakeGeneration` | 不変の要求だけを受け、有限のイベントを生成。DBとGUIへ直接アクセスしない |
| `ConversationWindow` / `SleepFilter` | 入力・表示・コピー・明示破棄、Windowsの中断/復帰通知を会話担当へ渡す |

v2のDDL・制約・検証を再利用し、schemaは拡張していない。初回操作の安定識別は `turn_id`、完成操作は `terminal_op_id`。保存先ID、会話・キャラクター・Turn・順番・本文・hash・時刻・終端内容まで照合する。同じ本文だけでは一致としない。

結果不明では、元接続のrollbackとcloseを同じ担当スレッドで終えてから、同じ排他を保持したまま再接続・検証・照合する。先行書込みが未決着なら保留し、成功としない。一致は確定済み、不在は安全な再保存候補、不一致は競合。取消と完成の優先順位に壁時計を使わない。

新旧は `store_exclusive` の同じプロセス内一覧・正規化キー・歴史的なWindows named mutex名を共有する。長いWindowsパスのextended prefixも同一化する。旧経路のabandoned拒否はwrapperへ残し、新経路は取得済み所有権の下でSQLite標準復旧・検証を通す。接続closeに失敗した場合は排他を保持する。

既知DBを開く前にヘッダとimmutable read-onlyの保存先識別を確認し、未知形式を設定変更しない。破損・未知形式・DB欠落で空DBを作り直さない。通常のhot journal復旧と、旧緊急退避・旧Recovery保存物・旧バックアップを区別し、後者を取り込んだり更新・削除したりしない。

## 検証

既存環境で、S1 worktreeの新規合成保存先だけを使用する。最終差分のS1検証は **75 PASS**、共有部品に関連する旧保存・v2回帰は **421 PASS**（合計496件、重複なし）。全repository suiteの一括実行ではない。

```powershell
& $python -m pytest tests/test_s1_gui.py tests/test_s1_storage.py tests/test_s1_entry.py tests/test_store_exclusive.py -q -p no:cacheprovider --basetemp outputs/s1f
& $python -m pytest tests/test_conversation_storage.py tests/test_conversation_initial.py tests/test_conversation_terminal.py tests/test_long_character_v2.py -q -p no:cacheprovider --basetemp outputs/long-character-v2/s1r
```

| S0 | 観測する結果・主な検証 |
| --- | --- |
| A1 | 初回commit待機中は未受付・生成なし。GUI往復の本文と不変要求・成功履歴を確認し、別プロセスで再起動 |
| A2 | 初回失敗／未commit停止は未受付、commit後停止は保存済み中断。いずれも不要なFakeを開始しない |
| A3 | finalを先に受理したケースと停止を先に受理したケースを別々に実行。重複finalも一度だけ保存 |
| A4 | 完成保存失敗を注入。表示・clipboard、送信／切替／正常終了の保留、再保存／明示破棄をGUIで確認 |
| A5 | 初回・完成双方のbefore/after commit例外、fence未確認、同一再試行、不一致照合を確認 |
| A6 | 切替と旧worker帰還、遅延delta/final・重複通知、初回未commit中の切替予約を確認 |
| A7 | 同一／別プロセス、新旧両順序の排他。実Windows abandoned、長パス、close失敗中の所有権保持を確認 |
| A8 | 合成プロセスを実際に異常終了しhot journalを残す。標準復旧、確定本文維持、PENDING中断、破損／未知／欠落DBの保全を確認 |
| A9 | 実Qtイベントループと別プロセス入口で正常終了。未帰還生成・実DB threadのclose待機でもGUI応答と終了未確認表示が続くことを確認 |
| A10 | Windows suspend/resume通知とeventloop空白を合成注入。再送・旧結果採用なし。実API/TTS/旧経路のimportを禁止した別プロセスで入口を実行。試験外保存先拒否と旧保存物保全 |

basetempは各実行に専用の新規名を選ぶ。旧v2 migration試験は合成fixtureの保存先を `outputs/long-character-v2/` 内に限定するため、上の回帰コマンドもその下に専用basetempを置く。初回の範囲外basetempでは388 PASS / 33 FAIL（全33件がisolation scopeで拒否）となり、guardや製品コードを緩めず、試験先を訂正した。

新テストは `test_s1_gui.py`、`test_s1_storage.py`、`test_s1_entry.py`、`test_store_exclusive.py`。`s1_gui_exec_probe.py` は実 `app.exec()` とFakeスレッドで往復・切替・停止・終了・再起動を操作する。`s1_storage_probe.py` は実hot journalを作る専用の合成クラッシュprobe。

実機をスリープさせる検証、実API/TTS/GPU、実データ移行、依存環境変更は未実施。S1の合成故障検証と実モデルの品質・性能評価は区別する。実利用への移行と通常入口の一本化は後続の承認範囲で判断する。

## レビューで修正した点

内部検証で、長いWindowsパスの存在前後に排他キーが変わる問題と、未知WAL形式を拒否する前のPRAGMA変更リスクを修正した。

別コンテキストのAstra/xhighによる独立probeから、初回保存中の切替予約が未受付後に残る問題、壊れた選択IDから既知の会話へ戻れない問題、終了未確認表示が次pollで消える問題を修正した。それぞれを回帰検証に追加した。既存回帰で、共通排他のthread検査が旧maintenance file workerによる所有状態の観測まで拒否する問題も確認した。同条件のP0メモリ上比較は2 PASS、修正前は2 FAIL。旧wrapperの観測だけを従来どおり許可し、新Storeの確認と排他解放には所有thread制約を維持した。問題2件と共通排他13件は主担当・Astraの両方で15 PASS。最終SHAと独立レビュー判定はTask完了報告を参照する。
