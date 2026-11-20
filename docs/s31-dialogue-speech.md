# S31 通常GUIの全文保存とセリフ音声連携

2026-11-20。基準mainは `e93066df2c9bd2c41a4f8f03eca14fc05a11aefc`。
通常入口 `app.normal` の送信形式と、全文表示・保存から音声抽出までをオフラインで検証する。
S22のMAIN／SUB文脈とS30の通常音声経路を接続する変更であり、実通信・実TTSの新しい許可ではない。

## 形式と処理

通常リクエストでは、既存のキャラクター設定全文の後ろへ次の形式指示を加える。

- キャラクター自身が声に出すセリフは `「…」`。
- 描写・動作・心の声は括弧の外。他者の発話・引用は、セリフを閉じてから独立した `『…』` に書く。
- 引用の後でセリフを続けるときは新しい `「…」` を開く。括弧は入れ子にせず、語句の強調にも使わない。

プロフィールの原文・保存ファイルを変更せず、口調・性格・記憶・会話文脈の使用を維持する。
形式指示も送信時のpersona、入力byte予算、初期保存のpersona hashに含める。
通常の成功履歴は抽出前の全文を使用し、MAINとSUBの履歴分離・メモの適用範囲は変えない。
上限付近では追加指示の分だけ既存規則による履歴・メモの省略や送信保留が起こり得る。

画面はdeltaの全文を暫定表示し、正常完了時のcanonical全文をSQLiteへ保存する。
音声observerは閉じたセリフ区間だけを既存chunkerへ渡し、生成・再生順を維持する。
全文完了やSQLiteの終端commitを待つ方式への変更ではなく、S8の逐次音声契約を保つ。
セリフ内の句読点による既存の音声chunk分割も維持する。

| 応答の状態 | 保存・表示 | 音声 |
| --- | --- | --- |
| 複数セリフ、描写混在、任意のdelta分割 | canonical全文 | 閉じたセリフを順に処理 |
| 括弧なし、空のセリフ | canonical全文 | なし。描写へのfallbackなし |
| `『…』` の引用 | canonical全文 | 引用内の `「…」` も読み上げない |
| セリフの入れ子、引用の交差・深い入れ子、孤立した閉じ括弧 | canonical全文 | 曖昧になった位置以降の抽出を停止し警告 |
| 閉じていない末尾 | canonical全文 | 未完区間を捨て、先に閉じた区間だけ |
| deltaなしで完成本文のみ | canonical全文 | 同じ抽出を一度だけ適用 |
| delta累積とcanonicalが不一致 | canonical全文 | 当該返答の音声を取消。差し替え本文の再音声化なし |
| 保存失敗 | 完成全文を未保存欄に保持 | 保存再試行でHTTP・音声を重複実行しない |

構文だけで話者の意味は判定しない。他者の発言をLLMがトップレベルの `「…」` に置く等、
指示に違反した意味上の誤分類は残る。引用混在対策後の形式追従は実LLMで未検証。
既定のHTTP模擬応答は入力を反射する試験用fixtureであり、話者判定の品質証拠ではない。
不一致や後半の記法崩れが判明する前に再生済みのセリフを取り消すことはできない。

## 所有権と切替

DB schema、保存担当、非同期終了担当、worker／playerの所有権は変更しない。
MAIN／SUB切替では既存の全音声取消とgeneration照合を使い、古い応答・生成結果を無効化する。
明示取消時には古い記法警告もクリアする。旧HTTP workerの物理帰還後に会話選択を完了する。
旧writerやplayerが保持するWAVは参照帰還まで残し、帰還後に既存担当が削除する。
新しい音声の再生は旧playerのsource解放後とする。

## オフライン受入

[通常GUI受入](../tests/test_s31_dialogue_gui.py)は実際の `NormalWindow` の送信・音声・
MAIN／SUB選択・メモ編集・再保存・終了ボタンを操作するQt offscreen試験。
保存先は試験ごとの隔離SQLite、HTTP/h11にはメモリ内SSEを接続し、
音声の生成・出力leafをFakeにする。実ネットワーク・資格情報取得を拒否するfixtureを使用する。

- 1文字deltaと37 byte以下のHTTP readで、複数セリフ・無括弧・空・未閉・入れ子・孤立閉じ・引用内発話を検証。
- 開き括弧の途中でHTTPを保持し、暫定全文が見える一方で生成0、DBはPENDINGであることを確認。
- canonical-onlyとcanonical差し替えを確認。差し替えでは正本全文を保存し、旧source解放までWAVを保持。
- MAINの旧HTTP readと音声writer／playerを保持してSUBへ移動。旧finalと新workerへの旧generationイベントを注入し、
  全文・音声・履歴の混入がないこと、旧WAVの保持と削除、新再生の待機を確認。
- 同じキャラの設定・共有メモとMAIN→SUB→MAINの成功履歴0/0/1を、実際にシリアライズしたHTTP本文で照合。
- 終端保存失敗では全文保持・切替拒否・保存retryを確認。再送や二重音声化はない。
- 終了後、同じ保存先を新しいcontroller／GUIで開き、全文復元、音声・API OFF、自動生成0を確認。
  再開検証は同一テストプロセス内。Windowsの手動目視や実出音の試験ではない。

S30既存受入も回帰実行し、通常の `_QtPlayer → AudioPlayer` とFake出力で、
PCM／media選択・保存後停止・WAV解放・再開の契約を維持する。
S31初回の切替2件は、試験が保持したHTTP readを解放せず切替完了を待ったため失敗した。
fixtureを修正し、物理帰還前はMAINのままであることを明示的にassertした。製品timeoutを延長していない。

## 検証結果とレビュー

- 修正後の最終関連回帰 **202 PASS**。S31 GUI **17件**、[要求上限とhash](../tests/test_s31_request.py) **3件**、
  S8音声・controller・integration・window、通常entry/controller、S12記憶、S13、S16会話と記憶scope、S22、S30を含む。
- 別の広域回帰は **296 PASS / 6 FAIL**。S9/S10音声・worker、S7 controller/session、通常window、
  Responses／HTTPの回帰はPASS。失敗は旧 `tests/test_s7_entry.py` の6件に限られる。
  基準SHAのtracked-only archiveで同じ6件を無改変実行し、5件の25秒timeoutとliveのstartup AssertionErrorを全件再現した。
  旧probeの保存先QMessageBox差替えが現LaunchDialogへ作用しないこと、未送信draftを残したclose確認への未応答、
  初期MAIN自動作成の前提が原因。後続の入力前send-readiness assertionもS22と不一致。
  S31以前のprobe課題として残し、製品やtimeoutを変更して成功扱いにしない。
  診断は `outputs/s31-baseline-audit/baseline-summary.json` と `baseline-junit.xml`（Git管理外）へ保存した。
- Astra / xhighの独立レビューは修正後 **GO、blocking 0**。初回は引用の交差後の誤抽出（P1）と
  Fake経路の形式指示追加後の256 KiBチェック欠落（P2）を再現。両方を修正し、GUI・局所反例を追加した。
  独立再検証はS31/S8 **63 PASS**、短い括弧列19,531通りを一括／1文字deltaで照合した
  **39,062比較PASS**、Fake／HTTPのpersona上限ちょうど・1 byte超 **4/4 PASS**。
- `git diff --check` と新規文書のローカルリンク確認はPASS。全件テストは未実施。

最終関連回帰の再現コマンド（既存Pythonのみ、保存先は新規の専用pathにする）：

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_s31_dialogue_gui.py tests/test_s31_request.py tests/test_s8_audio.py tests/test_s8_controller.py tests/test_s8_integration.py tests/test_s8_window.py tests/test_normal_entry.py tests/test_normal_controller.py tests/test_s12_memory_controller.py tests/test_s13_memory_practicality.py tests/test_s16_conversation_gui.py tests/test_s16_memory_scopes.py tests/test_s22_send_readiness.py tests/test_s30_normal_playback.py -q -p no:cacheprovider --basetemp outputs/s31-final-regression
```

実装担当は `gpt-6.2-sol / xhigh`、独立レビュー担当は `gpt-6.2-astra / xhigh` を指定した別コンテキスト。
主担当の実Model/Effortおよびbackend identityは取得できず未確認。
開始時の共有週間Usageは17%、完了準備時は19%。Task単独のtoken消費量・占有率ではない。
Git開始時はmain／origin/main／HEADが上記基準SHAで一致し、差分・untrackedなし、正規originでPASS。
作業branchは `codex/s31-dialogue-speech`。実装・テスト・文書だけをlocal commitし、統合操作は別判断とする。
S31の変更と受入は統合候補GO。上記既存S7の6失敗は未解消であり、全回帰greenという判定ではない。

## 実LLMの限定試験の当初案

目的は形式追従とキャラクター・文脈の品質確認。機械的な抽出・保存・所有権は上記オフライン試験で確認する。
合成プロフィールとメモ、専用保存先、Fake音声を用い、**最大3 POST、再試行0**を提案する。
MAINで描写と複数セリフ、空SUBで共有メモと引用、MAINへ戻って前回文脈の継続を各1回確認する。

合格基準は、設定した口調・性格とメモの維持、自分の発話だけが `「…」`、
他者引用が `『…』`、描写が外側にあること、GUI／SQLiteの全文一致、
抽出された発話とFake生成入力の一致・順序、SUB本文のMAIN要求への非混入、正常終了。
失敗・形式不正・保存や終了のUNKNOWNがあれば残りを止め、保存した全文を勝手に変更しない。
実行する場合はモデルの提供状況・料金、対象SHA、固定入力、token／byte／期限、費用、
既存資格情報の利用範囲を別承認前に具体化する。

## 限定受入での引用混在と対策

旧形式指示での限定受入は MAIN 1件目がPASS、SUB 2件目が会話品質FAIL（形式）、
MAIN 3件目は計画に従ってNOT_RUN。正式判定と原証拠は `outputs/s31-llm-20261120-once` に保全した。
SUBの自分のセリフに語句の強調と他者引用の `『…』` が入り、既存の音声抽出は最初の入れ子で停止した。
旧指示には他者引用と入れ子禁止の規定があった。引用の前でセリフを閉じる位置、引用後に開き直す位置、
強調用の括弧を避けることを明示し、書式例を加えた。抽出と保存の実装、旧試験の形式判定は変更していない。

原SQLiteを読み取り専用で開き、2件の確定全文を模擬HTTPの1文字deltaで通常GUIに再投入した。
両件とも画面と隔離SQLiteに全文が一致した。MAINは旧記録と順序が一致するFake音声4チャンクを生成し、
SUBは記法警告を表示しFake音声を生成しなかった。適切に分離した合成例では引用を挟んだ2つのセリフだけを順に再生した。
改訂後のモデル出力の評価には別承認の限定再受入が必要。

通常RealTTS NO-GO、SilentCipher正式許諾UNKNOWN、S27〜S30の正式判定・UNKNOWN・
原証拠・保全WAV、S30有線比較INCOMPLETEを維持する。透かし・物理終了契約を変更しない。
引用混在対策では実LLM/API、GPU、実TTS、WPR、外部API試験、依存関係やOS/runtime設定の変更を実施していない。
upstreamはread-only。merge・push・branch/worktree削除は行わない。
